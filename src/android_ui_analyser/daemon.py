"""Unix-socket warm daemon for android-ui-analyser (PRD §10).

The daemon holds a warm Engine (connected device + loaded vision models) and
dispatches newline-delimited JSON requests over a AF_UNIX SOCK_STREAM socket.

Protocol
--------
Each connection carries one or more request/response pairs, each on its own line::

    → {"cmd": "analyze", "args": {"source": "auto"}}\n
    ← {"ok": true, "result": {...}}\n

Errors::

    ← {"ok": false, "error": {"code": "...", "message": "...", "hint": "..."}}\n

Supported commands
------------------
ping, analyze, ask_screen, has, inspect, screenshot, tap, long_press, drag, mic_inject, mic_speak, input, clear,
swipe, scroll_to, read_list, key, open_link, wait, wait_stable, wait_after_change, memory_update, goto,
flow_run, flow_save, navigate, orient, list_devices, app, install_app, logcat,
job_start, job_status, job_wait, job_cancel, job_list,
logcat_mark, suite_run, database_list, database_schema, database_query,
database_execute, database_backup, database_backups, database_restore,
datastore_list, datastore_get, datastore_set, datastore_backup, datastore_backups,
datastore_restore
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import wave
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .errors import AuaError, DaemonOutcomeUnknownError, UsageError
from .leases import _worker_scope
from .platforms.identity import LEGACY_PLATFORM, TargetRef
from .platforms.options_transport import (
    PLATFORM_ENV_PREFIX,
    encode_platform_options,
    platform_options_fingerprint,
    read_platform_options_fd,
    selected_platform_options,
    selected_platform_options_payload,
)
from .schema import publish_ids

if TYPE_CHECKING:
    from .config import Config
    from .engine import Engine

logger = logging.getLogger("android_ui_analyser.daemon")

_POLICY_ENV_PREFIXES = (
    "AUA_POLICY__",
    "AUA_MODELS__FUNCTIONGEMMA__",
    "AUA_MODELS__GEMMA4__",
    "AUA_MODELS__QWEN3__",
    "AUA_MEMORY__DESTRUCTIVE_LABELS",
)
_POLICY_ENV_FIELDS = {
    "AUA_POLICY__ENABLED": ("policy", "enabled"),
    "AUA_POLICY__CHAIN": ("policy", "chain"),
    "AUA_POLICY__MODE": ("policy", "mode"),
    "AUA_POLICY__STRATEGY": ("policy", "strategy"),
    "AUA_POLICY__PRIMARY_REVIEWS": ("policy", "primary_reviews"),
    "AUA_POLICY__REVIEWER_REVIEWS": ("policy", "reviewer_reviews"),
    "AUA_POLICY__CANDIDATE_SCOPE": ("policy", "candidate_scope"),
    "AUA_POLICY__MAX_CANDIDATES": ("policy", "max_candidates"),
    "AUA_MODELS__FUNCTIONGEMMA__MODEL_PATH": ("models", "functiongemma", "model_path"),
    "AUA_MODELS__FUNCTIONGEMMA__ADAPTER_PATH": (
        "models",
        "functiongemma",
        "adapter_path",
    ),
    "AUA_MODELS__FUNCTIONGEMMA__MAX_TOKENS": (
        "models",
        "functiongemma",
        "max_tokens",
    ),
    "AUA_MODELS__FUNCTIONGEMMA__MODEL_SHA256": (
        "models",
        "functiongemma",
        "model_sha256",
    ),
    "AUA_MODELS__FUNCTIONGEMMA__ADAPTER_SHA256": (
        "models",
        "functiongemma",
        "adapter_sha256",
    ),
    "AUA_MODELS__FUNCTIONGEMMA__MANIFEST_SHA256": (
        "models",
        "functiongemma",
        "manifest_sha256",
    ),
    "AUA_MODELS__GEMMA4__MODEL_PATH": ("models", "gemma4", "model_path"),
    "AUA_MODELS__GEMMA4__REVISION": ("models", "gemma4", "revision"),
    "AUA_MODELS__GEMMA4__MAX_TOKENS": ("models", "gemma4", "max_tokens"),
    "AUA_MODELS__GEMMA4__MAX_MODE": ("models", "gemma4", "max_mode"),
    "AUA_MODELS__QWEN3__MODEL_PATH": ("models", "qwen3", "model_path"),
    "AUA_MODELS__QWEN3__ADAPTER_PATH": ("models", "qwen3", "adapter_path"),
    "AUA_MODELS__QWEN3__MAX_TOKENS": ("models", "qwen3", "max_tokens"),
    "AUA_MODELS__QWEN3__MAX_MODE": ("models", "qwen3", "max_mode"),
    # Candidate compilation uses this lexicon as a safety boundary. It must be identical in
    # an explicit-config CLI and its detached daemon, and therefore participates in the same
    # transport and fingerprint as the policy/model slice.
    "AUA_MEMORY__DESTRUCTIVE_LABELS": ("memory", "destructive_labels"),
}


def _config_value(config: Config, path: tuple[str, ...]) -> Any:
    value: Any = config
    for part in path:
        value = value.get(part) if isinstance(value, dict) else getattr(value, part, None)
        if value is None:
            break
    return value


def _env_value(value: Any) -> str | None:
    """Serialize the deliberately small, non-secret daemon config allow-list."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    if isinstance(value, (list, tuple)) and all(
        isinstance(item, (str, int, float, bool)) for item in value
    ):
        return ",".join(_env_value(item) or "" for item in value)
    return None


def _daemon_environment(config: Config) -> dict[str, str]:
    """Preserve the process environment while pinning effective local-policy settings.

    An explicit ``--config`` is only known to the parent CLI.  The detached child therefore
    receives the effective policy slice through the existing nested-env config layer.  Stale
    values for that slice are removed first, and the allow-list prevents unrelated config,
    provider credentials, or model contents from being serialized into the child environment.

    Platform-plugin options use a separate anonymous-file transport. Removing inherited
    ``AUA_PLATFORMS__*`` values here makes the parent's effective selected-platform mapping
    authoritative instead of accidentally deep-merging it with the daemon process's cwd/user
    configuration. Secret environment variables referenced by an option remain inherited; only
    the option mapping itself is kept out of the environment.
    """
    env = dict(os.environ)
    for key in tuple(env):
        if key.startswith(_POLICY_ENV_PREFIXES) or key.startswith(PLATFORM_ENV_PREFIX):
            del env[key]
    for key, path in _POLICY_ENV_FIELDS.items():
        value = _env_value(_config_value(config, path))
        # An unset effective field must also override the child's discovered config. Omitting
        # it lets user/project model paths or checksums reappear and makes every restart retain
        # the wrong policy fingerprint. The nested-env loader decodes "null" as explicit None.
        env[key] = "null" if value is None else value
    # The socket name is host-global/per-device, while these directories can be overridden per
    # QA run. Pin the effective values into the child instead of inheriting whatever happened
    # to be in the launching shell. A later caller compares a digest and replaces this daemon
    # before it can serve state from another run's cache.
    # Identity is the caller's, not this directory's: the line below pins a cache dir into the
    # child whether or not the caller ever set one, and lease ownership must not be read off it.
    env["AUA_WORKER_SCOPE"] = _worker_scope()
    env["AUA_CACHE__DIR"] = str(config.cache.dir)
    env["AUA_LEASE__REGISTRY_DIR"] = str(config.lease.registry_dir)
    env["AUA_DEVICE__PLATFORM"] = effective_platform(config)
    return env


def _selected_platform_options(
    config: Config, platform: str, *, mask_secrets: bool = False
) -> dict[str, Any]:
    """Compatibility wrapper around the shared detached-process option transport."""

    return selected_platform_options(config, platform, mask_secrets=mask_secrets)


def _platform_options_payload(config: Config, platform: str) -> bytes:
    """Compatibility wrapper for existing daemon transport tests."""

    return selected_platform_options_payload(config, platform)


def _read_platform_options_fd(fd: int) -> dict[str, Any]:
    """Compatibility wrapper for existing daemon transport tests."""

    return read_platform_options_fd(fd, consumer="daemon")


# Session defaults that affect evidence, timing and what the engine persists.
# This deliberately excludes model credentials, profiles, other platforms,
# device identity and policy (which has its own transport).
_OBSERVATION_SECTIONS = {
    "capture", "detection", "logs", "memory", "network", "ocr", "output",
    "perception", "perf", "routing", "timeouts",
}


def _observation_settings(config: Config) -> dict[str, Any]:
    settings = config.model_dump(mode="json", include=_OBSERVATION_SECTIONS)
    settings.update(config._session_defaults)
    return settings


@cache
def _default_observation_settings() -> dict[str, Any]:
    from .config import Config

    return _observation_settings(Config())


def _with_observation_settings(config: Config, fd: int) -> Config:
    """Replace whole sections so child discovery cannot re-enable capture or OCR."""
    from .config import Config

    settings = read_platform_options_fd(fd, consumer="observation settings")
    if settings.keys() != _OBSERVATION_SECTIONS:
        raise UsageError("invalid daemon observation settings")
    return Config.model_validate({**config.model_dump(), **settings})


def policy_config_fingerprint(config: Config) -> str:
    """Opaque identity for the policy config transported to a detached daemon.

    Only the same non-secret allow-list used by :func:`_daemon_environment` participates.
    Returning a digest lets a client detect stale warm state without returning local paths.
    """
    policy_values = {
        key: value
        for key, path in _POLICY_ENV_FIELDS.items()
        if (value := _env_value(_config_value(config, path))) is not None
    }
    payload = json.dumps(policy_values, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


def runtime_config_fingerprint(config: Config) -> str:
    """Opaque identity for daemon runtime settings that must never cross callers.

    Platform options affect adapter construction and therefore warm runtime behavior just as
    directly as cache/lease locations do. Their complete mapping enters a local keyed digest:
    changes to credentials retire stale warm runtimes, while neither the raw value nor an
    offline-verifiable hash is exposed in process metadata.
    """

    platform = effective_platform(config)

    # Keep an unconfigured adapter independent of the local HMAC key. A cache
    # prune must not make a default target unreachable.
    identity: dict[str, Any] = {}
    if options := _selected_platform_options(config, platform):
        identity["adapter"] = options
    settings = _observation_settings(config)
    if settings != _default_observation_settings():
        identity["observation"] = settings
    payload = json.dumps(
        {
            "cache_dir": str(Path(config.cache.dir).expanduser().resolve()),
            "lease_registry_dir": str(Path(config.lease.registry_dir).expanduser().resolve()),
            "platform": platform,
            "runtime": platform_options_fingerprint(identity, key_dir=config.cache.dir),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


_SOCKET_BACKLOG = 5
_START_POLL_INTERVAL = 0.1  # seconds between is_running checks
_START_TIMEOUT = 5.0  # max seconds to wait after spawning
_LOG_ROLL_BYTES = 8 * 1024 * 1024
_SOURCE_CHECK_INTERVAL_S = 5.0
_SOURCE_RETIRE_IDLE_S = 2.0
_last_source_check_at = 0.0


class _Activity:
    """Last-request clock, shared by the accept loop and the idle policy."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._at = time.monotonic()

    def touch(self) -> None:
        with self._lock:
            self._at = time.monotonic()

    def idle_s(self) -> float:
        with self._lock:
            return time.monotonic() - self._at


def _idle_tick(engine: Engine, activity: _Activity) -> bool:
    """Apply the idle policy; return True when the daemon should shut itself down.

    Also the place a daemon notices it has been outdated. Identity is a digest of the source
    this process actually loaded, and in an editable install with several agents editing the
    tree that digest goes stale constantly. Every other route out of that state charges the
    next caller: the in-process fallback pays a full device attach (~6x slower, warned about
    only on stderr), and an inline stop+start costs up to ten seconds on the critical path —
    twice, if it fails. Retiring here is free: the loop is already awake on the accept timeout,
    `perf.auto_daemon` starts a current daemon on the next call, and the check runs only when
    nothing is in flight, so it can never abandon another agent's work.
    """
    jobs = getattr(engine, "_aua_job_manager", None)
    if jobs is not None and jobs.active() is not None:
        return False
    idle = activity.idle_s()
    capture = getattr(engine, "_capture", None)
    capture_live = bool(
        capture is not None
        and getattr(capture, "running", False)
        and not getattr(capture, "paused", False)
    )
    auto_daemon = bool(getattr(getattr(engine.config, "perf", None), "auto_daemon", True))
    global _last_source_check_at
    now = time.monotonic()
    may_check_source = bool(
        auto_daemon
        and not capture_live
        and idle >= _SOURCE_RETIRE_IDLE_S
        and now - _last_source_check_at >= _SOURCE_CHECK_INTERVAL_S
    )
    if may_check_source:
        _last_source_check_at = now
    with contextlib.suppress(Exception):
        if may_check_source and _source_fingerprint() != _LOADED_SOURCE:
            # Logged, not silent: the next caller pays one cold start and has to be able to
            # find out why its warm daemon vanished.
            logger.info(
                "retiring: the package source on disk no longer matches the source this "
                "daemon loaded, so its answers would come from bytes the caller never wrote"
            )
            return True
    pause_after = int(getattr(engine.config.capture, "idle_pause_s", 0) or 0)
    if pause_after > 0 and idle >= pause_after:
        with contextlib.suppress(Exception):
            if engine.capture_idle_pause():
                logger.info("capture paused after %.0fs idle (frames kept)", idle)
    configured = getattr(engine.config.daemon, "idle_ttl_s", None)
    ttl = int(engine.platform.daemon_idle_ttl_s() if configured is None else configured)
    return ttl > 0 and idle >= ttl


# --------------------------------------------------------------------------- helpers


def effective_serial(config: Config, serial: str | None = None) -> str | None:
    """The serial this daemon is *for*: explicit arg, ``config.device.serial``, or ``AUA_SERIAL``.

    Single source of truth on purpose. ``socket_path`` used to resolve the fallback chain
    inline while ``start`` gated its ``--serial`` argv on the bare parameter, so
    ``start(config)`` with ``config.device.serial`` set spawned a **serial-less daemon on a
    serial-named socket**. It looked healthy — right socket, `daemon-start` ok — then failed
    every routed call with "multiple devices attached", because the child resolved its device
    with ``connect(None)``. Callers then stopped/restarted the daemon and gave up, losing the
    warm-state amortization the daemon exists to provide.
    """
    return serial or getattr(config.device, "serial", None) or os.environ.get("AUA_SERIAL")


def effective_platform(config: Config, platform: str | None = None) -> str:
    """Selected platform transported into and used to namespace a warm daemon."""

    return (
        str(
            platform
            or getattr(config.device, "platform", None)
            or os.environ.get("AUA_DEVICE__PLATFORM")
            or LEGACY_PLATFORM
        )
        .strip()
        .lower()
    )


def _short_socket_base(base: str) -> str:
    # macOS permits only 103 pathname bytes. TMPDIR there is often already very long,
    # so use the short system temporary root when the configured directory cannot fit.
    digest = hashlib.sha256(os.fsencode(os.path.abspath(base))).hexdigest()[:24]
    return f"/tmp/aua-{os.getuid()}/{digest}.daemon.sock"


def socket_path(config: Config, serial: str | None = None, *, platform: str | None = None) -> str:
    """Return a target-isolated Unix socket path within the macOS pathname limit.

    When a device serial is known (explicit arg, ``config.device.serial``, or
    ``AUA_SERIAL``), append its platform storage key so warm daemons can coexist.
    Preserve fitting paths; hash long keys and relocate overlong base directories.
    ``AUA_DAEMON_SOCKET`` remains an exact caller-selected override.
    """
    env = os.environ.get("AUA_DAEMON_SOCKET")
    if env:
        return os.path.expanduser(env)
    base = os.path.expanduser(config.daemon.socket)
    ser = effective_serial(config, serial)
    platform_name = effective_platform(config, platform)
    suffix = (
        TargetRef(platform_name, ser).storage_key
        if ser else ("" if platform_name == LEGACY_PLATFORM else platform_name)
    )
    candidate = f"{base}.{suffix}" if suffix else base
    if len(os.fsencode(candidate)) <= 103:
        return candidate
    # Retain the base prefix where possible so daemon discovery still finds siblings.
    # Hash the complete identity, including platform, rather than truncating a URL.
    identity = json.dumps([platform_name, ser.strip() if ser else None], ensure_ascii=False)
    # An empty @platform@ component cannot be a TargetRef storage key, so even an
    # actual target named after this digest cannot collide with the hash namespace.
    hashed_suffix = "@@" + hashlib.sha256(identity.encode()).hexdigest()[:24]
    candidate = f"{base}.{hashed_suffix}"
    if len(os.fsencode(candidate)) <= 103:
        return candidate
    short_base = _short_socket_base(base)
    candidate = f"{short_base}.{suffix}" if suffix else short_base
    if len(os.fsencode(candidate)) <= 103:
        return candidate
    return f"{short_base}.{hashed_suffix}"


# --------------------------------------------------------------------------- dispatch


def _result_ok(value: Any, *, compact: bool = False) -> dict[str, Any]:
    """Wrap a successful daemon result, publishing stable ids on the way out.

    Every response is built by `model_dump(mode="json")` — 53 call sites, all funnelling
    through here. That is the *internal* form, so without this the daemon handed back element
    ids as reading-order integers while the same payload carried stable ids in the parts the
    engine builds itself (`id`, `next_actions`, `meta.element_diff`): one response, two id
    spaces, naming the same controls. The dashboard reads the daemon directly, so that
    inconsistency was visible on screen.

    One funnel is the whole reason it goes here rather than at the 53 sites.
    """
    result = publish_ids(value)
    if isinstance(result, dict):
        from .agent_compact import compact_result
        from .observation_contract import prioritize_action

        result = compact_result(result) if compact else prioritize_action(result)
    return {"ok": True, "result": result}


def _result_err(code: str, message: str, hint: str | None = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if hint:
        err["hint"] = hint
    return {"ok": False, "error": err}


def _serialize(obj: Any) -> Any:
    """Convert pydantic models and lists thereof to JSON-able types."""
    from pydantic import BaseModel

    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, list):
        return [_serialize(item) for item in obj]
    return obj


def _adopt_client_owner(
    engine: Engine,
    owner: str | None,
    caller: Any = None,
    *,
    claim_device: bool = True,
) -> None:
    """Lease as the caller, not as this daemon.

    `resolve_owner` walks up to the first non-shell ancestor, so it answers a different name
    inside the detached daemon than in the CLI process that spawned it. The daemon then claimed
    the device under its own name, or — with the CLI holding the lease first — was refused by
    it. Measured 2026-08-10: the caller's own lease locked the caller out. `--owner` and
    `$AUA_OWNER` did not help, because neither ever crossed the socket; the agent that hit it
    read `leases.py`, `cli.py`, `engine.py` and `config.py` looking for why, and finished by
    setting `AUA_DAEMON__ENABLED=false` — turning the warm path off to get its work done.

    The lease belongs to whoever typed the command, so that is who the request now names.
    """
    from . import leases

    adopted_owner = leases.bind_owner_caller(owner, caller)
    if not adopted_owner:
        return
    if leases.same_owner_identity(adopted_owner, getattr(engine, "_lease_owner_resolved", None)):
        return
    reset = getattr(engine, "_reset_owner_transient_state", None)
    if callable(reset):
        # Finish device-free async map writes before changing the identity they may publish
        # into. Clearing first also makes a refused rebind safe: only warm caches are lost.
        reset()
    device = getattr(engine, "_device", None)
    connected_serial = getattr(device, "serial", None)
    config = getattr(engine, "config", None)
    bound_serial = connected_serial or getattr(getattr(config, "device", None), "serial", None)
    engine._lease_owner = adopted_owner
    engine._lease_serial = None
    engine._leased_serial_resolved = None
    engine._lease_generation_resolved = None
    engine._lease_owner_resolved = adopted_owner
    # Owner adoption is also used by host-only daemon commands. Reading ``engine.platform``
    # here would instantiate and validate an adapter even though no target operation is about
    # to run; the detached daemon already transported the selected strategy in its config.
    platform_name = effective_platform(config) if config is not None else LEGACY_PLATFORM
    if not claim_device:
        if config is None:
            return
        held = leases.primary_held_by(
            config.lease.registry_dir,
            adopted_owner,
            platform=platform_name,
        )
        if len(held) == 1:
            engine._lease_serial = held[0]
        return
    engine._lease_owner_resolved = None
    registry = getattr(getattr(config, "lease", None), "registry_dir", None)
    if bound_serial and config is not None:
        # A device-bound daemon claims for exactly its device. Letting the selection roam
        # here used to *acquire a different free emulator* for the caller and then refuse
        # to use it below — leaving that stray lease held for its full TTL, blocking other
        # agents from a device the caller never touched.
        with contextlib.suppress(AttributeError):
            if not config.device.serial:
                config.device.serial = bound_serial
    held_before: set[str] = set()
    if registry is not None:
        with contextlib.suppress(Exception):
            held_before = set(leases.held_by(registry, adopted_owner, platform=platform_name))
    leased_serial = engine._lease_device()  # raises when this owner may not have it
    if bound_serial and leased_serial and leased_serial != bound_serial:
        # A warm Engine cannot be rebound by changing only its lease metadata: its Device
        # object, caches, job manager and capture buffer all belong to the original serial.
        # Refuse rather than claim one emulator and operate on another.
        engine._lease_serial = None
        engine._lease_owner_resolved = None
        if registry is not None and leased_serial not in held_before:
            # Hand back only a lease this very call created; one the caller already held
            # belongs to their other session and must survive the refusal.
            with contextlib.suppress(Exception):
                leases.release(
                    registry,
                    leased_serial,
                    owner=adopted_owner,
                    platform=platform_name,
                )
        raise UsageError(
            f"this daemon is bound to {bound_serial}, but owner {owner!r} leased {leased_serial}",
            hint="Use the per-device daemon selected by the CLI, or pass --serial explicitly.",
            code="daemon_device_mismatch",
        )


_LEASE_FREE_COMMANDS = frozenset(
    {
        "development_tools_status", "development_tools_setup", "development_tools_catalogue",
        "development_tool", "preview_list", "preview_render", "preview_inspect", "preview_check",
        "journey_validate", "journey_start", "journey_status", "journey_record",
        "app_log_prefs",
        "app_log_prefs_set",
        "capture_explain",
        "capture_export",
        "capture_last",
        "capture_sheet",
        "capture_status",
        "flow_delete",
        "flow_save",
        "job_cancel",
        "job_list",
        "job_start",
        "job_status",
        "job_wait",
        "list_devices",
        "memory_update",
        "model_action",
        "model_agent_test",
        "model_chat",
        "model_status",
        "ping",
        "session_candidate_flow",
        "session_progress",
        "session_review",
    }
)


# Distinct wire commands are intentional. A legacy daemon must reject an
# unsupported assertion before the gesture, never run it and ignore "until".
_VERIFIED_COMMANDS = {
    "verify_tap": "tap", "verify_input": "input",
    "verify_key": "key", "verify_scroll": "scroll",
    "verify_select_option": "select_option",
}


def _action_name(request: dict[str, Any]) -> str:
    wire = str(request.get("cmd") or "")
    return _VERIFIED_COMMANDS.get(wire, wire)


def _verified_action(engine: Engine, request: dict[str, Any]) -> dict[str, Any]:
    """Keep dispatch, confirmation and final read under one device-use fence."""
    from .action_wait import adopted_action_fields, checking_dispatched_action
    from .engine_support import _parse_await_terms
    from .observation_contract import build_observation_contract

    cmd = _VERIFIED_COMMANDS[request["cmd"]]
    args = request.get("args")
    predicate = request.get("until")
    timeout = request.get("until_timeout", 30_000)
    poll = request.get("until_poll", 500)
    if not isinstance(predicate, str) or not predicate.strip():
        raise UsageError("verified actions require an until predicate")
    _parse_await_terms(predicate, require_positive=True)
    if any(type(n) is not int or n < 1 or n > 2_147_483_647 for n in (timeout, poll)):
        raise UsageError("until_timeout and until_poll must be positive milliseconds")
    if not isinstance(args, dict) or args.get("observe", True) is not True:
        raise UsageError("verified actions require an observation")
    if "_await_arrival" in args or (cmd == "input" and not isinstance(args.get("text"), str)):
        raise UsageError("invalid verified action arguments")
    method = getattr(engine, "input_text" if cmd == "input" else cmd)
    result = method(**args, _await_arrival=True)
    if result.ok and result.observation_present is not None:
        with checking_dispatched_action(predicate):
            awaited = engine.await_predicate(
                predicate, timeout_ms=timeout, poll_ms=poll, observe=True, adopt_action=True,
                **({"with_image": args["with_image"]} if "with_image" in args else {}),
            )
            for key, value in adopted_action_fields(
                awaited, predicate=predicate, requested_ms=timeout, previous_change=result.change,
            ).items():
                setattr(result, key, value)
    data = result.model_dump(mode="json")
    data["observation_contract"] = build_observation_contract(data, command=cmd)
    return _result_ok(data, compact=request.get("compact") is True)


def dispatch(engine: Engine, request: dict[str, Any]) -> dict[str, Any]:
    """Map a request dict to an Engine call and return a response dict.

    Args:
        engine: The live Engine instance.
        request: ``{"cmd": <str>, "args": {...}}``.

    Returns:
        ``{"ok": True, "result": ...}`` or ``{"ok": False, "error": {...}}``.
    """
    cmd = request.get("cmd", "")
    args: dict[str, Any] = request.get("args") or {}

    try:
        expected_policy = request.get("policy_fingerprint")
        if (
            cmd != "ping"
            and isinstance(expected_policy, str)
            and expected_policy
            and expected_policy != policy_config_fingerprint(engine.config)
        ):
            return _result_err(
                "policy_config_mismatch",
                "the warm daemon was started with a different local policy configuration",
                hint="Restart it: `aua daemon stop && aua daemon start`.",
            )
        expected_runtime = request.get("runtime_fingerprint")
        if (
            cmd != "ping"
            and isinstance(expected_runtime, str)
            and expected_runtime
            and expected_runtime != runtime_config_fingerprint(engine.config)
        ):
            return _result_err(
                "daemon_runtime_mismatch",
                "the warm daemon uses a different target runtime configuration",
                hint="AuA will replace it automatically; retry this command once.",
            )
        _adopt_client_owner(
            engine,
            request.get("owner"),
            request.get("caller"),
            claim_device=cmd not in _LEASE_FREE_COMMANDS,
        )
        # The CLI process learns between calls and the warm daemon reads that file. A cache
        # lasting for the daemon's lifetime made its enforced ceiling diverge from the value the
        # CLI reported after the first sample.
        engine._caller_profile_cache = False
        if cmd == "ping":
            return _result_ok(
                {
                    "pong": True,
                    "version": _aua_version(),
                    "policy_fingerprint": policy_config_fingerprint(engine.config),
                    "runtime_fingerprint": runtime_config_fingerprint(engine.config),
                }
            )

        if cmd == "model_status":
            return _result_ok(engine.model_control_status(**args))
        if cmd == "model_action":
            return _result_ok(engine.model_control_action(**args))
        if cmd == "model_agent_test":
            return _result_ok(engine.model_control_agent_test(**args))
        if cmd == "model_chat":
            return _result_ok(engine.model_control_chat(**args))

        from .jobs import manager_for, reject_if_active

        if cmd == "job_start":
            jobs = manager_for(engine)
            operation = str(args.get("operation", ""))
            job_args = {key: value for key, value in args.items() if key != "operation"}
            return _result_ok(jobs.start(operation, job_args))
        if cmd == "job_status":
            return _result_ok(
                manager_for(engine).status(
                    str(args.get("job_id") or ""),
                    recent_output=bool(args.get("recent_output", False)),
                )
            )
        if cmd == "job_wait":
            return _result_ok(
                manager_for(engine).wait(
                    str(args.get("job_id") or ""),
                    timeout_ms=int(args.get("timeout_ms", 5_000)),
                )
            )
        if cmd == "job_cancel":
            return _result_ok(
                manager_for(engine).cancel(
                    str(args.get("job_id") or ""),
                    wait_ms=int(args.get("wait_ms", 1_000)),
                )
            )
        if cmd == "job_list":
            return _result_ok(manager_for(engine).list(limit=int(args.get("limit", 20))))
        if hasattr(engine, "config"):
            reject_if_active(engine, _action_name(request))
        # A warm Engine keeps its Device between requests. Revalidate the accepted lease and
        # hold the physical-target fence before any command can reach that cached object.
        if cmd not in _LEASE_FREE_COMMANDS:
            begin_device_use = getattr(engine, "begin_device_use", None)
            if callable(begin_device_use):
                begin_device_use()

        if cmd in _VERIFIED_COMMANDS:
            return _verified_action(engine, request)
        if cmd == "analyze":
            result: Any = engine.analyze(**args)
            return _result_ok(result.model_dump(mode="json"), compact=request.get("compact") is True)

        elif cmd == "session_start":
            return _result_ok(engine.session_start(**args))

        elif cmd == "session_review":
            return _result_ok(engine.session_review(**args))

        elif cmd == "session_progress":
            return _result_ok(engine.session_progress(**args))

        elif cmd == "session_autopilot":
            return _result_ok(engine.session_autopilot(**args))

        elif cmd == "session_walk":
            return _result_ok(engine.session_walk(**args))

        elif cmd == "session_finish":
            return _result_ok(engine.session_finish(**args))

        elif cmd == "session_candidate_flow":
            return _result_ok(engine.session_candidate_flow(**args))

        elif cmd == "reach":
            return _result_ok(engine.reach(**args))

        elif cmd == "ask_screen":
            result = engine.ask_screen(**args)
            return _result_ok(result)

        elif cmd == "has":
            result = engine.has(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "inspect":
            result = engine.inspect(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "screenshot":
            result = engine.screenshot(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "set_files":
            result = engine.set_files(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "select_option":
            result = engine.select_option(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "tap":
            result = engine.tap(**args)
            return _result_ok(result.model_dump(mode="json"), compact=request.get("compact") is True)

        elif cmd == "long_press":
            result = engine.long_press(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "drag":
            result = engine.drag(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "mic_inject":
            result = engine.mic_inject(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "mic_speak":
            result = engine.mic_speak(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "tap_point":
            # The CLI's `--point` path dispatches this name. It was absent here, so
            # `tap-and-analyze --point` worked in-process and raised `unknown_command: tap_point`
            # whenever a daemon was warm — the configuration the skill guide recommends for speed.
            # `_route` deliberately raises a structured daemon error rather than falling back, so
            # the feature was simply invisible to anyone following that advice. Two sweep4 lanes hit
            # it and both dropped to `adb shell input tap`, losing the recorded step.
            result = engine.tap_point(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd in ("input", "input_text"):
            # Two names for one call: the CLI sends `input` from one path and `input_text` from
            # another (cli.py:1568). Only the first was handled.
            result = engine.input_text(**args)
            return _result_ok(result.model_dump(mode="json"), compact=request.get("compact") is True)

        elif cmd == "clear":
            result = engine.clear(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "swipe":
            result = engine.swipe(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "scroll":
            result = engine.scroll(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "scroll_to":
            result = engine.scroll_to(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "read_list":
            return _result_ok(engine.read_list(**args))

        elif cmd == "expect":
            result = engine.expect(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "await_predicate":
            result = engine.await_predicate(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "target_report":
            # Already a plain dict, not a model — it reports two nodes, not one result.
            return _result_ok(engine.target_report(**args))

        elif cmd == "key":
            result = engine.key(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "back_gesture":
            result = engine.back_gesture(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "back_until":
            result = engine.back_until(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "double_tap":
            result = engine.double_tap(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "hide_keyboard":
            result = engine.hide_keyboard(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "paste":
            result = engine.paste(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "copy_text":
            result = engine.copy_text(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "erase":
            result = engine.erase(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "clipboard_set":
            result = engine.clipboard_set(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "clipboard_get":
            result = engine.clipboard_get()
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "location_set":
            result = engine.location_set(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "orientation_set":
            result = engine.orientation_set(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "orientation_get":
            result = engine.orientation_get()
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "airplane_set":
            result = engine.airplane_set(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "airplane_toggle":
            result = engine.airplane_toggle()
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "network_status":
            result = engine.network_status()
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "network_offline":
            result = engine.network_offline(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "network_restore":
            result = engine.network_restore(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "network_profile_list":
            return _result_ok(engine.network_profile_list())

        elif cmd == "network_profile_status":
            result = engine.network_profile_status()
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "network_profile_apply":
            result = engine.network_profile_apply(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "network_profile_restore":
            result = engine.network_profile_restore(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "media_add":
            result = engine.media_add(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "record_start":
            result = engine.record_start(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "record_stop":
            result = engine.record_stop(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "clock_set":
            result = engine.clock_set(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "open_link":
            result = engine.open_link(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "resolve":
            result = engine.resolve(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "wait":
            # "for" is a Python keyword; remap "for_" ↔ "for" transparently.
            remapped = {("for_" if k == "for" else k): v for k, v in args.items()}
            result = engine.wait(**remapped)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "wait_stable":
            result = engine.wait_stable(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "wait_changed":
            result = engine.wait_changed(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "wait_after_change":
            result = engine.wait_after_change(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "hierarchy_fingerprint":
            return _result_ok({"fingerprint": engine.hierarchy_fingerprint()})

        elif cmd == "memory_update":
            # Returns a plain dict (not a pydantic model).
            return _result_ok(engine.memory_update(**args))

        elif cmd == "goto":
            # Memory autopilot — returns a plain dict (route/hops/handoff).
            return _result_ok(engine.goto(**args))

        elif cmd == "flow_run":
            # Whole-journey replay — returns a plain dict (steps_run/handoff).
            return _result_ok(engine.flow_run(**args))

        elif cmd == "flow_save":
            return _result_ok(engine.flow_save(**args))

        elif cmd == "flow_delete":
            return _result_ok(engine.flow_delete(**args))

        elif cmd == "navigate":
            # Autonomous planner-driven navigation — returns a plain dict.
            return _result_ok(engine.navigate(**args))

        elif cmd == "explore_mine":
            return _result_ok(engine.explore_mine(**args))

        elif cmd == "explore_plan":
            return _result_ok(engine.explore_plan(**args))

        elif cmd == "orient":
            # What the tool already knows about the foreground app (plain dict).
            return _result_ok(engine.orient())

        elif cmd == "list_devices":
            devices = engine.list_devices()
            return _result_ok(_serialize(devices))

        elif cmd == "app":
            result = engine.app(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "save_as":
            return _result_ok(engine.save_as(**args).model_dump(mode="json"))

        elif cmd == "app_list":
            return _result_ok(engine.app_list(**args))

        elif cmd == "app_attach":
            return _result_ok(engine.app_attach(**args))

        elif cmd == "app_window":
            return _result_ok(engine.app_window(**args).model_dump(mode="json"))

        elif cmd == "menu":
            return _result_ok(engine.menu(**args).model_dump(mode="json"))

        elif cmd == "do_steps":
            return _result_ok(engine.do_steps(**args).model_dump(mode="json"))

        elif cmd == "menu_find":
            return _result_ok(engine.menu_find(**args))

        elif cmd == "app_status":
            result = engine.app_status(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "shell":
            result = engine.shell(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "install_app":
            result = engine.install_app(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "helper_status":
            return _result_ok(engine.helper_status())

        elif cmd == "helper_install":
            return _result_ok(engine.helper_install(**args))

        elif cmd == "helper_enable":
            return _result_ok(engine.helper_enable())

        elif cmd == "run_model_on_device":
            return _result_ok(engine.run_model_on_device(**args))

        elif cmd == "helper_disable":
            return _result_ok(engine.helper_disable())

        elif cmd == "helper_remove":
            return _result_ok(engine.helper_remove())

        elif cmd == "database_list":
            return _result_ok(engine.database_list(**args))

        elif cmd == "database_schema":
            return _result_ok(engine.database_schema(**args))

        elif cmd == "database_query":
            return _result_ok(engine.database_query(**args))

        elif cmd == "database_execute":
            return _result_ok(engine.database_execute(**args))

        elif cmd == "database_backup":
            return _result_ok(engine.database_backup(**args))

        elif cmd == "database_backups":
            return _result_ok(engine.database_backups(**args))

        elif cmd == "database_restore":
            return _result_ok(engine.database_restore(**args))

        elif cmd == "datastore_list":
            return _result_ok(engine.datastore_list(**args))

        elif cmd == "datastore_get":
            return _result_ok(engine.datastore_get(**args))

        elif cmd == "datastore_set":
            return _result_ok(engine.datastore_set(**args))

        elif cmd == "datastore_backup":
            return _result_ok(engine.datastore_backup(**args))

        elif cmd == "datastore_backups":
            return _result_ok(engine.datastore_backups(**args))

        elif cmd == "datastore_restore":
            return _result_ok(engine.datastore_restore(**args))

        elif cmd == "logcat":
            return _result_ok(engine.logcat(**args))

        elif cmd == "logcat_mark":
            return _result_ok(engine.logcat_mark(**args))

        elif cmd == "app_log_prefs":
            return _result_ok(engine.app_log_prefs(**args))

        elif cmd == "app_log_prefs_set":
            return _result_ok(engine.app_log_prefs_set(**args))

        elif cmd == "suite_run":
            return _result_ok(engine.suite_run(**args))

        elif cmd == "dev_show":
            return _result_ok(engine.dev_show())

        elif cmd == "dev_anim":
            return _result_ok(engine.dev_anim(**args))

        elif cmd == "dev_crashes":
            return _result_ok(engine.dev_crashes(**args))

        elif cmd == "dev_profile":
            return _result_ok(engine.dev_profile(**args))

        elif cmd == "a11y_scroll":
            result = engine.a11y_scroll(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "a11y_action":
            result = engine.a11y_action(**args)
            return _result_ok(result.model_dump(mode="json"))

        elif cmd == "flags_set":
            return _result_ok(engine.flags_set(**args))

        elif cmd == "flags_apply":
            return _result_ok(engine.flags_apply(**args))

        elif cmd == "proxy_start":
            return _result_ok(engine.proxy_start(**args))

        elif cmd == "proxy_stop":
            return _result_ok(engine.proxy_stop())

        elif cmd == "mock_map":
            return _result_ok(engine.mock_map(**args))

        elif cmd == "mock_record":
            return _result_ok(engine.mock_record(**args))

        elif cmd == "mock_replay":
            return _result_ok(engine.mock_replay(**args))

        elif cmd == "capture_status":
            return _result_ok(engine.capture_status())

        elif cmd == "capture_last":
            return _result_ok(engine.capture_last(**args))

        elif cmd == "capture_export":
            return _result_ok(engine.capture_export(**args))

        elif cmd == "capture_sheet":
            return _result_ok(engine.capture_sheet(**args))

        elif cmd == "capture_explain":
            return _result_ok(engine.capture_explain(**args))

        elif cmd == "capture_on":
            return _result_ok(engine.capture_on())

        elif cmd == "capture_off":
            return _result_ok(engine.capture_off())

        elif cmd == "capture_prune":
            return _result_ok(engine.capture_prune())

        elif cmd == "capture_start":
            return _result_ok(engine.capture_start())

        elif cmd == "capture_stop":
            return _result_ok(engine.capture_stop())

        elif cmd in (
            "development_tool", "development_tools_status", "development_tools_setup",
            "development_tools_catalogue", "preview_list", "preview_render",
            "preview_inspect", "preview_check", "journey_validate", "journey_start",
            "journey_status", "journey_check", "journey_record", "journey_finish",
            "browser_status", "browser_logs", "browser_logs_clear",
            "browser_storage", "browser_storage_export", "browser_storage_import",
            "browser_storage_clear", "browser_cache_clear", "browser_reset",
            "browser_network_status", "browser_offline", "browser_throttle",
            "browser_cors_add", "browser_cors_clear", "browser_proxy_set", "browser_proxy_clear",
            "browser_har_start", "browser_har_stop", "browser_har_replay", "browser_har_clear",
            "browser_mock_add", "browser_mock_clear", "browser_pages", "browser_page_select",
            "browser_page_close", "browser_trace_start", "browser_trace_stop",
        ):
            return _result_ok(getattr(engine, cmd)(**args))

        else:
            return _result_err(
                "unknown_command",
                f"unknown command: {cmd!r}",
                hint="Valid commands: ping, analyze, has, inspect, screenshot, "
                "tap, long_press, drag, mic_inject, mic_speak, double_tap, input, clear, swipe, scroll, scroll_to, read_list, expect, key, back_gesture, "
                "hide_keyboard, paste, copy_text, erase, clipboard_set, clipboard_get, "
                "location_set, orientation_set, orientation_get, airplane_set, airplane_toggle, "
                "network_status, network_offline, network_restore, "
                "network_profile_list, network_profile_status, network_profile_apply, "
                "network_profile_restore, "
                "media_add, record_start, record_stop, clock_set, open_link, resolve, wait, wait_stable, "
                "wait_changed, wait_after_change, "
                "job_start, job_status, job_wait, job_cancel, job_list, "
                "memory_update, goto, flow_run, flow_save, navigate, orient, list_devices, app, "
                "app_status, shell, install_app, "
                "database_list, database_schema, database_query, database_execute, "
                "database_backup, database_backups, database_restore, "
                "datastore_list, datastore_get, datastore_set, datastore_backup, "
                "datastore_backups, datastore_restore, "
                "logcat, logcat_mark, app_log_prefs, app_log_prefs_set, "
                "suite_run, dev_show, dev_anim, dev_crashes, dev_profile, "
                "a11y_scroll, a11y_action, flags_set, flags_apply, proxy_start, proxy_stop, "
                "mock_map, mock_record, mock_replay, capture_status, capture_last, capture_export, "
                "capture_sheet, "
                "capture_explain, capture_on, capture_off, capture_prune, capture_start, capture_stop",
            )

    except AuaError as exc:
        err = exc.to_dict()["error"]
        return {"ok": False, "error": err}

    except Exception as exc:  # noqa: BLE001 — generic fallback
        logger.exception("unhandled error in dispatch cmd=%r", cmd)
        return _result_err("internal_error", str(exc))
    finally:
        release_device_use = getattr(engine, "release_device_use", None)
        if callable(release_device_use):
            with contextlib.suppress(Exception):
                release_device_use()


# --------------------------------------------------------------------------- server


# True while this interpreter is running the accept loop. See the note in `serve`.
_SERVING = False


def serving() -> bool:
    """Is this process the warm daemon?"""

    return _SERVING


def serve(
    engine: Engine,
    sock_path: str,
    *,
    ready_event: threading.Event | None = None,
    _stop_event: threading.Event | None = None,
) -> None:
    """Run the daemon accept loop (blocking) on the unix socket at *sock_path*.

    Unlinks any stale socket file before binding.  Sets *ready_event* once the
    socket is listening.  Removes the socket file on shutdown.

    Args:
        engine: The warm Engine to dispatch requests to.
        sock_path: Path to create the AF_UNIX socket.
        ready_event: If given, set() once the server is listening.
        _stop_event: Internal test hook; stop loop when set.
    """
    # Say plainly, in-process, that this interpreter is the warm daemon. Two traps here and
    # both were hit. Deriving it from the pidfile does not work from in here: `socket_path`
    # appends the serial, the daemon's own configured socket already carries it, so the
    # lookup lands on a path that never exists and reports the device free — backwards.
    #
    # And the flag has to be set on the *imported* module, not this one. The daemon runs as
    # `python -m android_ui_analyser.daemon`, so this code executes inside a module object
    # called `__main__`; everyone else reads `android_ui_analyser.daemon`, which is a second,
    # separate object. Setting a plain module global here marks the copy nobody reads, and
    # `serving()` keeps answering False inside the daemon itself.
    import android_ui_analyser.daemon as _canonical

    _canonical._SERVING = True

    # Remove stale socket.
    with contextlib.suppress(FileNotFoundError):
        os.unlink(sock_path)

    # Ensure parent directory.
    Path(sock_path).parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(sock_path)
        srv.listen(_SOCKET_BACKLOG)
        srv.settimeout(0.5)  # non-blocking so we can check _stop_event

        logger.info("daemon listening on %s", sock_path)
        write_pidfile(
            sock_path + ".pid",
            platform=effective_platform(engine.config),
            target_id=effective_serial(engine.config),
        )  # so `daemon stop` / `daemon reap` can find us
        engine.capture_service_start()
        push_hub = None
        push_port = int(getattr(engine.config.daemon, "push_ws_port", 0) or 0)
        if push_port > 0:
            from .push import PushHub

            push_hub = PushHub()
            with contextlib.suppress(Exception):
                push_hub.start(push_port)
                push_hub.start_watcher(
                    lambda: engine.hierarchy_fingerprint(background=True),
                    interval_ms=int(engine.config.daemon.watch_interval_ms),
                    serial=getattr(engine._device, "serial", None)
                    if engine._device is not None
                    else engine.config.device.serial,
                )
                logger.info("push WebSocket on 127.0.0.1:%d", push_port)
        if ready_event is not None:
            ready_event.set()

        activity = _Activity()
        while True:
            if _stop_event is not None and _stop_event.is_set():
                break

            try:
                conn, _ = srv.accept()
            except TimeoutError:
                if _idle_tick(engine, activity):
                    logger.info("daemon idle for %.0fs; shutting down", activity.idle_s())
                    break
                continue

            activity.touch()
            with contextlib.suppress(Exception):
                engine.capture_idle_resume()

            try:
                _handle_connection(engine, conn, activity)
            except Exception:  # noqa: BLE001
                logger.exception("error handling connection")
            finally:
                with contextlib.suppress(OSError):
                    conn.close()

    finally:
        engine.capture_service_stop()
        with contextlib.suppress(Exception):
            from .jobs import manager_for

            manager_for(engine).shutdown()
        # Release the device + its on-device uiautomator2 server so the UiAutomation slot
        # is free for adb/Maestro after the daemon exits (otherwise it leaks).
        with contextlib.suppress(Exception):
            if "push_hub" in locals() and push_hub is not None:
                push_hub.stop()
        with contextlib.suppress(Exception):
            engine.close()
        srv.close()
        removed = _remove_owned_daemon_files(sock_path, owner_pid=os.getpid())
        logger.info(
            "daemon stopped, %s: %s",
            "socket removed" if removed else "successor socket preserved",
            sock_path,
        )


def _journal_dispatch(
    engine: Engine,
    request: dict[str, Any],
    response: dict[str, Any],
    *,
    duration_ms: float,
    source: str = "daemon",
) -> str | None:
    # Verified input has exactly the same redaction rules as ordinary input.
    # Keep the predicate outside the arguments saved by the journal.
    cmd = _action_name(request)
    if request.get("journal") is False:
        return None
    if cmd in {"ping", "capture_status"}:
        return None
    serial = None
    with contextlib.suppress(Exception):
        serial = getattr(engine._device, "serial", None) if engine._device is not None else None
    if not serial:
        with contextlib.suppress(Exception):
            serial = engine.config.device.serial
    from . import journal as journal_mod

    nested = response.get("result")
    ok = bool(response.get("ok")) and not (isinstance(nested, dict) and nested.get("ok") is False)
    extra = {"invocation_id": request["invocation_id"]} if request.get("invocation_id") else {}
    component = request.get("journal_component")
    if isinstance(component, dict):
        extra.update(
            {
                key: component[key]
                for key in ("parent_command", "component", "component_index", "component_count")
                if key in component
            }
        )
    expected_error_code = request.get("expected_error_code")
    if isinstance(expected_error_code, str) and expected_error_code:
        error_value = response.get("error")
        actual_error_code = error_value.get("code") if isinstance(error_value, dict) else None
        extra.update(
            {
                "expected_error_code": expected_error_code,
                "expected_error_matched": actual_error_code == expected_error_code,
            }
        )
    return journal_mod.record(
        cache_dir=engine.config.cache.dir,
        serial=serial,
        platform=effective_platform(engine.config),
        source=source,
        cmd=cmd,
        args=request.get("args") if isinstance(request.get("args"), dict) else {},
        ok=ok,
        duration_ms=duration_ms,
        result=response.get("result"),
        error=(
            response.get("error")
            if response.get("error")
            else (
                {"code": "result_not_ok", "message": "command returned ok=false"}
                if not ok
                else None
            )
        ),
        extra=extra or None,
        owner=request.get("owner") or getattr(engine, "_lease_owner_resolved", None),
        privacy_cmd=(
            str(request["journal_privacy_cmd"]) if request.get("journal_privacy_cmd") else None
        ),
    )


def _decorate_requested_response(
    engine: Engine,
    request: dict[str, Any],
    response: dict[str, Any],
    *,
    duration_ms: float | None = None,
) -> dict[str, Any]:
    """Attach response-local coaching in the warm process when the CLI requests it.

    The server marks successful decoration explicitly. A newer CLI can therefore avoid doing
    the work again, while retaining a safe client-side fallback when it reaches an older daemon
    that ignores ``decorate_response``. The coaching boundary recognizes session methods that
    already returned progress/policy and preserves those values without refreshing them again.
    """

    if request.get("decorate_response") is not True or response.get("ok") is not True:
        return response
    cmd = _action_name(request)
    try:
        from .coaching import decorate_result

        decorate_kwargs: dict[str, Any] = {
            "args": request.get("args") if isinstance(request.get("args"), dict) else None,
            "current_recorded": False,
        }
        if request.get("invocation_id"):
            decorate_kwargs["invocation_id"] = str(request["invocation_id"])
        if duration_ms is not None:
            decorate_kwargs["duration_ms"] = duration_ms
        result = decorate_result(
            engine,
            cmd,
            response.get("result"),
            **decorate_kwargs,
        )
        if request.get("compact") is True and isinstance(result, dict):
            from .agent_compact import compact_result

            result = compact_result(result)
    except Exception:  # pragma: no cover - coaching is optional; caller retains its fallback
        logger.exception("daemon response decoration failed for cmd=%r", cmd)
        return response
    return {**response, "result": result, "response_decorated": True}


def _handle_connection(
    engine: Engine, conn: socket.socket, activity: _Activity | None = None
) -> None:
    """Read newline-delimited JSON requests and write newline-delimited JSON responses."""
    buf = b""
    conn.settimeout(30.0)

    try:
        while True:
            try:
                chunk = conn.recv(4096)
            except TimeoutError:
                break
            if not chunk:
                break
            buf += chunk

            # Process all complete lines in the buffer.
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                line = line.strip()
                if not line:
                    continue
                if activity is not None:
                    activity.touch()
                t0 = time.monotonic()
                try:
                    request = json.loads(line)
                except json.JSONDecodeError as exc:
                    response = _result_err("parse_error", f"invalid JSON: {exc}")
                    request = {"cmd": "?", "args": {}}
                else:
                    response = dispatch(engine, request)
                duration_ms = (time.monotonic() - t0) * 1000.0
                response = _decorate_requested_response(
                    engine,
                    request,
                    response,
                    duration_ms=duration_ms,
                )
                journal_detail_id = None
                with contextlib.suppress(Exception):
                    journal_detail_id = _journal_dispatch(
                        engine,
                        request if isinstance(request, dict) else {},
                        response,
                        duration_ms=duration_ms,
                    )
                if journal_detail_id:
                    response["journal_detail_id"] = journal_detail_id

                compact = isinstance(request, dict) and request.get("compact") is True
                resp_bytes = json.dumps(
                    response, ensure_ascii=False, separators=(",", ":") if compact else None,
                ).encode() + b"\n"
                conn.sendall(resp_bytes)
    except OSError:
        pass  # connection closed by peer


# --------------------------------------------------------------------------- client


# Commands that can block for a long time without being told a deadline; one that IS told a
# deadline gets its socket budget from that number, whatever the command is called.
_LONG_POLL_COMMANDS = frozenset(
    {
        "wait",
        "wait_stable",
        "wait_changed",
        "wait_after_change",
        "await_predicate",
        "back_until",
        "goto",
        "flow_run",
        "navigate",
        "reach",
        "session_finish",
        "session_candidate_flow",
        "mic_inject",
        "mic_speak",
        # `install_app` normally carries its own `timeout_ms`, which sizes the socket exactly. This
        # is the floor for a caller that omits it: pushing an APK to a cold emulator routinely
        # outlasts the 5s default, and a socket that expires mid-install answers
        # `daemon_outcome_unknown` for an install that was in fact still running.
        "install_app",
        "helper_install",
        "helper_enable",
        "run_model_on_device",
        "helper_remove",
    }
)


def _mic_request_timeout(cmd: str, args: dict[str, Any]) -> float:
    """Bound a daemon wait above every allowed audio/synthesis/control phase."""

    roll_s = 0.0
    for key in ("pre_roll_ms", "post_roll_ms"):
        value = args.get(key, 250)
        if isinstance(value, (int, float)):
            roll_s += max(0.0, float(value) / 1000.0)
    # Observation and the gRPC duration-derived deadline need headroom beyond the media itself.
    buffer_s = 60.0
    if cmd == "mic_speak":
        # These are protocol bounds, not backend calls: synthesis gets 120 s and every adapter
        # must reject generated media longer than AUA's public five-minute input ceiling.
        return 120.0 + 300.0 + roll_s + buffer_s
    path = args.get("wav_path")
    if isinstance(path, (str, Path)):
        with contextlib.suppress(Exception), wave.open(str(path), "rb") as wav:
            rate = wav.getframerate()
            if rate > 0:
                return wav.getnframes() / rate + roll_s + buffer_s
    return 60.0 + roll_s


class DaemonClient:
    """Minimal client for the daemon unix socket.

    Usage::

        with DaemonClient(sock_path) as client:
            ok = client.ping()
            resp = client.call("analyze", source="auto")
    """

    def __init__(
        self,
        sock_path: str,
        *,
        timeout: float | None = None,
        owner: str | None = None,
        invocation_id: str | None = None,
        expected_error_code: str | None = None,
        policy_fingerprint: str | None = None,
        runtime_fingerprint: str | None = None,
        decorate_response: bool = False,
        journal_privacy_cmd: str | None = None,
        journal_component: dict[str, Any] | None = None,
    ) -> None:
        self._sock_path = sock_path
        self._timeout = 5.0 if timeout is None else timeout
        self._uses_default_timeout = timeout is None
        # Resolved in THIS process; the daemon would resolve a different name. See
        # `_adopt_client_owner`.
        self._owner = owner
        if owner:
            from . import leases

            self._caller = leases.owner_caller(owner)
        else:
            self._caller = None
        self._invocation_id = invocation_id
        self._expected_error_code = expected_error_code
        self._policy_fingerprint = policy_fingerprint
        self._runtime_fingerprint = runtime_fingerprint
        self._decorate_response = decorate_response
        self._journal_privacy_cmd = journal_privacy_cmd
        self._journal_component = journal_component

    def __enter__(self) -> DaemonClient:
        return self

    def __exit__(self, *_: Any) -> None:
        pass  # Each call() opens and closes its own connection for simplicity.

    def call(self, cmd: str, **args: Any) -> dict[str, Any]:
        """Send one request and return the parsed response dict.

        Does NOT raise on ok=False — caller decides what to do.

        Pass ``journal=False`` to skip the agent I/O journal (dashboard / internal polls).
        """
        journal = args.pop("journal", True)
        request: dict[str, Any] = {"cmd": cmd, "args": args}
        if journal is False:
            request["journal"] = False
        if self._owner:
            request["owner"] = self._owner
        if self._caller:
            request["caller"] = self._caller
        if self._invocation_id:
            request["invocation_id"] = self._invocation_id
        if self._expected_error_code:
            request["expected_error_code"] = self._expected_error_code
        if self._policy_fingerprint:
            request["policy_fingerprint"] = self._policy_fingerprint
        if self._runtime_fingerprint:
            request["runtime_fingerprint"] = self._runtime_fingerprint
        if self._decorate_response:
            request["decorate_response"] = True
        if self._journal_component:
            request["journal_component"] = self._journal_component
        if self._journal_privacy_cmd:
            request["journal_privacy_cmd"] = self._journal_privacy_cmd
        payload = json.dumps(request, ensure_ascii=False).encode() + b"\n"

        # A request that carries its own deadline needs a socket timeout above it. Naming the
        # long-poll commands instead was a list that drifted: `await_predicate` — every global
        # `--until` — was absent, so any predicate slower than the 5s default timed out at the
        # socket, `_route` swallowed it as "daemon unavailable" and ran the whole wait AGAIN
        # in-process. Measured 2026-08-10: one wrong `--until` cost 31.0s in the daemon plus
        # 31.7s in the CLI — 62s of a 99s run, silently doubled.
        timeout = self._timeout
        ms = args.get("timeout_ms")
        if isinstance(ms, (int, float)) and ms > 0:
            timeout = max(timeout, ms / 1000.0 + 5.0)
        elif isinstance(args.get("timeout_s"), (int, float)) and args["timeout_s"] > 0:
            # Optional development operations include builds, deploys and trace retrieval.
            # The client must outlive their process budget plus post-action observation.
            timeout = max(timeout, float(args["timeout_s"]) + 60.0)
        elif cmd in {"mic_inject", "mic_speak"}:
            # Never let the caller's socket expire while a hold/stream may still be active.
            # inject derives from the already caller-validated WAV; speak budgets the bounded
            # synthesizer plus the maximum accepted generated WAV.
            timeout = max(timeout, _mic_request_timeout(cmd, args))
        elif cmd == "do_steps":
            # Giving up on the answer would leave the caller unsure which steps ran.
            timeout = max(timeout, 60.0, 20.0 * len(args.get("steps") or ()))
        elif cmd in {"scroll", "scroll_to", "read_list"}:
            # Each page is read back before the next one. A long read outlives the usual budget,
            # and giving up on the answer would leave the caller unsure how far it went.
            steps = max(
                int(args.get("pages") or 0),
                int(args.get("max_swipes") or 0),
                int(args.get("max_steps") or 0)
                if args.get("to_end") or args.get("to_start")
                else 0,
            )
            timeout = max(timeout, 60.0, 20.0 + 6.0 * steps)
        elif cmd in _LONG_POLL_COMMANDS:
            timeout = max(timeout, 60.0)
        elif self._uses_default_timeout and cmd != "ping":
            # Post-action observation may legitimately take more than five seconds (for
            # example while Android resumes a cached activity).  The old five-second socket
            # default made the caller time out while the daemon kept working, then `_route`
            # replayed the same mutation in-process.  Normal routed work gets a response
            # budget generous enough for local perception; explicit health probes keep their
            # caller-selected short timeout.
            timeout = max(timeout, 60.0)

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        request_may_have_arrived = False
        try:
            sock.connect(self._sock_path)
            # `sendall` can fail after a partial write, so uncertainty begins before it is
            # called, not after it returns.
            request_may_have_arrived = True
            sock.sendall(payload)

            # Read until newline.
            buf = b""
            while b"\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk

            line = buf.split(b"\n", 1)[0]
            if not line:
                raise OSError("daemon closed the connection without a response")
            response = json.loads(line)
            if not isinstance(response, dict):
                raise ValueError("daemon response is not an object")
            return response
        except DaemonOutcomeUnknownError:
            raise
        except (OSError, ValueError) as exc:
            if request_may_have_arrived:
                raise DaemonOutcomeUnknownError(
                    f"the daemon may have accepted `{cmd}` but its response was not received",
                    hint=(
                        "Do not repeat the action. Wait for the daemon, then inspect the current "
                        "screen once; use that observation to decide the next step."
                    ),
                ) from exc
            raise
        finally:
            with contextlib.suppress(OSError):
                sock.close()

    def ping(self) -> bool:
        """Return True if the daemon responds to a ping, False otherwise."""
        return self.pong_version() is not False

    def pong_version(self) -> str | None | bool:
        """Ping and return the daemon's aua version: a string, ``None`` (old daemon that
        predates version reporting), or ``False`` if the daemon is down/unresponsive."""
        try:
            resp = self.call("ping")
            result = resp.get("result")
            if not resp.get("ok"):
                return False
            if result == "pong":  # pre-version-reporting daemon
                return None
            if isinstance(result, dict) and result.get("pong"):
                return result.get("version")
            return False
        except (OSError, json.JSONDecodeError, DaemonOutcomeUnknownError):
            # A daemon mid-shutdown may accept the connection but send nothing (empty line
            # → JSONDecodeError); treat any non-response as "not running".
            return False

    def pong_policy_fingerprint(self) -> str | None | bool:
        """Return the daemon's policy identity, ``None`` for an older daemon, or ``False``
        when no ping response can be obtained."""
        try:
            resp = self.call("ping")
            result = resp.get("result")
            if not resp.get("ok"):
                return False
            if isinstance(result, dict) and result.get("pong"):
                fingerprint = result.get("policy_fingerprint")
                return fingerprint if isinstance(fingerprint, str) and fingerprint else None
            if result == "pong":
                return None
            return False
        except (OSError, json.JSONDecodeError, DaemonOutcomeUnknownError):
            return False

    def pong_runtime_fingerprint(self) -> str | None | bool:
        """Return the daemon's target-runtime identity, or False when unavailable."""

        try:
            resp = self.call("ping")
            result = resp.get("result")
            if not resp.get("ok"):
                return False
            if isinstance(result, dict) and result.get("pong"):
                fingerprint = result.get("runtime_fingerprint")
                return fingerprint if isinstance(fingerprint, str) and fingerprint else None
            return None if result == "pong" else False
        except (OSError, json.JSONDecodeError, DaemonOutcomeUnknownError):
            return False


def _source_fingerprint() -> str:
    """Hash of the package's .py bytes, captured ONCE at import.

    A daemon holds its modules in memory, so editing a source file is invisible to it: it
    keeps serving the old code while the version string still matches, and the caller gets
    stale answers with no signal. Computing this at import time means the value describes
    what this process actually LOADED — a CLI started later sees a different fingerprint,
    and the existing version-skew path then does the right thing on its own.

    Content, not mtime: the CLI and the daemon routinely run from two different trees (an
    installed copy vs. the repo), and `install.sh` rewrites mtimes without changing a line.
    An mtime fingerprint therefore reported skew for byte-identical code, which silently
    dropped every call onto the in-process path — a ~6x slowdown announced only in a log line.
    """
    digest = hashlib.blake2b(digest_size=8)
    root = Path(__file__).resolve().parent
    for path in sorted(root.rglob("*.py")):
        with contextlib.suppress(OSError):
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


_LOADED_SOURCE = _source_fingerprint()


def _aua_version() -> str:
    from . import __version__

    return f"{__version__}+src{_LOADED_SOURCE}"


# --------------------------------------------------------------------------- lifecycle


def _roll_log(path: Path) -> None:
    """Roll daemon.log once it gets large — it is raw stdout/stderr, so nothing bounds it."""
    with contextlib.suppress(OSError):
        if path.exists() and path.stat().st_size > _LOG_ROLL_BYTES:
            path.replace(path.with_name(path.name + ".1"))


def _socket_alive(sock: str) -> bool:
    """Return True if a daemon answers at the explicit socket path *sock*."""
    try:
        with DaemonClient(sock, timeout=2.0) as client:
            return client.ping()
    except (OSError, AuaError):
        return False


def _socket_process_alive(sock: str) -> bool:
    """Return whether the pidfile names a live daemon process for *sock*.

    AUA's daemon intentionally serves one Engine call at a time.  A health ping timing out while
    that process is busy is not evidence that it died, and must never authorize another process
    to take over the same device.
    """
    pid, _ = read_pidfile(sock + ".pid")
    return pid is not None and _pid_alive(pid)


def process_running(
    config: Config, *, serial: str | None = None, platform: str | None = None
) -> bool:
    """Return whether the daemon process for this config still owns its socket/device."""
    return _socket_process_alive(socket_path(config, serial=serial, platform=platform))


def is_running(config: Config) -> bool:
    """Return True if a daemon is live at *config*'s socket path."""
    sock = socket_path(config)
    return _socket_process_alive(sock) or _socket_alive(sock)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def write_pidfile(
    path: str | Path,
    *,
    platform: str = LEGACY_PLATFORM,
    target_id: str | None = None,
) -> None:
    """Record pid + interpreter so :func:`reap` can recognise our own orphans later."""
    with contextlib.suppress(OSError):
        Path(path).write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "exe": sys.executable,
                    "platform": str(platform).strip().lower(),
                    "target_id": target_id,
                    "serial": target_id,
                }
            )
        )


def read_pidfile_metadata(path: str | Path) -> dict[str, Any]:
    """Structured daemon identity; legacy pidfiles default to Android."""

    try:
        raw = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    if isinstance(raw, int):
        return {"pid": raw, "platform": LEGACY_PLATFORM}
    if not isinstance(raw, dict):
        return {}
    out = dict(raw)
    out.setdefault("platform", LEGACY_PLATFORM)
    target_id = out.get("target_id") or out.get("serial")
    if isinstance(target_id, str) and target_id:
        out["target_id"] = target_id
        out["serial"] = target_id
    return out


def read_pidfile(path: str | Path) -> tuple[int | None, str | None]:
    """Return ``(pid, interpreter)``; interpreter is None for legacy bare-int pidfiles."""
    data = read_pidfile_metadata(path)
    if not data:
        return None, None
    pid = data.get("pid")
    exe = data.get("exe")
    return (int(pid) if isinstance(pid, int) else None), (exe if isinstance(exe, str) else None)


def _remove_owned_daemon_files(sock: str, *, owner_pid: int) -> bool:
    """Remove socket ownership files only when their pidfile still names this daemon.

    An older process can survive after its socket is unlinked and a successor binds the same
    pathname.  Its eventual ``serve`` cleanup must not unlink the successor's live socket and
    pidfile, or that successor becomes an invisible second device controller.
    """
    pid_file = sock + ".pid"
    pid, _ = read_pidfile(pid_file)
    if pid != owner_pid:
        logger.warning(
            "daemon %s no longer owns %s (pidfile names %s); preserving successor files",
            owner_pid,
            sock,
            pid,
        )
        return False
    for path in (sock, pid_file):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
    return True


def reap(config: Config) -> dict[str, Any]:
    """Clean up daemons that outlived the session that spawned them.

    Drops pid/socket pairs whose process is gone, and terminates live daemons whose
    interpreter no longer exists — an agent's throwaway venv is deleted long before the
    daemon it spawned notices, and the survivor keeps polling the device forever.

    The interpreter path comes from the pidfile the daemon wrote about itself, not from
    ``ps``: ``comm`` truncates, and a truncated path that fails to resolve would read as an
    orphan and kill a healthy daemon. A legacy pidfile carries no interpreter, so a live
    process behind one is always left alone.
    """
    cache_dir = Path(config.cache.dir).expanduser()
    reaped: list[dict[str, Any]] = []
    pid_files = set(cache_dir.glob("daemon.sock*.pid"))
    socket_config = getattr(config, "daemon", None)
    if socket_config is not None:
        override = os.environ.get("AUA_DAEMON_SOCKET")
        base = Path(os.path.expanduser(override or socket_config.socket))
        bases = [base] if override else [base, Path(_short_socket_base(str(base)))]
        for prefix in bases:
            pid_files.update(prefix.parent.glob(prefix.name + ".*.pid"))
            if Path(str(prefix) + ".pid").exists():
                pid_files.add(Path(str(prefix) + ".pid"))
    for pid_file in sorted(pid_files):
        sock = str(pid_file)[: -len(".pid")]
        pid, exe = read_pidfile(pid_file)
        if pid is None:
            continue
        alive = _pid_alive(pid)
        orphaned = alive and exe is not None and not Path(exe).exists()
        if alive and not orphaned:
            continue
        if alive:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.kill(pid, signal.SIGTERM)
        for path in (sock, str(pid_file)):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
        reaped.append({"pid": pid, "socket": sock, "reason": "orphaned_venv" if alive else "dead"})
    return {"ok": True, "action": "daemon-reap", "reaped": reaped, "count": len(reaped)}


def running_version(config: Config) -> str | None | bool:
    """The live daemon's aua version (string / None if unknown / False if down)."""
    sock = socket_path(config)
    try:
        with DaemonClient(sock, timeout=2.0) as client:
            version = client.pong_version()
    except (OSError, AuaError):
        version = False
    # A busy serialized daemon cannot answer the ping until its current device operation
    # completes.  Preserve the historical `None` meaning of "live, version unavailable" so
    # routing queues on that process instead of falling back concurrently.
    if version is False and _socket_process_alive(sock):
        return None
    return version


def running_policy_fingerprint(config: Config) -> str | None | bool:
    """The live daemon's policy identity (``None`` means a pre-fingerprint daemon)."""
    try:
        client = DaemonClient(socket_path(config), timeout=2.0)
        return client.pong_policy_fingerprint()
    except (OSError, AuaError, AttributeError):
        return False


def running_runtime_fingerprint(config: Config) -> str | None | bool:
    """The live daemon's target-runtime identity (None means a legacy daemon)."""

    try:
        client = DaemonClient(socket_path(config), timeout=2.0)
        return client.pong_runtime_fingerprint()
    except (OSError, AuaError, AttributeError):
        return False


def start(
    config: Config, *, serial: str | None = None, platform: str | None = None
) -> dict[str, Any]:
    """Start the daemon as a detached background process.

    Returns a dict with keys ``running``, ``pid``, and ``socket``.
    """
    # Resolve once, use for BOTH the socket name and the child's argv. Gating the argv on
    # the bare parameter while the socket fell back to config/env is what produced a
    # serial-less daemon answering on a serial-named socket.
    serial = effective_serial(config, serial)
    platform_name = effective_platform(config, platform)
    sock = socket_path(config, serial=serial, platform=platform_name)

    # Adopt on the socket we are about to bind, not on the config-derived one: with an
    # explicit --serial those differ, and checking the wrong one spawns a second daemon
    # for a device that already has one.
    if _socket_process_alive(sock):
        pid, _ = read_pidfile(sock + ".pid")
        return {
            "running": True,
            "pid": pid,
            "socket": sock,
            "status": "already_running",
            "platform": platform_name,
            "target_id": serial,
            "serial": serial,
        }
    if _socket_alive(sock):
        return {
            "running": True,
            "pid": None,
            "socket": sock,
            "status": "already_running",
            "platform": platform_name,
            "target_id": serial,
            "serial": serial,
        }

    with contextlib.suppress(Exception):
        reap(config)

    cache_dir = Path(config.cache.dir).expanduser()
    cache_dir.mkdir(parents=True, exist_ok=True)
    log_path = cache_dir / "daemon.log"
    _roll_log(log_path)

    cmd = [sys.executable, "-m", "android_ui_analyser.daemon", "--socket", sock]
    cmd += ["--platform", platform_name]
    if serial:
        cmd += ["--serial", serial]

    log_fh = open(log_path, "a")  # noqa: SIM115 — kept open for child stdout/stderr
    try:
        # Do not put opaque plugin options in argv or the environment. Both are routinely
        # inspected in diagnostics, and Config deliberately tolerates/masks an accidentally
        # pasted literal secret. An anonymous inherited file has no pathname to retain, and the
        # child receives the exact selected option tree before constructing its adapter.
        with (
            tempfile.TemporaryFile(mode="w+b") as platform_options,
            tempfile.TemporaryFile(mode="w+b") as observation,
        ):
            platform_options.write(_platform_options_payload(config, platform_name))
            platform_options.seek(0)
            options_fd = platform_options.fileno()
            cmd += ["--platform-options-fd", str(options_fd)]
            observation.write(encode_platform_options(_observation_settings(config)))
            observation.seek(0)
            settings_fd = observation.fileno()
            cmd += ["--observation-settings-fd", str(settings_fd)]
            proc = subprocess.Popen(
                cmd,
                stdout=log_fh,
                stderr=log_fh,
                env=_daemon_environment(config),
                start_new_session=True,
                close_fds=True,
                pass_fds=(options_fd, settings_fd),
            )
    finally:
        log_fh.close()

    # Wait until daemon is live or timeout. Poll the socket we spawned, at the poll
    # interval — the old arithmetic slept a flat 5s per turn, so the loop ran once and
    # reported "timeout" for a daemon that had in fact come up, and the caller spawned again.
    deadline = time.monotonic() + _START_TIMEOUT
    while time.monotonic() < deadline:
        if _socket_alive(sock):
            return {
                "running": True,
                "pid": proc.pid,
                "socket": sock,
                "status": "started",
                "platform": platform_name,
                "target_id": serial,
                "serial": serial,
            }
        time.sleep(_START_POLL_INTERVAL)

    return {
        "running": False,
        "pid": proc.pid,
        "socket": sock,
        "status": "timeout",
        "platform": platform_name,
        "target_id": serial,
        "serial": serial,
    }


def live_sockets(config: Config) -> list[str]:
    """Every daemon socket currently answering, not just this config's.

    `socket_path` appends the serial when one is known, so `--serial X` and a bare call are
    two different daemons. `stop` only ever knew about its own, and answered `ok: true` while
    a sibling kept serving — the caller's next command silently went to a process the stop was
    supposed to have ended. That is how a daemon carrying older code survived a restart and
    answered as though the restart had worked.
    """
    override = os.environ.get("AUA_DAEMON_SOCKET")
    base = Path(os.path.expanduser(override or config.daemon.socket))
    bases = [base] if override else [base, Path(_short_socket_base(str(base)))]
    found: set[str] = set()
    for prefix in bases:
        with contextlib.suppress(OSError):
            for path in sorted(prefix.parent.glob(prefix.name + "*")):
                if path.name.endswith((".pid", ".restart-backoff")):
                    continue
                if path != prefix and not path.name.startswith(prefix.name + "."):
                    continue
                if _socket_process_alive(str(path)) or _socket_alive(str(path)):
                    found.add(str(path))
    return sorted(found)


def stop_all(config: Config) -> dict[str, Any]:
    """Stop every live daemon, whichever serial it was started for."""
    stopped = []
    for sock in live_sockets(config):
        result = stop(config, _socket_override=sock)
        stopped.append({"socket": sock, **{k: result[k] for k in ("status",) if k in result}})
    remaining = live_sockets(config)
    return {
        "ok": not remaining and all(row.get("status") == "stopped" for row in stopped),
        "stopped": stopped,
        "remaining": remaining,
    }


def stop(
    config: Config,
    *,
    serial: str | None = None,
    platform: str | None = None,
    _socket_override: str | None = None,
) -> dict[str, Any]:
    """Stop the daemon by signalling its process, so it runs cleanup on the way out.

    SIGTERM is caught by the daemon and trips its stop-event; the accept loop exits and
    ``serve``'s finally releases the device + on-device uiautomator2 server (freeing the
    UiAutomation slot for adb/Maestro). Falls back to unlinking the socket if no pidfile.
    """
    sock = _socket_override or (
        socket_path(config, serial, platform=platform)
        if serial
        else socket_path(config, platform=platform)
    )
    pid_file = sock + ".pid"
    if not (_socket_process_alive(sock) or _socket_alive(sock)):
        for path in (sock, pid_file):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
        # Naming the siblings matters more than the "not running" itself: a caller who just
        # stopped "the" daemon and sees success will send its next command straight into one
        # of these without knowing it exists.
        return {
            "running": False,
            "socket": sock,
            "status": "not_running",
            "others_still_running": live_sockets(config),
        }
    pid, _ = read_pidfile(pid_file)
    if pid is not None:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            return {
                "running": True,
                "socket": sock,
                "status": "permission_denied",
                "others_still_running": live_sockets(config),
            }
        except OSError:
            return {
                "running": True,
                "socket": sock,
                "status": "signal_failed",
                "others_still_running": live_sockets(config),
            }
        deadline = time.monotonic() + 5.0  # let it run engine.close() on the way out
        while time.monotonic() < deadline and _socket_process_alive(sock):
            time.sleep(0.1)
        if _socket_process_alive(sock):
            # SIGTERM asks the serialized accept loop to stop after its current Engine call.
            # Removing ownership evidence while that call is still active would let `start`
            # create a competing daemon against the same device.
            return {
                "running": True,
                "socket": sock,
                "status": "stopping_busy",
                "others_still_running": live_sockets(config),
            }
    for path in (sock, pid_file):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
    return {
        "running": _socket_alive(sock),
        "socket": sock,
        "status": "stopped",
        "others_still_running": live_sockets(config),
    }


def status(config: Config) -> dict[str, Any]:
    """This config's own socket, plus every other daemon socket currently answering.

    `socket_path` appends the serial only when one is known, and `_route` resolves the process
    lease *before* it chooses a socket, so a leased command talks to `daemon.sock.<serial>`
    while a status call that never resolved a serial asks about the bare `daemon.sock`.
    Answering about that one socket alone is how `daemon status` came to print
    ``running: false`` in the same session where the CLI was reading a live daemon's version
    off `daemon.sock.emulator-5560` and warning about the skew on every call — two readings of
    two different sockets, one of them presented as the verdict on "the" daemon.

    `running` stays scoped to this socket because `daemon start` uses it to decide whether the
    child it just spawned came up; a sibling's liveness must never stand in for that.
    """
    sock = socket_path(config)
    running = is_running(config)
    live = live_sockets(config)
    return {
        "running": running,
        "socket": sock,
        "others_running": [other for other in live if other != sock],
        "daemons": [describe_socket(path) for path in live],
    }


def serial_for_socket(sock: str) -> str | None:
    """Which device a socket path is for, or ``None`` for the serial-less default socket.

    Both naming schemes are live at once — `socket_path` appends the serial only when one is
    resolvable — so "the daemon" is not one thing and a caller cannot act without being told
    which is which.
    """
    name = Path(sock).name
    _, marker, tail = name.partition(".sock.")
    # socket_path sanitises unsupported serial characters to `_`; that transform is not
    # reversible. Never print a sanitized value as a real device selector.
    return (tail or None) if marker and "_" not in tail and not tail.startswith("@@") else None


def describe_socket(sock: str) -> dict[str, Any]:
    """A live daemon, named together with the command that would stop *it* specifically."""
    metadata = read_pidfile_metadata(sock + ".pid")
    platform = str(metadata.get("platform") or LEGACY_PLATFORM).strip().lower()
    serial = metadata.get("target_id") or serial_for_socket(sock)
    if serial:
        if platform == LEGACY_PLATFORM:
            stop_command = f"aua --serial {serial} daemon stop"
        else:
            import shlex

            stop_command = (
                f"aua --platform {shlex.quote(platform)} --serial "
                f"{shlex.quote(str(serial))} daemon stop"
            )
    elif "." in Path(sock).name:
        import shlex

        stop_command = f"AUA_DAEMON_SOCKET={shlex.quote(sock)} aua daemon stop"
    else:
        stop_command = "aua daemon stop"
    return {
        "platform": platform,
        "target_id": serial,
        "serial": serial,
        "socket": sock,
        "stop_command": stop_command,
    }


def policy_runtime_status(config: Config) -> dict[str, Any]:
    """Policy readiness plus compatibility of any already-running warm daemon.

    This is host-only: it inspects local files/dependency metadata and the Unix control socket;
    it never connects to an Android device or loads the optional model.
    """
    from .policy import policy_status

    result = policy_status(config)
    expected = policy_config_fingerprint(config)
    running = is_running(config)
    actual: str | None | bool = False
    if running:
        actual = running_policy_fingerprint(config)
    compatible = actual == expected if running and actual is not False else None
    result["daemon"] = {
        "running": running,
        "compatible": compatible,
        "policy_fingerprint": actual if isinstance(actual, str) else None,
        "expected_policy_fingerprint": expected,
        "reason": (
            "not running"
            if not running
            else (
                "policy configuration matches"
                if compatible
                else (
                    "policy fingerprint unavailable while daemon is busy"
                    if actual is False
                    else "restart required: daemon policy configuration differs"
                )
            )
        ),
    }
    return result


# --------------------------------------------------------------------------- __main__


if __name__ == "__main__":
    import argparse

    from .config import load_config

    parser = argparse.ArgumentParser(description="AuA daemon")
    parser.add_argument("--socket", required=True, help="unix socket path")
    parser.add_argument("--serial", default=None, help="device serial")
    parser.add_argument("--platform", default=LEGACY_PLATFORM, help="platform adapter name")
    parser.add_argument(
        "--platform-options-fd",
        type=int,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--observation-settings-fd", type=int, help=argparse.SUPPRESS)
    ns = parser.parse_args()

    # The parent redirects our stdout/stderr into daemon.log, but nothing ever configured a
    # level — so the lifecycle (startup, idle pause, idle shutdown) was invisible in the one
    # file you would go read to find out why a daemon is gone.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    overrides: dict[str, Any] = {
        "daemon": {"socket": ns.socket},
        "device": {"platform": ns.platform},
    }
    if ns.serial:
        overrides["device"]["serial"] = ns.serial
    cfg = load_config(cli_overrides=overrides)
    if ns.observation_settings_fd is not None:
        try:
            cfg = _with_observation_settings(cfg, ns.observation_settings_fd)
        except (UsageError, ValueError):
            parser.error("invalid daemon observation settings")
    if ns.platform_options_fd is not None:
        try:
            transported_options = _read_platform_options_fd(ns.platform_options_fd)
        except UsageError as exc:
            parser.error(str(exc))
        # ``load_config`` deep-merges mappings. Transport is a replacement boundary: keys from
        # an auto-discovered child config must not survive when the explicit parent config did
        # not select them.
        cfg.platforms[ns.platform.strip().lower()] = transported_options

    from .engine import Engine

    eng = Engine(cfg)
    _stop = threading.Event()
    # SIGTERM/SIGINT trip the accept loop's stop-event so serve()'s finally runs (which
    # closes the device + on-device uiautomator2 server — releasing the UiAutomation slot).
    signal.signal(signal.SIGTERM, lambda *_: _stop.set())
    signal.signal(signal.SIGINT, lambda *_: _stop.set())
    from . import companions

    discovery = companions.start_background()
    try:
        serve(eng, ns.socket, _stop_event=_stop)
    finally:
        discovery.set()
