"""Provider registry, factory, and ordered fallback-chain runner (PRD §7).

- **Registry:** a decorator (`register_ocr` / `register_detection` / `register_grounding`)
  maps a provider *name* → strategy *class*, keyed by kind.
- **Discovery:** ``load_providers`` auto-imports every module in each provider package so
  their decorators fire — drop a new file in ``providers/ocr/`` and it is found, no
  ``__init__`` edit required.
- **Factory:** ``ProviderFactory`` instantiates configured strategies (reading their
  ``models.<name>`` settings) and assembles the ordered chain from the ``chain:`` list.
- **Chain runner:** ``run_chain`` tries providers in order; on unavailable/error/timeout
  it logs to stderr and advances; a clean-but-empty result lets the next provider try but
  is returned if the whole chain is empty; if every provider failed it raises
  ``ProviderError`` (exit 4).

The engine and CLI depend only on this module + ``base.py`` — never on a concrete provider.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
import threading
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FuturesTimeout
from typing import TYPE_CHECKING, Any, TypeVar

from ..errors import ConfigError, ProviderError
from .base import ChainSpec, Provider

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..config import Config

logger = logging.getLogger("android_ui_analyser.providers")

_KINDS = ("ocr", "detection", "grounding", "planner", "policy", "icon_names")
_REGISTRY: dict[str, dict[str, type[Provider]]] = {k: {} for k in _KINDS}
_PROVIDER_PACKAGES: dict[str, str] = {
    "ocr": "android_ui_analyser.providers.ocr",
    "detection": "android_ui_analyser.providers.detection",
    "grounding": "android_ui_analyser.providers.grounding",
    "planner": "android_ui_analyser.providers.planner",
    "policy": "android_ui_analyser.providers.policy",
    "icon_names": "android_ui_analyser.providers.icon_names",
}
_loaded: set[str] = set()


# --------------------------------------------------------------------------- register


def register(kind: str, name: str) -> Callable[[type[Provider]], type[Provider]]:
    """Class decorator: register ``cls`` as provider ``name`` of ``kind``."""
    if kind not in _REGISTRY:
        _REGISTRY[kind] = {}

    def deco(cls: type[Provider]) -> type[Provider]:
        cls.kind = kind
        cls.name = name
        _REGISTRY[kind][name] = cls
        return cls

    return deco


def register_ocr(name: str) -> Callable[[type[Provider]], type[Provider]]:
    return register("ocr", name)


def register_detection(name: str) -> Callable[[type[Provider]], type[Provider]]:
    return register("detection", name)


def register_grounding(name: str) -> Callable[[type[Provider]], type[Provider]]:
    return register("grounding", name)


def register_planner(name: str) -> Callable[[type[Provider]], type[Provider]]:
    return register("planner", name)


def register_icon_names(name: str) -> Callable[[type[Provider]], type[Provider]]:
    return register("icon_names", name)


def register_policy(name: str) -> Callable[[type[Provider]], type[Provider]]:
    return register("policy", name)


# --------------------------------------------------------------------------- discovery


def load_providers(kind: str | None = None) -> None:
    """Import provider modules so their ``@register_*`` decorators run.

    Robust to a single broken module: an import failure is logged and skipped rather
    than killing the whole registry (consistent with the lazy-import philosophy).
    """
    kinds = [kind] if kind else list(_PROVIDER_PACKAGES)
    for k in kinds:
        if k in _loaded:
            continue
        pkg_name = _PROVIDER_PACKAGES.get(k)
        if pkg_name is None:
            continue
        try:
            pkg = importlib.import_module(pkg_name)
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("could not import provider package %s: %s", pkg_name, exc)
            _loaded.add(k)
            continue
        for modinfo in pkgutil.iter_modules(pkg.__path__):
            if modinfo.name.startswith("_"):
                continue
            full = f"{pkg_name}.{modinfo.name}"
            try:
                importlib.import_module(full)
            except Exception as exc:
                logger.debug("provider module %s failed to import: %s", full, exc)
        _loaded.add(k)


def registered_names(kind: str) -> list[str]:
    load_providers(kind)
    return sorted(_REGISTRY.get(kind, {}))


def get_provider_class(kind: str, name: str) -> type[Provider]:
    load_providers(kind)
    try:
        return _REGISTRY[kind][name]
    except KeyError as exc:
        known = ", ".join(sorted(_REGISTRY.get(kind, {}))) or "(none)"
        raise ConfigError(
            f"unknown {kind} provider '{name}'",
            hint=f"Known {kind} providers: {known}. Check your `{kind}.chain` config.",
        ) from exc


def all_registered() -> dict[str, list[str]]:
    """Every registered provider, keyed by kind (loads all packages)."""
    load_providers()
    return {k: sorted(v) for k, v in _REGISTRY.items()}


# --------------------------------------------------------------------------- factory


class ProviderFactory:
    """Builds configured strategy instances and ordered chains from config.

    Instances are memoized per ``(kind, name)`` for the factory's lifetime: one factory
    is bound to one immutable :class:`Config` (the daemon holds one Engine → one factory
    for its whole life), so lazily-loaded models (omniparser's detector, rapidocr's
    engine) stay warm across calls instead of being re-created per analyze. The lock
    only guards the memo dict — provider instances are NOT certified for *concurrent*
    inference (the daemon serves requests serially today; a thread-per-connection
    daemon would need per-instance locking).
    """

    def __init__(self, config: Config) -> None:
        from ..model_control import ModelControlStore

        self.config = config
        self._instances: dict[tuple[str, str], Provider] = {}
        self._lock = threading.Lock()
        self.model_control = ModelControlStore(config)

    def _settings_for(self, name: str) -> dict[str, Any]:
        models = getattr(self.config, "models", {}) or {}
        value = models.get(name, {})
        return dict(value) if value else {}

    def create(self, kind: str, name: str) -> Provider:
        key = (kind, name)
        with self._lock:
            inst = self._instances.get(key)
            if inst is None:
                cls = get_provider_class(kind, name)
                inst = cls(self._settings_for(name))
                if kind == "policy":
                    set_monitor = getattr(inst, "set_model_monitor", None)
                    if callable(set_monitor):
                        set_monitor(self.model_control.record)
                self._instances[key] = inst
            return inst

    def is_enabled(self, kind: str) -> bool:
        section = getattr(self.config, kind, None)
        return bool(getattr(section, "enabled", False)) if section is not None else False

    def chain_names(self, kind: str) -> list[str]:
        section = getattr(self.config, kind, None)
        return list(getattr(section, "chain", []) or [])

    def build_chain(self, kind: str) -> ChainSpec:
        load_providers(kind)
        providers: list[Provider] = []
        for name in self.chain_names(kind):
            if kind == "policy" and not self.model_control.provider_enabled(name):
                continue
            if name not in _REGISTRY.get(kind, {}):
                logger.warning("unknown %s provider '%s' in chain; skipping", kind, name)
                continue
            providers.append(self.create(kind, name))
        return ChainSpec(kind=kind, providers=providers)


# --------------------------------------------------------------------------- runner

T = TypeVar("T")


def _default_is_empty(result: Any) -> bool:
    if result is None:
        return True
    if isinstance(result, (list, tuple, dict, str)):
        return len(result) == 0
    return False


_late: dict[int, threading.Thread] = {}


def _within(provider: Provider, op: Callable[[Provider], T], timeout_s: float) -> T:
    """Run ``op`` for at most ``timeout_s``. A late one is left behind, never waited for.

    A pool would join its thread on the way out, and again when the process ends.
    """
    late = _late.get(id(provider))
    if late is not None and late.is_alive():
        raise RuntimeError("still busy with an earlier picture")
    answer: Future[T] = Future()

    def work() -> None:
        try:
            answer.set_result(op(provider))
        except BaseException as exc:
            answer.set_exception(exc)

    thread = threading.Thread(target=work, name=f"aua-{provider.name}", daemon=True)
    thread.start()
    try:
        result = answer.result(timeout=timeout_s)
    except FuturesTimeout:
        if not answer.done():
            _late[id(provider)] = thread
        raise
    _late.pop(id(provider), None)
    return result


def run_chain(
    chain: ChainSpec,
    op: Callable[[Provider], T],
    *,
    is_empty: Callable[[Any], bool] | None = None,
    timeout_s: float | None = None,
) -> tuple[T, str]:
    """Run ``op`` against each provider in order; return ``(result, provider_name)``.

    Skips unavailable providers, advances past errors/timeouts/empty results, returns
    the first non-empty result. If the chain produced only clean-but-empty results,
    returns the first such (genuinely-empty screen). If every provider was unavailable
    or errored, raises :class:`ProviderError`.
    """
    empty_check = is_empty or _default_is_empty
    attempts: list[tuple[str, str]] = []
    clean_empty: tuple[T, str] | None = None

    for provider in chain.providers:
        avail = provider.is_available()
        if not avail.ok:
            attempts.append((provider.name, avail.reason))
            logger.info("skip %s provider %s: %s", chain.kind, provider.name, avail.reason)
            continue
        try:
            result = _within(provider, op, timeout_s) if timeout_s is not None else op(provider)
        except FuturesTimeout:
            attempts.append((provider.name, f"timeout after {timeout_s}s"))
            logger.warning("%s provider %s timed out", chain.kind, provider.name)
            continue
        except Exception as exc:
            attempts.append((provider.name, f"error: {exc}"))
            logger.warning("%s provider %s errored: %s", chain.kind, provider.name, exc)
            continue
        if empty_check(result):
            attempts.append((provider.name, "empty result"))
            logger.info("%s provider %s returned empty; advancing", chain.kind, provider.name)
            if clean_empty is None:
                clean_empty = (result, provider.name)
            continue
        logger.debug("%s provider %s succeeded", chain.kind, provider.name)
        return result, provider.name

    if clean_empty is not None:
        return clean_empty
    raise ProviderError(chain.kind, attempts)
