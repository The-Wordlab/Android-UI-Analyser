"""Typer CLI — a thin adapter over :class:`~android_ui_analyser.engine.Engine` (PRD §5).

Every command builds a fresh :class:`Config` via :func:`load_config` (honouring the
global options stashed on the Typer context), constructs an :class:`Engine` (the device
connects lazily), invokes the matching engine method, and prints ``result.render(fmt)``
to **stdout**. Logs go to **stderr**; any :class:`AuaError` is emitted as a structured
object to stderr with the mapped exit code. No perception logic lives here.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shlex
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from copy import copy as shallow_copy
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, TypeVar

import click
import typer
from typer.core import TyperCommand, TyperGroup

from . import __version__
from .action_wait import adopted_action_fields, checking_dispatched_action
from .assertions import parse_selector_expression
from .cli_development_tools import register as _register_development_commands
from .cli_invocations import CommandAccounting
from .config import (
    Config,
    default_config_yaml,
    find_project_config,
    load_config,
    user_config_path,
)
from .engine import (
    Engine,
    _parse_await_terms,
    _parse_point,
)
from .errors import (
    AuaError,
    ConfigError,
    DaemonBusyError,
    DeviceError,
    DeviceLeasedError,
    ElementNotFoundError,
    ExitCode,
    ExpectationFailed,
    SelectorAmbiguousError,
    SelectorNotFoundError,
    StaleElementIdError,
    UsageError,
    emit_error,
)
from .identity import is_published_key
from .mcp_profiles import ToolProfile
from .memory import (
    DEFAULT_CONTEXT_ID,
    AppMap,
    AppMemoryStore,
    KnowledgeEvidence,
    context_view,
    find_result,
    render_map,
)
from .platforms.identity import LEGACY_PLATFORM
from .projection import Projection, render_action_tsv, trim_observation_payload
from .reconcile import ReconciliationStore, ResearchReport, audit_map, summarize_audit
from .schema import ActionResult, AnalyzeResult, OutputFormat, publish_ids
from .selectors import normalize_selector_prefix

logger = logging.getLogger("android_ui_analyser")

T = TypeVar("T")

# Sentinel produced by an optional-value flag (``--annotate``/``--emit-skill``) given bare.
ANNOTATE_DEFAULT = "\x00aua_annotate_default"
_OPTIONAL_VALUE_OPTS = {
    "--annotate",
    "--emit-skill",
    "--emit-codex-metadata",
    "--with-image",
}

_LOG_LEVELS = {
    "error": logging.ERROR,
    "warn": logging.WARNING,
    "warning": logging.WARNING,
    "info": logging.INFO,
    "debug": logging.DEBUG,
}


class JournalCommand(CommandAccounting, TyperCommand):
    """Account for plain CLI help and parsing without accessing a device."""


class JournalGroup(CommandAccounting, TyperGroup):
    """Account for nested CLI groups as part of their root invocation."""


class AnnotateCommand(JournalCommand):
    """A Typer command whose ``--annotate`` / ``--emit-skill`` option takes an *optional* value.

    Typer (0.26) drops Click's ``flag_value``, so a bare ``--annotate`` would error
    asking for a value. We rebuild the Click option's optional-value state after Typer
    constructs it: ``--annotate`` → :data:`ANNOTATE_DEFAULT`; ``--annotate PATH`` → PATH.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for param in self.params:
            if isinstance(param, click.Option) and _OPTIONAL_VALUE_OPTS.intersection(param.opts):
                param.is_flag = False
                param.flag_value = ANNOTATE_DEFAULT
                param._flag_needs_value = True
                param.nargs = 1


class AnalyzeCommand(AnnotateCommand):
    """An explicit action-and-read command whose post-action analysis cannot be disabled."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for param in self.params:
            if isinstance(param, click.Option) and param.name in {"observe", "no_observe"}:
                param.default = param.name == "observe"
                param.help = (
                    "This command always analyzes; --no-observe is rejected before the action. "
                    "Observation options do not disable capture or journal persistence."
                )

    def invoke(self, ctx: click.Context) -> Any:
        # Shared callbacks can default to action-only. Distinguish that inherited default
        # from a caller's explicit refusal, including environment/default-map overrides.
        for name, refused in (("observe", False), ("no_observe", True)):
            if (
                ctx.params.get(name) is refused
                and ctx.get_parameter_source(name) is not click.core.ParameterSource.DEFAULT
            ):
                raise click.UsageError(
                    "--no-observe contradicts this command's required analysis; "
                    "no action was performed. Remove --no-observe to proceed.",
                    ctx=ctx,
                )
        if "observe" in ctx.params:
            ctx.params["observe"] = True
        if "no_observe" in ctx.params:
            ctx.params["no_observe"] = False
        return super().invoke(ctx)


def _annotate_arg(value: str | None) -> bool | str | None:
    """Translate the raw ``--annotate`` value into the engine's ``annotate`` arg."""
    if value is None:
        return None
    if value == ANNOTATE_DEFAULT:
        return True
    return value


# --------------------------------------------------------------------------- context


@dataclass
class GlobalOpts:
    """Global options parsed by the root callback and stashed on ``ctx.obj``."""

    platform: str | None = None
    serial: str | None = None
    config: str | None = None
    format: str | None = None
    profile: str | None = None
    timeout: int | None = None
    log_level: str = "warn"
    no_cache: bool = False
    #: `--no-app-logs` / `--app-logs LEVELS`. Deliberately NOT named `--log-level*`: that flag
    #: already exists and controls AUA's own stderr verbosity, which is a different thing from
    #: which of the app's log priorities get folded into an observation.
    no_app_logs: bool = False
    app_log_levels: str | None = None
    with_image: bool = False
    observe_fields: str | None = None
    observe_meta: str | None = None
    until: str | None = None
    #: `--answers TASK_ID="value"` pairs, applied before the command runs.
    answers: tuple[str, ...] = ()
    #: `--phase-done PHASE_ID="evidence"` checkpoints, applied before the next command.
    phases_done: tuple[str, ...] = ()
    #: Machine-readable error code intentionally exercised by this one invocation.
    expect_error: str | None = None
    until_timeout: int = 30000
    until_poll: int = 500
    #: Which of the wait-tuning flags the caller actually typed. A bound default is
    #: indistinguishable from an explicit value, and the difference decides whether a timeout
    #: with no `--until` was a mistake or just the default riding along.
    explicit_wait_flags: frozenset[str] = frozenset()
    owner: str | None = None
    needs: str | None = None
    no_lease: bool = False
    _cfg: Config | None = field(default=None, repr=False)

    @property
    def chrome(self) -> bool:
        return (self.platform or "").strip().casefold() == "chrome"

    def cli_overrides(self) -> dict[str, Any]:
        """Translate the global flags into a config-override tree (None = unset)."""
        overrides: dict[str, Any] = {}
        device: dict[str, Any] = {}
        if self.chrome:
            from .platforms.playwright_extension import ATTACHED_TARGET_ID

            if self.serial is not None and self.serial != ATTACHED_TARGET_ID:
                raise UsageError("--platform chrome selects existing-chrome. Omit --serial.")
            device.update(platform="web", serial=ATTACHED_TARGET_ID)
            overrides["platforms"] = {"web": {"connection": ATTACHED_TARGET_ID}}
        elif self.platform is not None:
            device["platform"] = self.platform
        if self.serial is not None:
            device["serial"] = self.serial
        if device:
            overrides["device"] = device
        if self.format is not None or self.with_image:
            out: dict[str, Any] = {}
            if self.format is not None:
                out["format"] = self.format
            if self.with_image:
                out["with_image"] = True
            overrides["output"] = out
        if self.no_lease:
            overrides["lease"] = {"enabled": False}
        if self.log_level is not None:
            overrides["log_level"] = self.log_level
        if self.timeout is not None:
            overrides["timeouts"] = {"action_ms": self.timeout}
        if self.no_cache:
            overrides["cache"] = {"enabled": False}
        if self.no_app_logs or self.app_log_levels is not None:
            logs: dict[str, Any] = {}
            if self.no_app_logs:
                logs["enabled"] = False
            if self.app_log_levels is not None:
                logs["levels"] = self.app_log_levels
            overrides["logs"] = logs
        return overrides

    def load(self) -> Config:
        """Build (and memoise) the merged config for this invocation."""
        if self._cfg is None:
            self._cfg = load_config(
                explicit_path=self.config,
                profile=self.profile,
                cli_overrides=self.cli_overrides(),
            )
        return self._cfg

    def fmt(self) -> OutputFormat:
        return self.load().output.format

    def engine(self) -> Engine:
        eng = Engine(self.load())
        # Hand the lease context over before anything touches the device: the claim happens
        # on first access to `Engine.device`, and needs to know who is asking.
        eng._lease_owner = self.owner
        eng._lease_needs = _split_needs(self.needs)
        return eng


def _split_needs(raw: str | None) -> list[str]:
    """``"root, play"`` → ``["root", "play"]``. Empty when unset, so nothing gets probed."""
    if not raw:
        return []
    return [p.strip().lower() for p in str(raw).replace(" ", ",").split(",") if p.strip()]


def _opts(ctx: typer.Context) -> GlobalOpts:
    if not isinstance(ctx.obj, GlobalOpts):  # pragma: no cover - defensive
        ctx.obj = GlobalOpts()
    return ctx.obj


def _platform_capability(ctx: typer.Context, capability: str) -> Any:
    """Resolve one optional platform service without connecting to a target."""

    return _opts(ctx).engine().platform.capability(capability)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit(ExitCode.OK)


def _resolve_owner_context_without_device(engine: Engine) -> None:
    """Bind owner/session identity without claiming or connecting to a device."""
    from . import leases as _leases

    engine._lease_owner_resolved = _leases.resolve_owner(  # noqa: SLF001
        getattr(engine, "_lease_owner", None)
    )
    if engine.config.device.serial:
        engine._lease_serial = engine.config.device.serial  # noqa: SLF001


class RecommendedUsageError(UsageError):
    """A safe preflight refusal with one exact non-mutating recovery call."""

    def __init__(self, message: str, *, recommended_call: str, hint: str | None = None) -> None:
        super().__init__(message, hint=hint)
        self.recommended_call = recommended_call

    def to_dict(self) -> dict[str, object]:
        out = super().to_dict()
        error = out.get("error")
        if isinstance(error, dict):
            error["recommended_call"] = self.recommended_call
        return out


_JOURNAL_RESPONSE_CAP = 8_000


def redacted_argv(argv: list[str]) -> list[str]:
    """The shape of what the caller typed, with every value replaced.

    Raw argv cannot be journalled as-is: a parse failure can leave a secret sitting in an
    untyped positional. But recording nothing meant a reader could not see which command
    an agent had actually attempted — the name survived only inside the prose of an error
    message, so "what did it send?" was unanswerable from the journal.

    Kept: option NAMES, and the first bare token (the subcommand being attempted, which is
    what a reader needs and is never a secret). Replaced: every option value and every
    later positional.
    """
    raw = list(argv or [])
    out: list[str] = []
    seen_command = False
    expect_value = False
    for token in raw:
        if expect_value:
            out.append("<redacted>")
            expect_value = False
            continue
        if token.startswith("-"):
            name, sep, _value = token.partition("=")
            if sep:
                out.append(f"{name}=<redacted>")
            else:
                out.append(name)
                # A bare flag may or may not take a value; assume it might, so a secret
                # passed as `--token SECRET` never lands here verbatim.
                expect_value = not name.startswith("--no-")
            continue
        if not seen_command:
            out.append(token)  # the attempted command name — the whole point of this row
            seen_command = True
            continue
        out.append("<redacted>")
    return out


def _journal_cli_recovery(
    ctx: click.Context,
    *,
    event: str,
    ok: bool,
    error: AuaError | None = None,
    recommended_call: str | None = None,
    response_text: str | None = None,
    argv: list[str] | None = None,
) -> None:
    """Best-effort host-side journal row for help and pre-device CLI recovery.

    Records the shape of the request (see :func:`redacted_argv`) and the text actually
    handed back to the caller, so a human reading the dashboard can judge whether what the
    tool returned was any use. Without the response body these rows were unreadable: a help
    call showed as a content-free marker, which is indistinguishable from help returning
    nothing at all. This never resolves a lease or connects to Android.
    """
    with contextlib.suppress(Exception):
        from . import journal as journal_mod
        from . import leases
        from .cli_invocations import Invocation, _safe_argv, current, scrub_request_values

        invocation = current()
        privacy_context = invocation or Invocation(argv=list(argv or []), context=ctx)

        def safe_recovery(value: Any) -> Any:
            # Unknown syntax is untyped and can itself be a misplaced secret. Known
            # semantic preflights (e.g. an absence-only UI wait) retain their exact recovery
            # predicate, as normal AUA observations also retain UI labels.
            return (
                scrub_request_values(privacy_context, value)
                if error is not None and error.code == "unknown_command"
                else value
            )

        opts = ctx.obj if isinstance(ctx.obj, GlobalOpts) else None
        cfg = opts.load() if opts is not None else load_config()
        owner = leases.resolve_owner(opts.owner if opts is not None else None)
        command_path = str(getattr(ctx, "command_path", None) or "aua")
        error_value = safe_recovery(error.to_dict().get("error") if error is not None else None)
        result: dict[str, Any] = {
            "ok": ok,
            "action": "cli-recovery",
            "event": event,
        }
        exact_call = recommended_call or getattr(error, "recommended_call", None)
        if exact_call:
            result["recommended_call"] = safe_recovery(exact_call)
        if response_text:
            text = str(safe_recovery(response_text))
            result["response_text"] = text[:_JOURNAL_RESPONSE_CAP]
            result["response_lines"] = text.count("\n") + 1
            if len(text) > _JOURNAL_RESPONSE_CAP:
                result["response_truncated"] = True
        journal_mod.record(
            cache_dir=cfg.cache.dir,
            serial=(opts.serial if opts is not None else None) or cfg.device.serial,
            platform=cfg.device.platform,
            source="cli",
            cmd=f"cli_{event}",
            args={"command": command_path, "argv": _safe_argv(privacy_context)},
            ok=ok,
            result=result,
            error=error_value if isinstance(error_value, dict) else None,
            extra={
                "invocation_id": (invocation.invocation_id if invocation else uuid.uuid4().hex),
                "cli_event": event,
            },
            owner=owner,
        )


# --------------------------------------------------------------------------- error wrap


def _run(ctx: typer.Context, fn: Callable[[Engine, OutputFormat], T]) -> T:
    """Execute ``fn`` with a built engine+format, mapping AuaError → structured exit.

    Unknown exceptions become a generic structured error on stderr with exit 1.
    """
    opts = _opts(ctx)
    observation_view: Projection | None = None
    try:
        global _INVOCATION_ID, _CLI_OUTPUT_FORMAT, _CLI_OBSERVE_FIELDS_SPEC
        from .cli_invocations import current

        invocation = current()
        _INVOCATION_ID = invocation.invocation_id if invocation else uuid.uuid4().hex
        _CLI_JOURNAL_CONTEXTS.clear()
        cfg_fmt = opts.fmt()
        _CLI_OUTPUT_FORMAT = cfg_fmt
        # A global --until is logically part of the action, so validate it before constructing
        # the engine or applying any side effect.  Previously the parser lived only inside
        # `await_predicate`, which runs after the tap/input: a typo could therefore mutate the
        # device and then fail as a usage error.  A usage error must mean zero device actions.
        if opts.until is not None:
            standalone_until = getattr(ctx.command, "name", None) == "wait-and-analyze"
            try:
                terms = _parse_await_terms(opts.until, require_positive=False)
            except UsageError as parse_error:
                _journal_cli_recovery(
                    ctx,
                    event="usage_error",
                    ok=False,
                    error=parse_error,
                )
                raise
            if not standalone_until and not any(not term.negated for term in terms):
                recommended_call = f"aua await-and-analyze {shlex.quote(opts.until)} --observe"
                error = RecommendedUsageError(
                    "an action-bound --until needs positive arrival evidence",
                    hint=(
                        "Use the exact standalone recovery call below for an absence-only "
                        "check, or add a positive text:/rid:/desc: term to the action. The "
                        "standalone call answers `await_outcome: absence-satisfied`, not "
                        "`satisfied` — it proves what you left is gone, never what arrived, so "
                        "read its `observation` to find a positive term for next time."
                    ),
                    recommended_call=recommended_call,
                )
                _journal_cli_recovery(
                    ctx,
                    event="usage_error",
                    ok=False,
                    error=error,
                    recommended_call=recommended_call,
                )
                raise error
        engine = opts.engine()
        if opts.app_log_levels is not None:
            # Typed on this invocation, so it beats a stored per-app preference for that one
            # field. Without this, `--app-logs DIWEF` silently did nothing on any app that had a
            # remembered level set — the one app you were most likely to be debugging.
            engine._session_log_fields.add("levels")
        # The far end of the gap this turn measures: the stamp aua wrote when it last returned.
        # Here rather than in the engine's own entry points because a *caller* turn is a process
        # the agent invoked — a daemon round trip is aua's own transport and counting it would
        # halve every gap measured.
        engine.open_caller_turn()
        global _OBSERVATION_VIEW, _UNTIL, _ENGINE, _ANNOTATION_WARNINGS
        global _EMITTED_FINGERPRINT
        _EMITTED_FINGERPRINT = None
        global _EXPECTED_ERROR_CODE
        spec = opts.observe_fields
        if spec is None:
            spec = getattr(engine.config.output, "observation_fields", None)
        _CLI_OBSERVE_FIELDS_SPEC = spec
        meta_spec = opts.observe_meta
        if meta_spec is None:
            meta_spec = getattr(engine.config.output, "observation_meta", None)
        observation_view = Projection.for_observation(spec, meta=meta_spec, fmt=cfg_fmt)
        _OBSERVATION_VIEW = observation_view
        _ENGINE = engine
        _EXPECTED_ERROR_CODE = opts.expect_error
        _ANNOTATION_WARNINGS = []
        if not opts.until:
            # `--until-timeout` only bounds a `--until`, so on its own it does nothing at all.
            # A fresh agent passed `--until-timeout 3000` believing it had a "safety bound",
            # got no wait and no `await_outcome`, and then spent four extra commands proving
            # by hand what a predicate would have asserted for it.
            dangling = sorted(opts.explicit_wait_flags)
            if dangling:
                raise UsageError(
                    f"{' and '.join(dangling)} only bounds `--until`, and no --until was given",
                    hint="Name what you are waiting for — `--until 'rid:<target>'` or "
                    "`--until 'text:<label>'` — and the timeout applies to it. Without a "
                    "predicate nothing is waited for and `await_outcome` is not reported.",
                )
        _UNTIL = (opts.until, opts.until_timeout, opts.until_poll) if opts.until else None
        # Inline map/session annotations are opportunistic bookkeeping. A stale task id or
        # mistyped checkpoint must never suppress the UI action the caller actually requested.
        # They run before routing, so bind the same owner/explicit-serial context that routing
        # will use without claiming or connecting to a device. Otherwise a fresh CLI Engine
        # looks for an anonymous active session and rejects a valid --phase-done checkpoint.
        if opts.answers or opts.phases_done:
            _resolve_owner_context_without_device(engine)
        for kind, apply, values in (
            ("answer", _apply_answers, opts.answers),
            ("phase_done", _apply_phases_done, opts.phases_done),
        ):
            try:
                apply(engine, values)
            except AuaError as err:
                annotation_error = err.to_dict().get("error")
                warning = (
                    dict(annotation_error)
                    if isinstance(annotation_error, dict)
                    else {"message": str(err)}
                )
                warning["annotation"] = kind
                _ANNOTATION_WARNINGS.append(warning)
            except (OSError, ValueError) as err:
                _ANNOTATION_WARNINGS.append(
                    {"annotation": kind, "code": "annotation_failed", "message": str(err)}
                )
        # An inline annotation can read the local Device before the real command routes to a
        # warm daemon. Its read is finished now; keeping that process's device fence while
        # waiting on the daemon would deadlock the daemon on the same physical target.
        engine.release_device_use()
        try:
            return fn(engine, cfg_fmt)
        finally:
            # Stamped even on failure: a caller thinks about an error for just as long as it
            # thinks about a screen, and skipping the stamp would make the *next* gap measure
            # two turns instead of one. The fingerprint comes from the payload this process
            # emitted, because under the warm daemon the engine that observed is elsewhere.
            try:
                engine.close_caller_turn(_EMITTED_FINGERPRINT)
            finally:
                engine.release_device_use()
    except AuaError as err:
        from .cli_invocations import current

        if isinstance(err, SelectorNotFoundError):
            _project_error_observation(err, observation_view)
        invocation = current()
        if invocation is not None:
            error_payload = err.to_dict().get("error")
            if isinstance(error_payload, dict):
                invocation.error = error_payload
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err
    except typer.Exit:
        raise
    except Exception as exc:  # pragma: no cover - defensive generic path
        generic = AuaError(str(exc), code="internal_error")
        generic.exit_code = ExitCode.INTERNAL
        emit_error(generic)
        raise typer.Exit(int(ExitCode.INTERNAL)) from exc


def _project_error_observation(error: AuaError, view: Projection | None) -> None:
    """Honor this call's width settings using only the error's existing recovery screen."""
    if not hasattr(error, "observation"):
        return
    observation = getattr(error, "observation", None)
    if view is None or observation is None:
        return
    # Projection is optional presentation work; failure must retain the typed action error.
    with contextlib.suppress(Exception):
        payload = (
            observation.as_dict(OutputFormat.json)
            if hasattr(observation, "as_dict")
            else observation
        )
        if not isinstance(payload, dict):
            return
        projected = view.apply(payload)
        meta = payload.get("meta")
        projected_meta = projected.get("meta")
        if isinstance(meta, dict) and meta.get("capture_hint") and isinstance(projected_meta, dict):
            projected_meta["capture_hint"] = meta["capture_hint"]
        error.observation = projected


def _apply_answers(engine: Engine, answers: tuple[str, ...]) -> None:
    """Commit `--answers TASK_ID="value"` before the command the caller actually came to run.

    The map improves as a side effect of using it: whoever navigated to a screen is the only
    one who knows what it is, and they are already issuing another command. A bad answer is a
    loud failure, never a silent one — an unknown or ambiguous task id stops the command rather
    than quietly renaming the wrong screen.
    """
    if not answers:
        return
    from .memory import AppMemoryStore
    from .reconcile import ReconciliationStore

    package = engine.current_package()
    if not package:
        raise UsageError(
            "--answers needs to know which app it is about, and no package is in the foreground",
            hint="Run it alongside a command that touches the app, e.g. `aua analyze --answers …`.",
        )
    store = ReconciliationStore(AppMemoryStore.from_config(engine.config))
    pairs: list[tuple[str, str]] = []
    for pair in answers:
        task_id, sep, value = pair.partition("=")
        if not sep or not value.strip():
            raise UsageError(
                f"--answers wants TASK_ID=value, got {pair!r}",
                hint='e.g. --answers research_23cf9="Dev Tools" — the id comes from `meta.ask.id`.',
            )
        pairs.append((task_id.strip(), value.strip().strip("\"'")))
    if len(pairs) > 1:
        # Several answers on one command are one correction, not several: each transaction
        # snapshots the whole map, so N answers used to cost N copies of it. Still loud — any
        # row the batch could not use stops the command exactly as a single bad answer does.
        try:
            # Preview first: this path promises that a bad answer stops the command, so it must
            # not half-apply a batch and then complain.
            result = store.answer_many(package, pairs, agent="inline", dry_run=True)
        except ValueError as exc:
            raise UsageError(str(exc)) from exc
        refused_raw = result.get("skipped_answers")
        refused = refused_raw if isinstance(refused_raw, list) else []
        if refused:
            detail = "; ".join(
                f"{row.get('task_id')}: {row.get('reason')}"
                for row in refused
                if isinstance(row, dict)
            )
            raise UsageError(
                f"--answers could not use {len(refused)} of {len(pairs)} answers",
                hint=detail,
            )
        try:
            store.answer_many(package, pairs, agent="inline")
        except ValueError as exc:
            raise UsageError(str(exc)) from exc
        return
    for task_id, value in pairs:
        try:
            store.answer(package, task_id, value, agent="inline")
        except ValueError as exc:
            raise UsageError(str(exc), hint="`meta.ask.id` on the response that asked.") from exc


def _apply_phases_done(engine: Engine, phases_done: tuple[str, ...]) -> None:
    """Checkpoint proven phase evidence on the caller's next real AuA command."""
    for pair in phases_done:
        phase_id, sep, evidence = pair.partition("=")
        if not sep or not phase_id.strip() or not evidence.strip():
            raise UsageError(
                f"--phase-done wants PHASE_ID=evidence, got {pair!r}",
                hint=(
                    "Use the current goal_progress.checkpoint, for example "
                    '--phase-done phase_2="cached thread visible and Loading absent".'
                ),
            )
        engine.session_mark_phase(
            phase_id.strip(),
            evidence.strip().strip("\"'"),
        )


# --------------------------------------------------------------------------- selectors

# `rid` is accepted alongside `id`: it is how the resource-id is spelled by the `--rid`
# flag and the selector dict, so a runner reaches for `--by rid` and must not be refused
# on one surface while `wait --by rid` quietly text-searched on another.
_BY_KINDS = {"id": "rid", "rid": "rid", "text": "text", "desc": "desc"}

# Shared selector options — the same six flags on every action, so `--rid` means one thing
# everywhere. Typer copies an OptionInfo per command, so one instance is safe to reuse.
_SEL_BY = typer.Option(
    None, "--by", help="Read the positional as: id/rid (resource-id) | text | desc."
)
_SEL_RID = typer.Option(None, "--rid", help="Target this resource-id (bare tail accepted).")
_SEL_TEXT = typer.Option(None, "--text", help="Target this label (exact first, then substring).")
_SEL_DESC = typer.Option(None, "--desc", help="Target this content-desc.")
_SEL_KEY = typer.Option(
    None,
    "--key",
    metavar="STABLE_KEY",
    help="Target this stable_key (e.g. rid:continueBtn) - the one element name "
    "that survives the frame it was observed in.",
)
_SEL_INDEX = typer.Option(None, "--index", help="Take the nth (0-based) of several matches.")
_SEL_FIRST = typer.Option(
    False, "--first", help="Take the first of several matches instead of erroring."
)


def _has_target(
    positional: str | None,
    *,
    by: str,
    rid: str | None,
    text_sel: str | None,
    desc: str | None,
) -> tuple[str, str]:
    """Resolve a ``has`` target from either spelling, as ``(value, by)``.

    ``has`` predates the one-shot selectors and took only a positional, so
    ``has --rid foo`` was a usage error while ``tap --rid foo`` worked. A guard loop written
    the obvious way (`has --rid X` before `tap --rid X`) then failed on *every* iteration
    with an empty stdout, which reads as "not on screen" rather than "you held it wrong".
    """
    chosen = [
        (value, kind, flag)
        for value, kind, flag in (
            (rid, "id", "--rid"),
            (text_sel, "text", "--text"),
            (desc, "desc", "--desc"),
        )
        if value
    ]
    if len(chosen) > 1:
        raise UsageError(
            "pass only one of --rid/--text/--desc",
            hint="They are alternative ways to name the same target.",
        )
    if chosen:
        value, kind, flag = chosen[0]
        if positional is not None:
            raise UsageError(
                "pass either a positional or one of --rid/--text/--desc, not both",
                hint=f"Drop the positional: `aua has {flag} {value}`.",
            )
        return normalize_selector_prefix(kind, value) or value, kind
    if positional is None:
        raise UsageError(
            "has needs something to look for",
            hint="`aua has 'Some label'` or `aua has --rid someId`.",
        )
    return normalize_selector_prefix(by, positional) or positional, by


def _selector(
    *,
    ident: str | None = None,
    by: str | None = None,
    rid: str | None = None,
    text: str | None = None,
    desc: str | None = None,
    key: str | None = None,
    index: int | None = None,
    first: bool = False,
) -> dict[str, Any] | None:
    """Build the engine selector, or ``None`` when the caller passed a plain frame ordinal.

    Two spellings resolve to the same thing: ``--by id <positional>`` (reads like the
    existing ``has``/``wait`` flag) and the one-shot ``--rid/--text/--desc <value>``.

    A bare positional that is not an integer is a **published stable id** and becomes a key
    selector: that is what the payload hands the caller, so pasting it back must just work
    rather than being reported as a malformed number.
    """
    bare = by is None and key is None and rid is None and text is None and desc is None
    if bare and _is_stable_id(ident):
        return {"key": ident}
    if by is not None:
        kind = _BY_KINDS.get(by.lower())
        if kind is None:
            raise UsageError(f"unknown --by '{by}'", hint="Choose one of: id (or rid), text, desc.")
        if not ident:
            raise UsageError(
                f"--by {by} needs the value as the positional argument",
                hint="e.g. `aua tap-and-analyze --by id homeTabBROWSE`",
            )
        # `--by id px:EditText:0005…` used to become a lookup for a *resource-id* named
        # `px:EditText:0005…`, which cannot exist — while the same string as a bare positional
        # resolved fine. One spelling working and the other refusing is a trap, not a limit:
        # a Compose/Flutter input with no resource-id has no other handle, and `id` is exactly
        # what the payload calls the thing being pasted back.
        if kind == "rid" and is_published_key(ident):
            return {"key": ident}
        return {
            kind: normalize_selector_prefix(kind, ident),
            "index": index,
            "first": first,
        }
    if key:
        # A stable_key names one element across frames, so it needs neither the id cache nor
        # index/first to be meaningful; ambiguity is answered with the candidates instead.
        if rid or text or desc:
            raise UsageError(
                "--key already names the element, so it cannot be combined with a selector",
                hint="Use --key on its own, or drop it and use --rid/--text/--desc.",
            )
        return {"key": key}
    if rid or text or desc:
        return {
            "rid": normalize_selector_prefix("rid", rid),
            "text": normalize_selector_prefix("text", text),
            "desc": normalize_selector_prefix("desc", desc),
            "index": index,
            "first": first,
        }
    return None


def _exit_unless_ok(
    result: Any, exit_code: ExitCode, *, code: str, hint: str | None = None
) -> None:
    """Turn ``ok: false`` into a non-zero exit, echoing why on stderr.

    An agent branches on the exit status, so an action that did not achieve its goal must
    never exit 0 — the JSON stays on stdout either way.
    """
    ok = result.get("ok") if isinstance(result, dict) else getattr(result, "ok", True)
    if ok:
        return
    detail = result.get("detail") if isinstance(result, dict) else getattr(result, "detail", None)
    err = AuaError(str(detail or "the action did not achieve its goal"), hint=hint, code=code)
    err.exit_code = exit_code
    emit_error(err)
    raise typer.Exit(int(exit_code))


def _element_id(ident: str | None, selector: dict[str, Any] | None) -> int | None:
    """The positional as a frame-local ordinal, or ``None`` when it is a stable id.

    Ids published in a payload are stable keys (`rid:continue_btn`, `tx:9f0c1a2b3c#2`), and a
    caller must be able to paste one straight back in. Those are not ordinals, so they become a
    key selector instead and resolve by identity — see `Engine._resolve_action_key`. An integer
    is still accepted: it is what older scripts hold, and the ordinal path still validates it
    against the frame it came from.
    """
    if selector is not None or ident is None:
        return None
    try:
        return int(ident)
    except ValueError:
        return None


def _is_stable_id(ident: str | None) -> bool:
    """Whether the positional is a published stable id rather than a frame ordinal."""
    if not ident:
        return False
    try:
        int(ident)
    except ValueError:
        return True
    return False


def _require_target(verb: str, ident: str | None, selector: dict[str, Any] | None) -> int | None:
    """Element id or selector — raise usage (exit 2) before any device connect."""
    element_id = _element_id(ident, selector)
    if element_id is None and selector is None:
        raise UsageError(
            f"{verb} needs an element id or a selector",
            hint=f"e.g. `aua {verb} rid:continue_btn` (a published id) or "
            f"`aua {verb} --rid continue_btn` or `aua {verb} --text Continue`.",
        )
    return element_id


def _input_text_argument(
    first_arg: str | None,
    second_arg: str | None,
    *,
    selector: dict[str, Any] | None,
    from_flag: bool,
) -> str | None:
    """Which positional `input-and-analyze` should type.

    `input` is the only action with two positionals — the field and the text — and it used to
    decide by asking "was a selector built?". That was equivalent to "was a `--rid`/`--desc`
    flag passed", because a bare positional could only be an integer id.

    Publishing stable ids broke the equivalence: a bare non-numeric positional now builds a key
    selector, so `input-and-analyze rid:searchField "Brazil"` took the *id* as the text and then
    refused `"Brazil"` as an unexpected extra argument. The command's own docstring promises the
    opposite, and the failing shape is the one every payload now hands the caller.

    So the question is not whether a selector exists but **where it came from**: a flag leaves
    one positional, which is the text; a bare positional consumes the first, so the text is the
    second.
    """
    if selector is None or not from_flag:
        # No selector, or one built from the bare positional: the first argument addressed the
        # field, so the text is the second. `_is_stable_id(first_arg)` cannot stand in for this
        # — with `--rid` the first positional is the text, and text is non-numeric too.
        return second_arg
    return first_arg


def _rehydrate(data: dict[str, Any]) -> Any:
    """Restore the result model behind a daemon response, keyed on the payload's shape.

    The daemon answers with a plain dict, which used to fall straight through to a raw dump —
    so the model's ``render`` never ran and ``--format`` was silently ignored whenever a
    daemon happened to be serving. ``--format compact`` returned the full verbose payload
    (~2x the bytes) on exactly the calls an agent makes most.

    Shape, not a method→model registry: a registry is one more place to forget when adding a
    command, and forgetting it reintroduces the same silent divergence.
    """
    if isinstance(data.get("elements"), list) and "screen" in data:
        model: Any = AnalyzeResult
    elif "action" in data and "ok" in data:
        model = ActionResult
    else:
        return data
    try:
        return model.model_validate(data)
    except Exception:  # pragma: no cover - an unparseable payload still has to reach stdout
        return data


# Session view for a folded post-action ``observation``, resolved once per invocation by
# ``_run`` from --observe-fields / config.output.observation_fields. Module-level because
# ``_emit`` has 80-odd call sites: threading a parameter through all of them to carry a
# session-wide default would be churn, not clarity.
_OBSERVATION_VIEW: Projection | None = None
# Global --until, and the engine to run it on. Same reasoning as _OBSERVATION_VIEW: these are
# session-wide and every action command would otherwise need four more parameters.
_UNTIL: tuple[str, int, int] | None = None
_ENGINE: Any = None
_INVOCATION_ID: str | None = None
_ANNOTATION_WARNINGS: list[dict[str, Any]] = []
_EXPECTED_ERROR_CODE: str | None = None
_CLI_OUTPUT_FORMAT: OutputFormat | None = None
_CLI_OBSERVE_FIELDS_SPEC: str | None = None
# Fingerprint of the screen this process actually handed back, captured on the way out and
# stamped when the turn closes. The next call compares against it to answer "is the screen you
# have been thinking about still up" without a second device read.
_EMITTED_FINGERPRINT: str | None = None


@dataclass(frozen=True)
class _CliJournalContext:
    cache_dir: str | Path
    serial: str | None
    platform: str
    invocation_id: str
    detail_id: str | None
    cmd: str
    args: dict[str, Any]
    client: dict[str, Any]


_CLI_JOURNAL_CONTEXTS: dict[int, _CliJournalContext] = {}


def _projection_request(view: Projection | None) -> dict[str, Any] | None:
    if view is None:
        return None
    values: dict[str, Any] = {
        "fields": list(view.fields),
        "nonempty": view.nonempty,
        "keep_actionable": view.keep_actionable,
        "no_system": view.no_system,
        "no_ime": view.no_ime,
        "no_wrappers": view.no_wrappers,
        "where_text": list(view.where_text),
        "where_rid": list(view.where_rid),
        "clickable": view.clickable_only,
        "regions": [list(region) for region in view.regions],
        "limit": view.limit,
        "meta": list(view.meta_keys) if view.meta_keys is not None else None,
        "no_meta": view.no_meta,
        "tsv": view.tsv,
    }
    return {
        key: value
        for key, value in values.items()
        if value is not None and value is not False and value != [] and value != ()
    }


def _cli_request_context() -> dict[str, Any]:
    context: dict[str, Any] = {}
    if _CLI_OUTPUT_FORMAT is not None:
        context["format"] = _CLI_OUTPUT_FORMAT.value
    if _UNTIL is not None:
        predicate, timeout_ms, poll_ms = _UNTIL
        context.update(
            {
                "until": predicate,
                "until_timeout_ms": timeout_ms,
                "until_poll_ms": poll_ms,
            }
        )
    if _CLI_OBSERVE_FIELDS_SPEC is not None:
        context["observe_fields"] = _CLI_OBSERVE_FIELDS_SPEC
    observation_projection = _projection_request(_OBSERVATION_VIEW)
    if observation_projection is not None:
        context["observation_projection"] = observation_projection
    if _EXPECTED_ERROR_CODE:
        context["expect_error"] = _EXPECTED_ERROR_CODE
    return context


def _selected_platform_name(engine: Engine) -> str:
    """Return the selected strategy name without forcing any target connection.

    A real ``Engine`` always owns a resolved adapter.  Keeping the configured-name fallback makes
    the CLI's journal boundary usable with lightweight transport fakes and older embedders that
    provide the documented config surface but not the newly exposed adapter attribute.
    """

    # Soft lints call this before/after daemon routing and must remain host-only. Inspect the
    # already-injected strategy rather than touching ``engine.platform``, whose lazy property
    # constructs and validates a plugin adapter.
    name = getattr(getattr(engine, "_platform", None), "name", None)
    if isinstance(name, str) and name:
        return name.strip().lower()
    configured = getattr(getattr(engine.config, "device", None), "platform", None)
    return str(configured).strip().lower() if configured else LEGACY_PLATFORM


def _remember_cli_journal(
    result: Any,
    *,
    engine: Engine,
    cmd: str,
    args: dict[str, Any],
    serial: str | None,
    detail_id: str | None = None,
) -> Any:
    """Associate a routed result with the journal row that produced it."""

    if _INVOCATION_ID:
        _CLI_JOURNAL_CONTEXTS[id(result)] = _CliJournalContext(
            cache_dir=engine.config.cache.dir,
            serial=serial,
            platform=_selected_platform_name(engine),
            invocation_id=_INVOCATION_ID,
            detail_id=detail_id,
            cmd=cmd,
            args=dict(args),
            client=_cli_request_context(),
        )
    return result


def _take_cli_journal(result: Any) -> _CliJournalContext | None:
    return _CLI_JOURNAL_CONTEXTS.pop(id(result), None)


def _record_cli_emitted(
    context: _CliJournalContext | None,
    result: Any,
    *,
    client: dict[str, Any] | None = None,
    artifact_result: Any = None,
) -> None:
    from .cli_invocations import emitted

    emitted(result)
    if context is None:
        return
    if _ENGINE is not None and (context.client.get("until") or _UNTIL is not None):
        with contextlib.suppress(Exception):
            from .coaching import finalize_session_artifact

            finalize_session_artifact(
                _ENGINE,
                result,
                invocation_id=context.invocation_id,
                evidence_result=artifact_result,
            )
    with contextlib.suppress(Exception):
        from . import journal as journal_mod

        journal_mod.record_emitted_response(
            cache_dir=context.cache_dir,
            serial=context.serial,
            platform=context.platform,
            invocation_id=context.invocation_id,
            detail_id=context.detail_id,
            cmd=context.cmd,
            args=context.args,
            result=result,
            request_context=client if client is not None else context.client,
        )


def _set_no_meta_observation_view(fmt: OutputFormat, enabled: bool) -> None:
    """Apply the familiar analyze ``--no-meta`` flag to a folded observation."""
    if not enabled:
        return
    global _OBSERVATION_VIEW
    if _OBSERVATION_VIEW is None:
        _OBSERVATION_VIEW = Projection.parse(fmt=fmt, no_meta=True)
    else:
        _OBSERVATION_VIEW = replace(_OBSERVATION_VIEW, no_meta=True, _explicit=True)


def _project_observation(result: Any, fmt: OutputFormat) -> dict[str, Any] | None:
    """The result as a dict with its ``observation`` trimmed, or None to render normally.

    Round-trips the model's own ``render`` so the envelope stays byte-identical to the
    unprojected path — only the nested observation is rewritten.
    """
    import json

    view = _OBSERVATION_VIEW
    if view is None or not hasattr(result, "render"):
        return None
    if getattr(result, "observation", None) is None:
        return None
    try:
        data = json.loads(result.render(fmt))
    except Exception:  # pragma: no cover - defensive; fall back to the plain render
        return None
    payload = data.get("observation") if isinstance(data, dict) else None
    if not isinstance(payload, dict) or not isinstance(payload.get("elements"), list):
        return None
    data = trim_observation_payload(data, view, fmt=fmt)
    return data


def _action_dict(result: Any) -> dict[str, Any] | None:
    """An action envelope as a plain dict when it carries an observation with elements."""
    import json

    if not hasattr(result, "render") or getattr(result, "observation", None) is None:
        return None
    try:
        data = json.loads(result.render(OutputFormat.json))
    except Exception:  # pragma: no cover - defensive; fall back to the plain render
        return None
    if not isinstance(data, dict):
        return None
    payload = data.get("observation")
    if not isinstance(payload, dict) or not isinstance(payload.get("elements"), list):
        return None
    return data


def _await_until(
    result: Any,
    *,
    journal_privacy_cmd: str | None = None,
    with_image: bool | str | None = None,
) -> Any:
    """Honour a global ``--until``: wait for the predicate, then adopt *that* screen.

    The post-action settle can only ever wait ~1.1s (``_await_post_action_ready``), stretched
    to at most 1.6s by ``SettleProfiles``. A slower destination can therefore make the folded
    observation report "nothing changed" on a tap that has in fact landed. An agent cannot tell
    "no effect" from "not yet" from that, so it
    stopped trusting the observation and hand-rolled ``wait`` + ``analyze`` after every tap.

    A caller-supplied predicate is what resolves the ambiguity, so the budget comes from the
    predicate rather than the settle default. ``await_outcome`` says whether it was satisfied,
    the activity changed, the budget timed out, or an action reached a stable non-loading screen
    that does not contain the requested positive term (``settled-unmet``).
    """
    if _UNTIL is None or _ENGINE is None:
        return result
    # `observation_present` is the action contract's marker — set on both `_observe` branches
    # and absent everywhere else, so it distinguishes an action response from `devices`/`doctor`.
    if getattr(result, "observation_present", None) is None:
        return result
    if not getattr(result, "ok", False):
        return result  # a failed action produced no transition worth waiting on
    predicate, timeout_ms, poll_ms = _UNTIL
    with checking_dispatched_action(predicate):
        awaited = _route(
            _ENGINE,
            "await_predicate",
            predicate=predicate,
            timeout_ms=timeout_ms,
            poll_ms=poll_ms,
            observe=True,
            adopt_action=True,
            **({"with_image": with_image} if with_image is not None else {}),
            _journal_privacy_cmd=journal_privacy_cmd,
        )
        # This wait is folded into the action response below; it is journaled as its own
        # internal row but is not itself emitted by the CLI.
        _take_cli_journal(awaited)
        if isinstance(awaited, dict):
            awaited = _rehydrate(awaited)
        if not isinstance(awaited, ActionResult):
            raise ValueError("the wait returned an invalid response")
    previous_contract = getattr(result, "observation_contract", None)
    for key, value in adopted_action_fields(
        awaited, predicate=predicate, requested_ms=timeout_ms, previous_change=result.change,
    ).items():
        setattr(result, key, value)
    # All frame caveats now come from the wait. A satisfied predicate must not erase a stale
    # provenance caveat on that final read, or retain a transition verdict from the early one.
    if not getattr(result, "stale_risk", None):
        detail = getattr(result, "detail", None)
        if isinstance(detail, str) and "stale_risk" in detail:
            cleaned = detail.replace("stale_risk", "").strip()
            with contextlib.suppress(Exception):
                result.detail = cleaned or None
    from .coaching import _attach_observation_contract
    from .observation_contract import build_observation_contract

    data = _action_dict(result)
    if data is None and result.observation is None:
        # A budget-exhausted readback has no frame. Discard the early frame's permission
        # to reuse selectors and its evidence identity along with that frame.
        data = {"action": result.action, "ok": result.ok, "await_outcome": result.await_outcome}
    if data is not None:
        awaited_contract = getattr(awaited, "observation_contract", None)
        _attach_observation_contract(
            result,
            build_observation_contract(
                data,
                command=str(
                    getattr(previous_contract, "produced_by", None)
                    or getattr(result, "action", "await_predicate")
                ),
                evidence_id=getattr(awaited_contract, "evidence_id", None),
            ),
        )
    return result


def _emit(
    result: Any,
    fmt: OutputFormat,
    *,
    _journal_context: _CliJournalContext | None = None,
) -> None:
    """Render a pydantic result (``.render``) or a plain dict (daemon path) to stdout."""
    from .cli_invocations import emitted as note_emitted

    note_emitted(result)
    journal_context = _journal_context or _take_cli_journal(result)
    if isinstance(result, dict):
        result = _rehydrate(result)
    result = _await_until(
        result,
        journal_privacy_cmd=journal_context.cmd if journal_context is not None else None,
        with_image=(
            journal_context.args.get("with_image")
            if journal_context is not None
            and isinstance(journal_context.args.get("with_image"), (bool, str))
            else None
        ),
    )
    from .observation_contract import refresh_observation_contract

    payload = _action_dict(result)
    if payload is not None:
        refresh_observation_contract(payload)
        result = _rehydrate(payload)
    result = _caller_turn(result)
    projected = _project_observation(result, fmt)
    if _ANNOTATION_WARNINGS:
        if projected is None:
            import json

            if isinstance(result, dict):
                projected = dict(result)
            elif hasattr(result, "render"):
                with contextlib.suppress(Exception):
                    rendered = json.loads(result.render(OutputFormat.json))
                    if isinstance(rendered, dict):
                        projected = rendered
        if projected is not None:
            projected["annotation_warnings"] = list(_ANNOTATION_WARNINGS)
    if fmt is OutputFormat.text:
        from .screen_text import render_text

        whole = result if isinstance(result, dict) else _whole(result)
        if whole is not None and (words := render_text(whole)) is not None:
            if _ANNOTATION_WARNINGS:
                words = "\n".join(
                    [*(f"warning: {w.get('message')}" for w in _ANNOTATION_WARNINGS), words]
                )
            asked = journal_context.args.get("with_image") if journal_context is not None else None
            meta = (whole.get("observation") or whole).get("meta") or {}
            if asked and meta.get("raw_image"):
                words += f"\nimage: {meta['raw_image']}"
            _record_cli_emitted(journal_context, whole, artifact_result=result)
            typer.echo(words)
            return
    if fmt is OutputFormat.tsv:
        payload = projected if projected is not None else _action_dict(result)
        if payload is not None:
            journal_payload = dict(payload)
            if projected is None:
                journal_payload = trim_observation_payload(
                    journal_payload,
                    _OBSERVATION_VIEW,
                    fmt=OutputFormat.json,
                )
            _record_cli_emitted(journal_context, journal_payload, artifact_result=result)
            typer.echo(render_action_tsv(payload, _OBSERVATION_VIEW))
            return
    if projected is not None:
        _record_cli_emitted(journal_context, projected, artifact_result=result)
        _echo_json(projected, fmt)
        return
    if hasattr(result, "render"):
        rendered = result.render(fmt)
        emitted: Any = result
        with contextlib.suppress(Exception):
            import json

            emitted = json.loads(rendered)
        _record_cli_emitted(journal_context, emitted, artifact_result=result)
        typer.echo(rendered)
        return
    _record_cli_emitted(journal_context, result, artifact_result=result)
    _echo_json(result, fmt)


def _whole(result: Any) -> dict[str, Any] | None:
    """A result model with nothing trimmed, for a rendering that chooses for itself."""
    import json

    if not hasattr(result, "render"):
        return None
    with contextlib.suppress(Exception):
        data = json.loads(result.render(OutputFormat.json))
        return data if isinstance(data, dict) else None
    return None


def _caller_turn(result: Any) -> Any:
    """Attach the caller-latency facts measured by this CLI process.

    Here as well as in `decorate_result` because the warm daemon decorates its own responses,
    in a process that never saw the caller and so has no turn to report. The turn is opened and
    stamped out in this one, which makes this the only place that can answer for a routed call.
    """
    global _EMITTED_FINGERPRINT
    if _ENGINE is None:
        return result
    from .coaching import attach_caller_turn, emitted_fingerprint

    with contextlib.suppress(Exception):
        _EMITTED_FINGERPRINT = emitted_fingerprint(result) or _EMITTED_FINGERPRINT
    with contextlib.suppress(Exception):
        return attach_caller_turn(_ENGINE, result)
    return result


def _echo_json(data: Any, fmt: OutputFormat) -> None:
    import json

    indent = 2 if fmt is OutputFormat.pretty else None
    sep = None if indent else (",", ":")
    typer.echo(json.dumps(data, indent=indent, separators=sep, ensure_ascii=False))


def _same_caller(engine: Engine, previous: dict[str, Any]) -> bool:
    """Was *previous* run by whoever is running now, and recently enough to be "right after"?

    The journal is per-device, and running several agents against one host is a supported
    setup, so every one of them appends here. Measured 2026-08-10: an agent's very first
    `analyze` was told it was a "redundant analyze right after wait" — the `wait` belonged to
    a different process, minutes earlier. It reported the warning as misleading and guessed
    at "prior/shared AuA session state". A lint that accuses you of someone else's command
    teaches you to ignore it.

    The owner is the real discriminator; the age check covers entries written before the
    journal carried one, where a gap this large cannot be the "immediately after" the message
    claims. `pid` is no help — daemon-routed commands all carry the daemon's.
    """
    owner = getattr(engine, "_lease_owner_resolved", None)
    prev_owner = previous.get("owner")
    if owner and prev_owner:
        return bool(owner == prev_owner)
    prev_ms = previous.get("ts_ms")
    if not isinstance(prev_ms, (int, float)):
        return True
    return (time.time() * 1000.0 - float(prev_ms)) <= _SAME_TURN_MS


# One agent turn: the model reads the last response, decides, and issues the next command.
# Wide enough for a slow model to still be linted, far short of a gap between sessions.
_SAME_TURN_MS = 120_000


def _journal_serial_without_device(engine: Engine) -> str | None:
    """Return this caller's selected serial without connecting to the target.

    Soft lints run around daemon-routed commands.  Reading ``engine.device`` here creates a
    second local device user after the daemon has already produced the real response; that
    process can then wait behind the daemon's capture/command fence merely to print optional
    advice.  Routing has already resolved the lease into ``_lease_serial`` and the config, so
    either value is enough to choose the per-device journal without opening the device.
    """
    leased = getattr(engine, "_lease_serial", None)
    if isinstance(leased, str) and leased:
        return leased
    configured = getattr(getattr(engine.config, "device", None), "serial", None)
    return configured if isinstance(configured, str) and configured else None


def _previous_response_invited_a_reread(prev: dict[str, Any]) -> bool:
    """Use the same readiness/reuse decision as the response producer and review."""
    from .observation_contract import result_has_reusable_observation

    return not result_has_reusable_observation(prev)


def _warn_if_redundant_analyze(engine: Engine, args: dict[str, Any] | None = None) -> None:
    """Soft lint: `analyze` immediately after an observed action usually re-reads the same state."""
    if args is not None and args.get("cmd") != "analyze":
        return
    cfg = engine.config
    serial = _journal_serial_without_device(engine)
    try:
        from . import journal as journal_mod

        events = journal_mod.read_since(
            cfg.cache.dir,
            serial,
            limit=4,
            platform=_selected_platform_name(engine),
        )
        events = journal_mod.review_events(
            cfg.cache.dir, serial, events, platform=_selected_platform_name(engine)
        )
    except Exception:  # pragma: no cover - best effort
        return
    if len(events) < 2:
        return
    latest, previous = events[-1], events[-2]
    if latest.get("cmd") != "analyze" or not previous.get("ok"):
        return
    if not _same_caller(engine, previous):
        return
    prev = previous.get("result")
    if not isinstance(prev, dict):
        return
    if not prev.get("observation"):
        return
    if _previous_response_invited_a_reread(prev):
        # The previous response told the caller its observation might not be usable; an
        # `analyze` that follows that advice is recovery, not redundancy.
        return
    action = prev.get("action")
    if not isinstance(action, str):
        action = "session start" if previous.get("cmd") == "session_start" else None
    if action is None:
        return
    from .session import _diagnostic_read, _expected_probe, _review_fingerprint

    if _diagnostic_read(latest) or _expected_probe(latest) or _expected_probe(previous):
        return
    fingerprint = _review_fingerprint(previous)
    if not fingerprint or fingerprint != _review_fingerprint(latest):
        return
    logger.warning(
        "analyze returned the same semantic frame already supplied by %s. Reuse its "
        "observation for the next control; request another view when the verification needs it.",
        action,
    )


#: Journal `cmd` values that mean "the previous call was itself a wait". A global `--until`
#: records `await_predicate`; `wait-and-analyze` records its own internals.
_WAIT_COMMANDS = frozenset({"await_predicate", "wait_stable", "wait_changed", "wait_idle"})


def _warn_if_wait_could_have_been_until(engine: Engine, waited_for: str | None) -> None:
    """Mention already-proven positive evidence without judging a future wait as waste.

    This runs before the new wait. A prior wait may have proved appearance while this one
    verifies later dismissal, so its command name alone cannot establish redundancy.
    """
    cfg = engine.config
    serial = _journal_serial_without_device(engine)
    try:
        from . import journal as journal_mod

        events = journal_mod.read_since(
            cfg.cache.dir,
            serial,
            limit=4,
            platform=_selected_platform_name(engine),
        )
        events = journal_mod.review_events(
            cfg.cache.dir, serial, events, platform=_selected_platform_name(engine)
        )
    except Exception:  # pragma: no cover - best effort
        return
    if not events or not waited_for:
        return
    previous = events[-1]
    if not previous.get("ok"):
        return
    if not _same_caller(engine, previous):
        return
    prev = previous.get("result")
    if not isinstance(prev, dict) or _previous_response_invited_a_reread(prev):
        return
    from .session import _expected_probe

    if _expected_probe(previous) or prev.get("await_outcome") != "satisfied":
        return
    prior_args = previous.get("args") or {}
    client = previous.get("client") or {}
    if (prior_args.get("predicate") or client.get("until")) != f"text:{waited_for}":
        return
    logger.info(
        "the previous observation already satisfied text:%s; reuse it if that is all this "
        "check needs. A separate wait can still verify a later behavior.",
        waited_for,
    )


def _analyze_payload(result: Any) -> dict[str, Any] | None:
    """The full (untrimmed) dict form of an analyze result, whatever produced it.

    A projection must read fields the requested ``--format`` may have trimmed, and must
    work identically for the in-process pydantic result and the daemon's dict response.
    """
    if hasattr(result, "model_dump"):
        data = result.model_dump(mode="json")
    elif isinstance(result, dict):
        data = result
    else:  # pragma: no cover - defensive
        return None
    if not isinstance(data.get("elements"), list):
        return None
    # A projection is an output path like any other, so it publishes stable ids too. Without
    # this, `--fields` and `--format tsv` printed ordinals while plain `--format json` printed
    # identities — the same screen, two incompatible id spaces, chosen by a formatting flag.
    return publish_ids(data)


def _emit_analyze(result: Any, fmt: OutputFormat, view: Projection) -> None:
    """Emit an analyze result, through *view* when it asked for anything."""
    journal_context = _take_cli_journal(result)
    projection = _projection_request(view) if view.active else None
    if journal_context is not None and projection is not None:
        journal_context = replace(
            journal_context,
            client={**journal_context.client, "projection": projection},
        )
    result = _caller_turn(result)
    payload = _analyze_payload(result) if view.active else None
    if payload is None:
        _emit(result, fmt, _journal_context=journal_context)
        return
    if view.tsv:
        _record_cli_emitted(
            journal_context,
            view.apply(payload, fmt=OutputFormat.json),
        )
        typer.echo(view.render_tsv(payload))
        return
    emitted = view.apply(payload, fmt=fmt)
    _record_cli_emitted(journal_context, emitted)
    _echo_json(emitted, fmt)


# --------------------------------------------------------------------------- daemon route


def _warm(engine: Engine) -> None:
    """Force the lazy device connection so the engine's analyze-cache key (derived from
    the connected serial) matches what a prior ``analyze`` wrote. Action/inspect
    commands resolve cached element ids and need a device anyway, so this is free.
    """
    _ = engine.device


# Engine method name → daemon command name when the public transport spelling differs.
_DAEMON_CMD = {
    "input_text": "input",
}
_HOST_ONLY_ROUTE_METHODS = frozenset(
    # Nothing here touches a device. Routing them like device calls made a preference file
    # read demand a lease — and refuse with "no device found" — while the same call over MCP
    # needed nothing attached.
    {"flow_delete", "app_log_prefs", "app_log_prefs_set",
     "development_tools_status", "development_tools_setup", "development_tools_catalogue",
     "preview_list", "preview_render", "preview_inspect", "preview_check", "journey_validate",
     "journey_status", "journey_record"}
)
# These methods deliberately resolve only the leased serial before releasing Android's
# UiAutomation slot. Warming a Device here attaches uiautomator2 immediately before the
# handoff and creates the exact accessibility-service rebind race the helper path avoids.
_HELPER_HANDOFF_ROUTE_METHODS = frozenset({"run_model_on_device"})
_CAPTURE_READ_METHODS = frozenset(
    {"capture_status", "capture_last", "capture_export", "capture_explain"}
)

# Methods with NO durable representation outside the daemon process. For these an in-process
# answer is not a slower answer, it is a wrong one, so a daemon that cannot be made current has
# to produce an error rather than a silent downgrade.
#
# The capture *reads* used to be in here on the theory that their state lived only in the
# daemon. It does not: ``CaptureBuffer`` appends every kept frame to ``index.jsonl`` before the
# call that produced it returns, so ``capture_status``/``capture_last``/``capture_export``/
# ``capture_explain`` can be answered from disk by any process, labelled ``source:
# "disk-index"``. Listing them here blocked the restart that would have made the daemon current
# *and* blocked the fallback that could have answered anyway — the caller got neither.
#
# What is left genuinely has no file to read. A job's worker is a thread inside the daemon, and
# ``capture_on``/``capture_off``/``capture_prune`` mutate that process's sampler: run
# in-process they would start or stop a buffer inside a CLI that is about to exit, and report
# success for something that never happened.
_DAEMON_ONLY_METHODS = frozenset(
    {
        "capture_on",
        "capture_off",
        "capture_prune",
        "job_start",
        "job_status",
        "job_wait",
        "job_cancel",
        "job_list",
    }
)


def _daemon_error(err: dict[str, Any]) -> AuaError:
    """Reconstruct an :class:`AuaError` (with the right exit code) from a daemon error."""
    failure = _decode_daemon_error(err)
    if err.get("retry_safe") is False:
        failure.retry_safe = False
    return failure


def _decode_daemon_error(err: dict[str, Any]) -> AuaError:
    code = err.get("code", "error")
    message = err.get("message", "daemon error")
    hint = err.get("hint")
    if code in {"development_tool_failed", "android_cli_failed", "android_cli_timeout", "android_cli_invalid_output"}:
        from .errors import DevelopmentToolError

        result = err.get("result")
        return DevelopmentToolError(
            message,
            code=code,
            hint=hint,
            result=result if isinstance(result, dict) else None,
        )
    if code in {
        "android_cli_missing",
        "android_cli_unavailable",
        "android_cli_unsupported_version",
        "android_cli_setup_failed",
        "android_cli_host_unsupported",
        "android_cli_helper_conflict",
        "android_cli_helper_instance_changed",
    }:
        return ConfigError(message, code=code, hint=hint)
    mapping: dict[str, type[AuaError]] = {
        "usage": UsageError,
        "device": DeviceError,
        "config": ConfigError,
        "selector_not_found": SelectorNotFoundError,
        # Same shape as its sibling: both mean "your target is not here", and both now
        # carry the screen that proves it. Absent from this table, it fell through to a
        # plain AuaError with nowhere to put the observation.
        "element_not_found": ElementNotFoundError,
        "stale_element_id": StaleElementIdError,
        "selector_ambiguous": SelectorAmbiguousError,
        "expectation_failed": ExpectationFailed,
    }
    if code in {
        "mic_delivery_uncertain",
        "mic_recording_not_ready",
        "mic_delivered_release_failed",
        "mic_toggle_start_uncertain",
        "mic_toggle_stop_uncertain",
    }:
        from .mic import (
            MicDeliveredReleaseError,
            MicDeliveryUncertainError,
            MicRecordingNotReadyError,
            MicToggleStartUncertainError,
            MicToggleStopUncertainError,
        )

        result = err.get("result")
        raw_followups = err.get("followup_errors")
        followups = (
            [dict(item) for item in raw_followups if isinstance(item, dict)]
            if isinstance(raw_followups, list)
            else None
        )
        if code == "mic_recording_not_ready":
            readiness = err.get("recording_readiness")
            return MicRecordingNotReadyError(
                message,
                hint=hint,
                readiness=readiness if isinstance(readiness, dict) else None,
                result=result if isinstance(result, dict) else None,
                followup_errors=followups,
            )
        error_type = {
            "mic_delivery_uncertain": MicDeliveryUncertainError,
            "mic_delivered_release_failed": MicDeliveredReleaseError,
            "mic_toggle_start_uncertain": MicToggleStartUncertainError,
            "mic_toggle_stop_uncertain": MicToggleStopUncertainError,
        }[code]
        return error_type(
            message,
            hint=hint,
            result=result if isinstance(result, dict) else None,
            followup_errors=followups,
        )
    device_error_codes = {
        "web_click_unconfirmed",
        "web_target_closed",
        "web_page_closed",
        "web_extension_disconnected",
        "app_clear_unsettled",
        "launch_observation_mismatch",
        "mic_endpoint_missing",
        "mic_repeat_unsafe",
        "mic_guard_unavailable",
        "mic_injection_precondition",
        "mic_injection_rejected",
        "mic_endpoint_auth_failed",
        "mic_injection_timeout",
        "mic_emulator_unavailable",
        "mic_injection_failed",
        "mic_speech_failed",
        "mic_toggle_owner_unknown",
        "mic_toggle_owner_changed",
        "tap_delivery_uncertain",
        "single_tap_unsupported",
    }
    if code in device_error_codes:
        return DeviceError(message, hint=hint, code=code)
    if code in mapping:
        rebuilt = mapping[code](message, hint=hint)
        # A miss that already read the screen sends it back; rebuilding the error from
        # message/hint/code alone dropped it at the daemon boundary, so the caller was told the
        # observation was attached and then handed a payload without one.
        observation = err.get("observation")
        if observation is not None and hasattr(rebuilt, "observation"):
            rebuilt.observation = observation
        return rebuilt
    if code.startswith("provider"):
        out = AuaError(message, hint=hint, code=code)
        out.exit_code = ExitCode.PROVIDER
        return out
    if code == "wait_timeout":
        out = AuaError(message, hint=hint, code=code)
        out.exit_code = ExitCode.DEVICE
        return out
    return AuaError(message, hint=hint, code=code)


def _capture_session_live(daemon_mod: Any, cfg: Any) -> bool:
    """True only when the daemon confirms it is recording. Any doubt answers False."""
    try:
        with daemon_mod.DaemonClient(daemon_mod.socket_path(cfg), timeout=2.0) as client:
            resp = client.call("capture_status")
    except Exception:  # pragma: no cover - a daemon too old to answer has no buffer to lose
        return False
    if not resp.get("ok"):
        return False
    return bool((resp.get("result") or {}).get("running"))


def _daemon_is_mid_job(daemon_mod: Any, cfg: Any) -> bool:
    """Whether the daemon at this config's socket still has a background job in flight.

    Answers False when it cannot tell. A daemon writes its pidfile before it accepts anything,
    so no pid means no job can be attributed to it; treating "unknown" as busy instead would
    make one unreadable file permanently reinstate the tax this check exists to bound.
    """
    with contextlib.suppress(Exception):
        pid, _ = daemon_mod.read_pidfile(daemon_mod.socket_path(cfg) + ".pid")
        if pid is None:
            return False
        from . import jobs as jobs_mod

        return bool(jobs_mod.worker_is_busy(cfg.cache.dir, pid))
    return False


def _restart_hint(daemon_mod: Any, cfg: Any) -> str:
    """A restart command that reaches the daemon actually in play.

    `socket_path` appends the serial when one is known, so a bare `aua daemon stop` signals
    `daemon.sock` while the daemon under discussion lives on `daemon.sock.<serial>`. The hint
    used to omit the serial, which made following it a no-op: `stop` reported success, `start`
    adopted the serial-less socket, and the next pinned call routed straight back to the same
    stale daemon. Resolve the serial into the text so the advice is executable as printed.
    """
    serial = None
    with contextlib.suppress(Exception):
        serial = daemon_mod.effective_serial(cfg)
    pin = f"--serial {serial} " if serial else ""
    return f"Restart it: `aua {pin}daemon stop && aua {pin}daemon start`."


# A failed restart costs `stop` (up to 5s) plus `start` (up to 5s) and changes nothing. Persist
# the retry deadline beside the socket: every CLI command is a new process, so a module dict
# forgot the cooldown before the next invocation could benefit from it.
_SKEW_RESTART_COOLDOWN_S = 30.0


def _skew_backoff_path(socket: str) -> Path:
    return Path(socket + ".restart-backoff")


def _skew_backoff_active(socket: str, now: float) -> bool:
    try:
        return float(_skew_backoff_path(socket).read_text(encoding="utf-8")) > now
    except (OSError, ValueError):
        return False


def _replace_skewed_daemon(daemon_mod: Any, cfg: Any, ver: str) -> bool:
    """Restart a daemon serving different code, so calls keep the warm path.

    Skew is not a reason to degrade silently. The in-process fallback pays a device connect
    on every call (~6x slower), and the warning saying so goes to stderr, where a caller
    reading stdout never sees it. Restarting pays one connect, once. In an editable install the
    source fingerprint moves on every edit, so skew is the resting state during development,
    not an exception: measured 2026-08-19, thirteen consecutive calls each warned and each paid
    the full attach because this function always refused.

    It refused because it also asked whether the capture ring buffer was recording, and
    `capture.enabled` defaults to true, so `serve` starts one on every warm daemon — the guard
    matched every daemon there is. It was protecting frames nobody could reach either: under
    skew every `capture_*` command is in `_DAEMON_ONLY_METHODS` and raises rather than
    answering, so those frames stay unreadable until the daemon is replaced. `_route` therefore
    lets that refusal stand for the reads themselves and restarts for everything else.

    A live background job is the one thing a restart genuinely destroys. Its worker is a thread
    inside the daemon, and the daemon can still answer pings while it runs — every other kind of
    in-flight call blocks the serialized accept loop, which makes the version ping unanswerable
    and stops skew from being detected at all. So that case is checked explicitly and yields to
    the slow path.

    Scope is per device throughout: `socket_path` appends the serial `_route` resolved from the
    lease, so a concurrent agent's daemon on another emulator is never signalled.
    """
    if _daemon_is_mid_job(daemon_mod, cfg):
        return False
    socket = ""
    with contextlib.suppress(Exception):
        socket = str(daemon_mod.socket_path(cfg))
    now = time.time()
    if socket and _skew_backoff_active(socket, now):
        return False
    with contextlib.suppress(Exception):
        daemon_mod.stop(cfg)
        daemon_mod.start(cfg, serial=cfg.device.serial)
        if daemon_mod.running_version(cfg) == daemon_mod._aua_version():
            with contextlib.suppress(OSError):
                _skew_backoff_path(socket).unlink()
            logger.info("replaced a daemon running aua %s with %s", ver, daemon_mod._aua_version())
            return True
    if socket:
        from .atomic import atomic_write_text

        with contextlib.suppress(Exception):
            atomic_write_text(_skew_backoff_path(socket), str(now + _SKEW_RESTART_COOLDOWN_S))
        logger.info(
            "a skew restart of %s did not take; not retrying for %.0fs",
            socket,
            _SKEW_RESTART_COOLDOWN_S,
        )
    return False


def _replace_policy_mismatched_daemon(daemon_mod: Any, cfg: Any, expected: str) -> bool:
    """Restart stale policy state only when doing so cannot discard a live capture."""
    if _capture_session_live(daemon_mod, cfg):
        return False
    with contextlib.suppress(Exception):
        daemon_mod.stop(cfg)
        daemon_mod.start(cfg, serial=cfg.device.serial)
        return daemon_mod.running_policy_fingerprint(cfg) == expected
    return False


def _replace_runtime_mismatched_daemon(daemon_mod: Any, cfg: Any, expected: str) -> bool:
    """Replace a per-target daemon born with different runtime configuration."""

    if _daemon_is_mid_job(daemon_mod, cfg):
        return False
    with contextlib.suppress(Exception):
        daemon_mod.stop(cfg)
        daemon_mod.start(cfg, serial=cfg.device.serial)
        return daemon_mod.running_runtime_fingerprint(cfg) == expected
    return False


def _hand_over_app(engine: Engine, started: dict[str, Any]) -> None:
    """Tell the warm daemon which app a session began in.

    The session starts in this process and every later command runs in the daemon. Where an app is
    no more than a choice AuA remembers, the daemon would have none, or still the one from before.
    """
    app = started.get("package")
    if not app or not started.get("ok") or not engine.platform.supports("app.attach"):
        return
    engine.release_device_use()  # the daemon waits for this before it touches the device
    try:
        _route(engine, "app_attach", app=app)
    except AuaError as exc:
        started.setdefault("warnings", []).append(
            f"Later commands do not know this app yet ({exc.message}). Begin with the step \"open {app}\"."
        )


def _route(engine: Engine, method: str, **kwargs: Any) -> Any:
    """Run an engine call through the daemon when one is live, else in-process.

    Best-effort: any failure connecting to / importing the daemon falls back to the
    in-process engine. A structured error returned by the daemon is raised as the
    matching :class:`AuaError` (it is the answer, so it must not be swallowed).
    """
    cfg = engine.config
    journal_component = kwargs.pop("_journal_component", {})
    journal_privacy_cmd_raw = kwargs.pop("_journal_privacy_cmd", None)
    journal_privacy_cmd = str(journal_privacy_cmd_raw) if journal_privacy_cmd_raw else None
    # Resolve the process-bound lease *before* choosing a daemon socket.  A daemon is bound
    # to one physical device, so routing an unpinned call through the unsuffixed socket and
    # leasing only inside that daemon can make the lease registry say "emulator-5558" while
    # the already-connected Engine is still driving emulator-5554.  Besides crossing agent
    # boundaries, that also makes jobs/session state appear to vanish on the next invocation.
    # Lease discovery does not connect to uiautomator2; it is the cheap ownership decision
    # every transport must share.
    host_only = method in _HOST_ONLY_ROUTE_METHODS
    if method == "development_tool":
        spec = engine.development_tool_spec(**kwargs)
        host_only = spec["scope"] == "host"
    runtime_session = method in {"session_start", "session_finish", "journey_start", "journey_finish"} and engine.platform.supports(
        "session.state"
    )
    # These reads inspect the page and handle cache owned by the warm session. A fresh
    # in-process Engine would launch an unrelated browser rather than read that session.
    session_read = method in {"inspect", "resolve", "session_walk"} and engine.platform.supports(
        "session.state"
    )
    persistent_context = method.startswith("browser_") or runtime_session or session_read
    # Session bootstrap owns pool discovery, optional provisioning, and the first lease claim.
    # Run that boundary in this caller process so the lease is bound to the agent rather than a
    # detached daemon. Adapters with session.state instead need start/finish in the same
    # process as UI actions, since that runtime owns the captured session baseline.
    # Resolve their caller lease below before selecting the persistent target daemon.
    bootstrap_session = method in {"session_start", "journey_start"} and not runtime_session
    unused_claim: str | None = None
    if host_only:
        # Host-only flow metadata commands still belong to the calling agent's active goal
        # session. Resolve identity and the explicit serial without claiming/connecting to the
        # device, so two idempotent deletes are both accounted for instead of the second one
        # becoming an anonymous journal row.
        _resolve_owner_context_without_device(engine)
    elif not bootstrap_session:
        lease_serial = getattr(engine, "_lease_serial", None)
        lease_device = getattr(engine, "_lease_device", None)
        if not lease_serial and callable(lease_device):
            lease_serial = lease_device()
            if (lease_serial and method in {"analyze", "session_finish"}
                    and not getattr(engine, "_lease_was_preexisting", True)):
                # The CLI resolves a lease before daemon routing. The daemon
                # sees it as preexisting, even when no session ever started.
                from . import leases

                entry = leases.read_lease(
                    engine._lease_registry_dir, lease_serial, platform=engine.platform.name,
                )
                unused_claim = entry.get("generation") if entry else None
        if lease_serial:
            cfg.device.serial = lease_serial
        if (
            method in {"session_start", "journey_start"}
            and lease_serial
            and not getattr(engine, "_lease_was_preexisting", True)
        ):
            # The daemon sees the caller's just-created claim as preexisting. Carry its true
            # origin so failed attachment can return that lease without dropping an older one.
            kwargs["_bootstrap_new_lease"] = True
    if getattr(cfg.daemon, "enabled", False) and not host_only and not bootstrap_session:
        try:
            from . import daemon as daemon_mod

            # Auto-start the warm daemon on first use so cold CLI calls don't pay
            # Python+u2 connect on every subsequent invocation.
            if getattr(cfg.perf, "auto_daemon", True) and not daemon_mod.is_running(cfg):
                with contextlib.suppress(Exception):
                    daemon_mod.start(cfg, serial=cfg.device.serial)

            ver = daemon_mod.running_version(cfg)
            # A daemon running OLDER code than this CLI can reject new args (e.g. a kwarg
            # added since it started) → confusing crashes. On a version mismatch, skip the
            # daemon and run in-process; a `None` version is a pre-report daemon (trusted).
            #
            # Compare the FULL identity (version + loaded-source fingerprint), not the bare
            # version: during development both sides are the same release, so a plain version
            # check never fires and an edited file keeps being served from the daemon's memory.
            # Must be symmetric — comparing a composite against a bare `__version__` would
            # make every call look skewed and silently disable the daemon.
            skew = isinstance(ver, str) and ver != daemon_mod._aua_version()
            # Try to make the daemon current BEFORE deciding anything else. The old order
            # refused the daemon-only methods first and only then attempted the replacement,
            # which made those methods the one class of call that could never heal itself: a
            # skewed daemon refused them forever, and the hint it printed
            # (`aua daemon stop && aua daemon start`, no serial) stopped a socket nobody used.
            # Everything else restarted and went warm on the very next line.
            preserve_live_capture = bool(
                skew and method in _CAPTURE_READ_METHODS and _capture_session_live(daemon_mod, cfg)
            )
            if (
                skew
                and not preserve_live_capture
                and _replace_skewed_daemon(daemon_mod, cfg, str(ver))
            ):
                ver = daemon_mod.running_version(cfg)
                skew = False
            elif preserve_live_capture:
                # Ask the process that owns the current session. Restarting before a read
                # destroys the only authoritative in-memory mark/window the caller requested.
                skew = False
            restart_hint = _restart_hint(daemon_mod, cfg)
            if skew and (method in _DAEMON_ONLY_METHODS or persistent_context):
                # Reached only when the replacement could not be done — in practice because
                # another agent's background job is still running inside that daemon. There is
                # no durable form of this state to fall back on (see _DAEMON_ONLY_METHODS), so
                # an in-process answer would be wrong rather than merely slow.
                raise UsageError(
                    f"the running daemon is executing different code than this CLI, and "
                    f"`{method}` has no answer outside that process",
                    hint=restart_hint,
                )
            if skew:
                logger.warning(
                    "daemon runs aua %s but this CLI is %s; using in-process. Restart it: %s",
                    ver,
                    daemon_mod._aua_version(),
                    restart_hint,
                )
            expected_policy: str | None = None
            if ver is not False and not skew:
                expected_runtime = daemon_mod.runtime_config_fingerprint(cfg)
                live_runtime: str | None | bool = False
                with contextlib.suppress(Exception):
                    live_runtime = daemon_mod.running_runtime_fingerprint(cfg)
                runtime_mismatch = live_runtime is not False and live_runtime != expected_runtime
                if runtime_mismatch and _replace_runtime_mismatched_daemon(
                    daemon_mod, cfg, expected_runtime
                ):
                    ver = daemon_mod.running_version(cfg)
                    runtime_mismatch = False
                if runtime_mismatch:
                    raise UsageError(
                        "the running daemon uses a different target runtime configuration",
                        hint=_restart_hint(daemon_mod, cfg),
                        code="daemon_runtime_mismatch",
                    )
                expected_policy = daemon_mod.policy_config_fingerprint(cfg)
                live_policy = daemon_mod.running_policy_fingerprint(cfg)
                # ``False`` is an unresponsive/busy ping; the expected fingerprint is also
                # carried on the real request, so the daemon revalidates after it dequeues it.
                # ``None`` is a responsive pre-fingerprint daemon and is therefore stale.
                mismatch = live_policy is not False and live_policy != expected_policy
                if mismatch and _replace_policy_mismatched_daemon(daemon_mod, cfg, expected_policy):
                    ver = daemon_mod.running_version(cfg)
                    mismatch = False
                if mismatch:
                    raise UsageError(
                        "the running daemon uses a different local policy configuration",
                        hint="Restart it: `aua daemon stop && aua daemon start`.",
                        code="policy_config_mismatch",
                    )
            if ver is not False and not skew:
                from . import leases as _leases

                client_options: dict[str, Any] = {
                    "owner": _leases.resolve_owner(getattr(engine, "_lease_owner", None)),
                    "invocation_id": _INVOCATION_ID,
                }
                if journal_component:
                    client_options["journal_component"] = journal_component
                if _EXPECTED_ERROR_CODE:
                    client_options["expected_error_code"] = _EXPECTED_ERROR_CODE
                if journal_privacy_cmd:
                    client_options["journal_privacy_cmd"] = journal_privacy_cmd
                client_options["policy_fingerprint"] = expected_policy
                client_options["runtime_fingerprint"] = daemon_mod.runtime_config_fingerprint(cfg)
                # The warm daemon owns the long-lived Engine/provider cache. Ask it to attach
                # goal progress and optional policy output before journaling/serialization so a
                # short-lived CLI process never reloads the local model for the same response.
                client_options["decorate_response"] = True
                client = daemon_mod.DaemonClient(
                    daemon_mod.socket_path(cfg),
                    **client_options,
                )
                cmd = _DAEMON_CMD.get(method, method)
                resp = client.call(cmd, **kwargs)
                if resp.get("journal_detail_id"):
                    from .cli_invocations import note_record

                    note_record(_INVOCATION_ID)
                if resp.get("ok"):
                    if resp.get("response_decorated") is True:
                        result = resp.get("result")
                    else:
                        from .coaching import decorate_result

                        # Compatibility fallback for an older daemon that ignored the request
                        # flag.
                        result = decorate_result(
                            engine,
                            cmd,
                            resp.get("result"),
                            args=kwargs,
                            invocation_id=_INVOCATION_ID,
                        )
                    daemon_serial = getattr(engine, "_lease_serial", None) or cfg.device.serial
                    detail_id = resp.get("journal_detail_id")
                    return _remember_cli_journal(
                        result,
                        engine=engine,
                        cmd=cmd,
                        args=kwargs,
                        serial=daemon_serial,
                        detail_id=detail_id if isinstance(detail_id, str) else None,
                    )
                error = resp.get("error", {})
                if unused_claim and error.get("code") in {"no_target", "no_active_session"}:
                    engine._release_unused_claim(unused_claim)
                raise _daemon_error(error)
        except AuaError:
            raise
        except Exception as exc:  # pragma: no cover - daemon optional / unreachable
            # A serialized daemon may be busy in a long Engine call and unable to answer its
            # two-second health ping.  Its live pidfile still proves that it owns the device;
            # falling back here would let a second Engine mutate the same screen concurrently.
            if "daemon_mod" in locals() and daemon_mod.process_running(cfg):
                raise DaemonBusyError(
                    "the live AuA daemon is still handling another request",
                    hint=(
                        "Wait for that call to finish and inspect its result. Do not start "
                        "another daemon or repeat a state-changing action."
                    ),
                ) from exc
            logger.debug("daemon route unavailable, running in-process: %s", exc)
    if persistent_context:
        raise UsageError(
            "this CLI command requires the warm daemon that owns the target context",
            hint="Enable daemon.enabled and perf.auto_daemon, or start `aua daemon start`.",
            code="session_daemon_required" if runtime_session else "browser_daemon_required",
        )
    # In-process path — journal here (daemon path is journaled inside the daemon).
    from . import journal as journal_mod

    t0 = time.monotonic()
    serial = cfg.device.serial if host_only else None
    if not host_only and not bootstrap_session:
        with contextlib.suppress(Exception):
            serial = engine.device.serial
    try:
        if (
            not host_only
            and not bootstrap_session
            and method not in _HELPER_HANDOFF_ROUTE_METHODS
        ):
            _warm(engine)
        result = getattr(engine, method)(**kwargs)
        if bootstrap_session and isinstance(result, dict):
            selected = result.get("serial")
            if isinstance(selected, str) and selected:
                serial = selected
        from .coaching import decorate_result

        result = decorate_result(
            engine,
            _DAEMON_CMD.get(method, method),
            result,
            args=kwargs,
            current_recorded=False,
            invocation_id=_INVOCATION_ID,
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )
        detail_id = None
        with contextlib.suppress(Exception):
            detail_id = journal_mod.record(
                cache_dir=cfg.cache.dir,
                serial=serial,
                platform=_selected_platform_name(engine),
                source="cli",
                cmd=_DAEMON_CMD.get(method, method),
                args=kwargs,
                ok=not (isinstance(result, dict) and result.get("ok") is False)
                and not (hasattr(result, "ok") and result.ok is False),
                duration_ms=(time.monotonic() - t0) * 1000.0,
                result=result,
                owner=getattr(engine, "_lease_owner_resolved", None),
                extra={
                    **journal_component,
                    **({"invocation_id": _INVOCATION_ID} if _INVOCATION_ID else {}),
                    **(
                        {
                            "expected_error_code": _EXPECTED_ERROR_CODE,
                            "expected_error_matched": False,
                        }
                        if _EXPECTED_ERROR_CODE
                        else {}
                    ),
                },
                privacy_cmd=journal_privacy_cmd,
            )
        return _remember_cli_journal(
            result,
            engine=engine,
            cmd=_DAEMON_CMD.get(method, method),
            args=kwargs,
            serial=serial,
            detail_id=detail_id,
        )
    except AuaError as err:
        with contextlib.suppress(Exception):
            error_value = err.to_dict().get("error")
            journal_mod.record(
                cache_dir=cfg.cache.dir,
                serial=serial,
                platform=_selected_platform_name(engine),
                source="cli",
                cmd=_DAEMON_CMD.get(method, method),
                args=kwargs,
                ok=False,
                duration_ms=(time.monotonic() - t0) * 1000.0,
                error=error_value if isinstance(error_value, dict) else None,
                owner=getattr(engine, "_lease_owner_resolved", None),
                extra={
                    **journal_component,
                    **({"invocation_id": _INVOCATION_ID} if _INVOCATION_ID else {}),
                    **(
                        {
                            "expected_error_code": _EXPECTED_ERROR_CODE,
                            "expected_error_matched": err.code == _EXPECTED_ERROR_CODE,
                        }
                        if _EXPECTED_ERROR_CODE
                        else {}
                    ),
                },
                privacy_cmd=journal_privacy_cmd,
            )
        raise


# --------------------------------------------------------------------------- app


_GUIDE_POINTER = (
    "Run `aua guide` for the full agent operating manual (session protocol, escalation "
    "ladder, memory, schema, exit codes); `aua guide --emit-skill` regenerates the shared "
    "Claude/Codex skill from the same source."
)

#: Lines per page of `--help` / `guide`. Sized so one page survives a tool-output limit whole.
HELP_PAGE_LINES = 55


def _page_arg(argv: list[str] | None = None) -> int:
    """``--page N`` / ``--page=N`` read straight from argv.

    Click's ``--help`` is eager: it renders and exits during parsing, before a normally-declared
    option would bind. Reading argv is what makes ``aua --help --page 2`` work at all.
    """
    args = sys.argv[1:] if argv is None else argv
    for i, arg in enumerate(args):
        if arg == "--page" and i + 1 < len(args):
            raw = args[i + 1]
        elif arg.startswith("--page="):
            raw = arg.split("=", 1)[1]
        else:
            continue
        try:
            return max(1, int(raw))
        except ValueError:
            return 1
    return 1


def paginate(text: str, page: int, *, per_page: int = HELP_PAGE_LINES, more: str = "") -> str:
    """One page of *text*, ending with the command that returns the next one.

    Long help reaches an agent through a tool that truncates, and a silent cut is
    indistinguishable from "that is all there is". Measured: a fresh agent read `aua --help`
    (172 lines), had it cut, concluded typing was undocumented, and only learned the syntax by
    failing a call. Splitting the text is not the fix on its own — the footer is, because it is
    the only thing that tells the reader something was withheld.
    """
    lines = text.splitlines()
    total = max(1, -(-len(lines) // per_page))
    page = min(max(1, page), total)
    if total == 1:
        return text
    chunk = lines[(page - 1) * per_page : page * per_page]
    footer = f"— page {page} of {total} —"
    footer += f"  next: {more.format(page=page + 1)}" if page < total and more else "  (end)"
    return "\n".join([*chunk, "", footer])


class UnknownCommand(AuaError):
    """A name that is not a command, answered with the one that was meant plus how to drive."""

    exit_code = ExitCode.USAGE
    code = "unknown_command"

    def __init__(self, name: str, available: list[str] | None = None) -> None:
        from .guide import COMMAND_SYNONYMS

        self.meant = COMMAND_SYNONYMS.get(name.lower())
        # The real vocabulary. Without it the only way to learn a command name was
        # `aua --help`, whose first page carried none — so a caller that guessed wrong
        # had nothing new to go on and guessed again.
        self.available = sorted(available or [])
        message = f"`aua {name}` is not a command."
        if self.meant:
            message += f" Use `aua {self.meant}`."
        elif self.available:
            message += f" Available: {', '.join(self.available)}."
        self.recommended_call = f"aua {self.meant} --help" if self.meant else "aua guide --brief"
        super().__init__(message, hint=self.recommended_call)

    def to_dict(self) -> dict[str, object]:
        from .guide import ORIENTATION

        out = super().to_dict()
        err = out["error"]
        if isinstance(err, dict):
            if self.meant:
                err["did_you_mean"] = self.meant
            if self.available and not self.meant:
                err["available_commands"] = self.available
                err["how_to_drive"] = [f"{cmd}  # {why}" for cmd, why in ORIENTATION]
            err["recommended_call"] = self.recommended_call
        return out


class GuidingGroup(JournalGroup):
    """Answer an unknown command with what was meant and how to drive, not a spelling guess.

    Click's fallback is string distance over command names, which is worse than nothing here: it
    sent `tree` to `target` and `state` to `paste`, and offered no suggestion at all for `ui`,
    `dump` or `elements`. An agent that guessed has not read the guide, so the failure is the only
    place it will read anything — it carries the orientation block rather than a usage page.
    """

    def main(self, *args: Any, **kwargs: Any) -> Any:
        # The console entry point now has the actual Click tree. Reuse it for
        # option discovery instead of constructing all commands again per flag.
        if not args and kwargs.get("args") is None:
            argv = alias_fields_on_actions(sys.argv[1:], root=self)
            sys.argv[1:] = hoist_global_options(argv, root=self)
        return super().main(*args, **kwargs)

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        # Typer renders help through rich straight to stdout rather than into `formatter`, so the
        # only way to page it is to catch what it wrote.
        import contextlib
        import io
        import textwrap

        from .guide import ORIENTATION

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            super().format_help(ctx, formatter)
        rendered = buffer.getvalue() or formatter.getvalue()
        # Paging alone would make page 1 fifty-five lines of global options and not one command.
        # Whatever a truncating reader gets, it must be the loop.
        names = sorted(self.list_commands(ctx))
        head = [
            "The loop — everything else is a variation on these:",
            *(f"  {cmd}  # {why}" for cmd, why in ORIENTATION),
            "",
            # The rendered help puts ~55 lines of global options ahead of the command
            # table, so on a paged terminal page 1 carried not one command name and
            # `aua --help | grep <name>` found nothing. Agents answered that by guessing
            # names, failing, and re-reading page 1 — measured 110 help calls in one run.
            "All commands (`aua <command> --help` for one):",
            *textwrap.wrap(", ".join(names), width=76, initial_indent="  ", subsequent_indent="  "),
            "",
        ]
        body = "\n".join([*head, rendered.rstrip("\n")])
        shown = paginate(body, _page_arg(), more="aua --help --page {page}")
        click.echo(shown)
        _journal_cli_recovery(
            ctx,
            event="help",
            ok=True,
            recommended_call="aua guide --brief",
            response_text=shown,
            argv=["--help"] + ([f"--page={_page_arg()}"] if _page_arg() > 1 else []),
        )

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError:
            name = next((a for a in args if not a.startswith("-")), "")
            if not name or name in self.commands:
                raise
            import json

            err = UnknownCommand(name, list(self.list_commands(ctx)))
            _journal_cli_recovery(
                ctx,
                event="usage_error",
                ok=False,
                error=err,
                recommended_call=err.recommended_call,
                response_text=json.dumps(err.to_dict(), ensure_ascii=False, indent=2),
                argv=list(args),
            )
            emit_error(err)
            raise typer.Exit(int(err.exit_code)) from None

    def invoke(self, ctx: click.Context) -> Any:
        """Answer a missing argument with the values it accepts.

        Click prints `Missing argument 'ACTION'` over a usage line that names the argument
        again and nothing else. The accepted values are right there in the parameter's help and
        never reach the caller, so the only way on is a second call to `--help`. Measured
        2026-08-10: two separate agents ran `aua app`, and both spent that extra command.
        """
        try:
            return super().invoke(ctx)
        except click.MissingParameter as exc:
            param = exc.param
            choices = (getattr(param, "help", "") or "").strip().rstrip(".")
            if not choices or not param:
                raise
            metavar = getattr(param, "metavar", None) or param.name.upper()
            # The group's own `info_name` is `aua`; the command that is missing the argument
            # is one level down, and naming the wrong one would put a broken example in the
            # hint — the exact failure this is here to stop.
            path = getattr(exc.ctx, "command_path", None) or ctx.info_name
            recommended_call = f"{path} {choices.split('|')[0].strip()}"
            import json

            err = RecommendedUsageError(
                f"`{path} {metavar}` needs a value",
                hint=f"One of: {choices}. Pass it as the first argument, e.g. "
                f"`{recommended_call}`.",
                recommended_call=recommended_call,
            )
            _journal_cli_recovery(
                exc.ctx or ctx,
                event="usage_error",
                ok=False,
                error=err,
                recommended_call=recommended_call,
                response_text=json.dumps(err.to_dict(), ensure_ascii=False, indent=2),
            )
            emit_error(err)
            raise typer.Exit(int(err.exit_code)) from None


app = typer.Typer(
    name="aua",
    cls=GuidingGroup,
    help=(
        "AuA helps agents inspect and test Android, iOS, Mac and web interfaces.\n\n"
        + _GUIDE_POINTER
    ),
    epilog=_GUIDE_POINTER,
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)


@app.command("drive")
def drive_cmd(
    ctx: typer.Context,
    goal: str = typer.Argument(..., help="What to reach, in plain words."),
    budget: int = typer.Option(8, "--budget", help="Most steps to take before handing back."),
) -> None:
    """Find your way to a goal from the host — works on any device, no helper needed.

    The same scoring rule as `aua helper drive`, running here instead of inside the helper APK. One
    round trip per step rather than none, and in exchange it needs no root, no sideloaded
    accessibility service and no permission grant — so it works on retail phones and Play-image
    emulators, where the device lane cannot run at all.

    Use `aua helper drive` when the target is rootable and the flow is long enough for the handover
    to pay for itself. Use this everywhere else.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.drive_on_host(goal, budget=budget), fmt)

    _run(ctx, go)


@app.command("capabilities")
def capabilities_cmd(
    ctx: typer.Context,
    goal: str | None = typer.Option(None, "--goal", help="Rank capabilities for this goal."),
) -> None:
    """Discover the canonical CLI/MCP capability catalogue without needing a device."""
    from .capabilities import capabilities_for_goal, capability_manifest

    payload = capabilities_for_goal(goal) if goal else capability_manifest()
    _echo_json({"goal": goal, "capabilities": payload}, _opts(ctx).fmt())


@app.command("update")
def update_cmd(
    check: bool = typer.Option(
        False,
        "--check",
        help="Check the latest release (the default; explicit for automation).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print one machine-readable JSON object."),
    force: bool = typer.Option(False, "--force", help="Bypass the one-hour release cache."),
    install: bool = typer.Option(
        False,
        "--install",
        help="Install the latest release (or --version) over this aua when it is a uv tool "
        "install; otherwise print the exact command for this install.",
    ),
    version: str | None = typer.Option(
        None, "--version", help="With --install: the release to install, e.g. 0.33.0."
    ),
) -> None:
    """Check for a newer AuA release, or install one, without pulling main or touching a device.

    Exit 0 means this version is current, 10 means an update is available, and 1 means the
    check could not run. The distinct update exit lets an automation branch without parsing text.
    With --install, 0 means the target is now installed, 10 that the printed commands must be run.
    """
    import json

    from .release_check import check_for_update, format_status

    # `--check` names the safe operation for scripts, and stays the default: installing only
    # ever happens when --install asks for it.
    _ = check
    if version and not install:
        emit_error(UsageError("--version selects what --install installs; add --install"))
        raise typer.Exit(int(ExitCode.USAGE))
    if install:
        from .release_install import format_result
        from .release_install import install as install_release

        try:
            result = install_release(version)
        except AuaError as err:
            emit_error(err)
            raise typer.Exit(int(err.exit_code)) from err
        if as_json:
            typer.echo(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        else:
            typer.echo(format_result(result))
        if not result.get("ok"):
            raise typer.Exit(int(ExitCode.INTERNAL))
        if result.get("action") == "manual":
            raise typer.Exit(10)
        return
    status = check_for_update(force=force)

    repo = Path(__file__).resolve().parents[2]
    repo_dir = str(repo) if (repo / ".git").exists() else None
    if as_json:
        typer.echo(json.dumps(asdict(status), ensure_ascii=False, separators=(",", ":")))
    else:
        typer.echo(format_status(status, repo_dir=repo_dir))

    if status.error is not None:
        raise typer.Exit(int(ExitCode.INTERNAL))
    if status.update_available:
        raise typer.Exit(10)


@app.callback()
def main(
    ctx: typer.Context,
    platform: str | None = typer.Option(
        None,
        "--platform",
        help="Default android. Use web for isolated browsing or chrome for approved Chrome access.",
    ),
    serial: str | None = typer.Option(
        None,
        "--serial",
        help="Initial/explicit target override; ordinary commands use the agent's one sticky "
        "lease. Switching requires `lease acquire <serial> --replace`.",
    ),
    config: str | None = typer.Option(None, "--config", help="Explicit config file path."),
    format: str | None = typer.Option(
        None,
        "--format",
        help="Output format: json|pretty|compact|tsv|delta|msgpack (tsv/delta/msgpack: analyze).",
    ),
    profile: str | None = typer.Option(None, "--profile", help="Named config profile to overlay."),
    # Declared so Click accepts it; the value is read from argv in `_page_arg`, because `--help`
    # is eager and renders before a normal option would ever bind.
    page: int = typer.Option(
        1, "--page", hidden=True, help="Which page of `--help` / `guide` output to print."
    ),
    timeout: int | None = typer.Option(None, "--timeout", help="Per-operation timeout in ms."),
    log_level: str = typer.Option(
        "warn", "--log-level", help="error|warn|info|debug (logs → stderr)."
    ),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass the cached analyze result."),
    no_app_logs: bool = typer.Option(
        False,
        "--no-app-logs",
        help="Do not fold what the app logged during an action into its observation.",
    ),
    app_log_levels: str | None = typer.Option(
        None,
        "--app-logs",
        metavar="LEVELS",
        help="Log priorities folded into an action's observation (default DWEF). "
        "A set, not a floor: `I` is noisier than `D` on Android. `F` is always included.",
    ),
    with_image: bool = typer.Option(
        False,
        "--with-image",
        help="Session default: save raw screenshots on analyze/actions "
        "(override per-command with --with-image PATH or omit).",
    ),
    observe_fields: str | None = typer.Option(
        None,
        "--observe-fields",
        metavar="NAMES|all",
        help="Columns kept in an action's post-action observation ('all' = full dump). "
        "Defaults to a compact view so you never need --no-observe.",
    ),
    observe_meta: str | None = typer.Option(
        None,
        "--observe-meta",
        metavar="PRESET|KEYS|all",
        help="`meta` keys kept in an action's post-action observation: 'changed' (default), "
        "'all', or a comma-separated list. Independent of --observe-fields: asking for every "
        "column is not asking for every hint. Research tasks, deeplink suggestions and capture "
        "hints are not in 'changed' — run `analyze` when you want them.",
    ),
    until: str | None = typer.Option(
        None,
        "--until",
        metavar="PREDICATE",
        help="After the action, wait until this holds before observing "
        "(`rid:resultsPanel`, `text:Results,!text:Loading`). At least one term must be positive; "
        "standalone wait-and-analyze may use an absence-only predicate. Escape a literal "
        "comma as `\\,`. Sets await_outcome.",
    ),
    answers: list[str] | None = typer.Option(
        None,
        "--answers",
        metavar='TASK_ID="value"',
        help="Answer a map question `meta.ask` raised on an earlier call, e.g. "
        '--answers research_23cf9="Dev Tools". Repeatable. Applies before the command runs.',
    ),
    phase_done: list[str] | None = typer.Option(
        None,
        "--phase-done",
        metavar='PHASE_ID="evidence"',
        help=(
            "Acknowledge the current goal phase using evidence from the previous result while "
            "running this next command; repeatable and adds no extra device call."
        ),
    ),
    expect_error: str | None = typer.Option(
        None,
        "--expect-error",
        metavar="CODE",
        help=(
            "Declare the exact machine-readable error code this invocation intentionally "
            "probes; session review counts it as expected only when it matches."
        ),
    ),
    until_timeout: int = typer.Option(
        30000, "--until-timeout", metavar="MS", help="Give up on --until after this long."
    ),
    until_poll: int = typer.Option(
        500, "--until-poll", metavar="MS", help="How often --until re-checks."
    ),
    owner: str | None = typer.Option(
        None,
        "--owner",
        metavar="AGENT",
        help="Agent identity for the device lease (else $AUA_OWNER, else derived).",
    ),
    needs: str | None = typer.Option(
        None,
        "--needs",
        metavar="root,play,proxy,medium-phone",
        help="Capabilities the device must have; refuses rather than handing back a device "
        "that cannot do them.",
    ),
    no_lease: bool = typer.Option(
        False, "--no-lease", help="Skip device leasing entirely (single-agent / scripts)."
    ),
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Print version and exit.",
    ),
) -> None:
    """Parse global options, configure stderr logging, stash opts on the context."""
    level = _LOG_LEVELS.get((log_level or "warn").lower(), logging.WARNING)
    logging.basicConfig(
        level=level,
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
        force=True,
    )
    if format is not None and format not in {f.value for f in OutputFormat}:
        # Surface as a usage error (exit 2) before any command runs.
        err = UsageError(
            f"invalid --format '{format}'",
            hint="Choose one of: json, pretty, compact, tsv, delta, msgpack.",
        )
        emit_error(err)
        raise typer.Exit(int(err.exit_code))
    ctx.obj = GlobalOpts(
        platform=platform,
        serial=serial,
        config=config,
        format=format,
        profile=profile,
        timeout=timeout,
        log_level=log_level,
        no_cache=no_cache,
        no_app_logs=no_app_logs,
        app_log_levels=app_log_levels,
        with_image=with_image,
        observe_fields=observe_fields,
        observe_meta=observe_meta,
        answers=tuple(answers or ()),
        phases_done=tuple(phase_done or ()),
        expect_error=expect_error,
        until=until,
        until_timeout=until_timeout,
        until_poll=until_poll,
        explicit_wait_flags=frozenset(
            flag
            for name, flag in (("until_timeout", "--until-timeout"), ("until_poll", "--until-poll"))
            if getattr(ctx.get_parameter_source(name), "name", None) == "COMMANDLINE"
        ),
        owner=owner,
        needs=needs,
        no_lease=no_lease,
    )


# --------------------------------------------------------------------------- perception


@app.command()
def ask(
    ctx: typer.Context,
    question: str = typer.Argument(
        ..., help="Question for the configured vision model about the current screen."
    ),
) -> None:
    """Ask about the current screenshot fused with AuA's element graph."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "ask_screen", question=question), fmt)

    _run(ctx, go)


@app.command(cls=AnnotateCommand)
def analyze(
    ctx: typer.Context,
    source: str = typer.Option(
        "auto", "--source", help="auto|hierarchy|vision (force perception path)."
    ),
    with_ocr: bool | None = typer.Option(
        None, "--with-ocr/--no-ocr", help="Include OCR text boxes."
    ),
    annotate: str | None = typer.Option(
        None,
        "--annotate",
        metavar="[PATH]",
        help="Also write an annotated screenshot; bare flag uses a default path.",
        show_default=False,
    ),
    query: str | None = typer.Option(
        None, "--query", help="Return the single best-matching element."
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
    deep: bool = typer.Option(False, "--deep", help="Raise the escalation ceiling for this call."),
    cheap: bool = typer.Option(
        False, "--cheap", help="Lower the escalation ceiling for this call."
    ),
    strategy: str | None = typer.Option(
        None,
        "--strategy",
        help="Pin a tier: text|selector|hierarchy|vision|grounding|auto.",
    ),
    no_cache: bool = typer.Option(
        False, "--no-cache", help="Bypass / do not write the analyze cache."
    ),
    fields: str | None = typer.Option(
        None,
        "--fields",
        metavar="CSV",
        help="Project elements to these keys: id,text,rid,desc,bounds,center,type,"
        "clickable,enabled,checked,selected,scrollable,long_clickable,password.",
    ),
    nonempty: bool = typer.Option(
        False, "--nonempty", help="Drop elements with no text, resource_id or content_desc."
    ),
    no_system: bool = typer.Option(
        False, "--no-system", help="Drop status-bar / system chrome (systemui ids, battery…)."
    ),
    no_ime: bool = typer.Option(
        False, "--no-ime", help="Drop soft-keyboard (IME) chrome so chat trees stay readable."
    ),
    no_wrappers: bool = typer.Option(
        False,
        "--no-wrappers",
        help="Drop pure layout containers (id'd but unlabeled, inert, wrapping something). "
        "Leaves and addressable containers stay.",
    ),
    show_all: bool = typer.Option(
        False, "--all", help="Keep every element (undoes tsv's implicit --nonempty --no-system)."
    ),
    where_text: list[str] | None = typer.Option(
        None, "--where-text", metavar="SUBSTR", help="Keep elements whose text contains this."
    ),
    where_rid: list[str] | None = typer.Option(
        None, "--where-rid", metavar="SUBSTR", help="Keep elements whose resource_id contains this."
    ),
    clickable: bool = typer.Option(False, "--clickable", help="Keep only clickable elements."),
    region: list[str] | None = typer.Option(
        None,
        "--region",
        metavar="x1,y1,x2,y2",
        help="Keep elements intersecting this box (e.g. 0,0,1080,300 = the header).",
    ),
    limit: int | None = typer.Option(None, "--limit", help="Keep at most N elements."),
    meta: str | None = typer.Option(
        None, "--meta", metavar="CSV", help="Return only these meta keys."
    ),
    no_meta: bool = typer.Option(False, "--no-meta", help="Omit meta entirely."),
) -> None:
    """Emit Set-of-Marks JSON (§8) for the current screen."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        view = Projection.parse(
            fmt=fmt,
            fields=fields,
            nonempty=nonempty,
            no_system=no_system,
            no_ime=no_ime,
            no_wrappers=no_wrappers,
            show_all=show_all,
            where_text=where_text,
            where_rid=where_rid,
            clickable=clickable,
            region=region,
            limit=limit,
            meta=meta,
            no_meta=no_meta,
        )
        from . import companions

        companions.warm_once()
        nc = no_cache or _opts(ctx).no_cache
        result = _route(
            engine,
            "analyze",
            source=source,
            with_ocr=with_ocr,
            query=query,
            annotate=_annotate_arg(annotate),
            with_image=_annotate_arg(with_image),
            strategy=strategy,
            cheap=cheap,
            deep=deep,
            no_cache=nc,
        )
        _warn_if_redundant_analyze(
            engine,
            {
                "cmd": "analyze",
                "source": source,
                "query": query,
                "with_ocr": with_ocr,
                "fields": fields,
            },
        )
        _emit_analyze(result, fmt, view)

    _run(ctx, go)


@app.command()
def screenshot(
    ctx: typer.Context,
    path: str | None = typer.Argument(None, help="Output PNG path (default under run dir)."),
    out: str | None = typer.Option(None, "--out", "-o", help="Output PNG path (same as the arg)."),
    annotate: bool = typer.Option(False, "--annotate", help="Overlay Set-of-Marks numbers."),
    region: str | None = typer.Option(
        None,
        "--region",
        metavar="x1,y1,x2,y2",
        help="Crop to this box before saving (e.g. 0,0,1080,300 = the header).",
    ),
    scale: float | None = typer.Option(
        None, "--scale", help="Downscale by this factor (0.5 = half width)."
    ),
    max_width: int | None = typer.Option(
        None, "--max-width", help="Downscale so the width is at most this many pixels."
    ),
) -> None:
    """Save a screenshot (PNG); crop/downscale it, or ``--annotate`` the last analyze marks.

    ``--region``/``--scale``/``--max-width`` exist to keep an agent's context cheap: reading
    a 1080x2400 PNG to check one header icon costs an order of magnitude more image tokens
    than reading the strip it lives in. The written path is the last line of output.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        def emit_captured(captured: Any) -> None:
            journal_context = _take_cli_journal(captured)
            ok = captured.get("ok") if isinstance(captured, dict) else captured.ok
            action = captured.get("action") if isinstance(captured, dict) else captured.action
            detail = captured.get("detail") if isinstance(captured, dict) else captured.detail
            # Routing decoration belongs to the daemon/session journal, but screenshot's public
            # response has always been the three-field ActionResult. Rebuild that response so
            # fixing the transport does not silently change the CLI contract.
            emitted = ActionResult(
                ok=bool(ok),
                action=str(action or "screenshot"),
                detail=str(detail) if detail is not None else None,
            )
            _emit(emitted, fmt, _journal_context=journal_context)

        target = out or path
        narrowed = region is not None or scale is not None or max_width is not None
        if not narrowed:
            emit_captured(_route(engine, "screenshot", path=target, annotate=annotate))
            return
        if annotate:
            raise UsageError(
                "--annotate cannot be combined with --region/--scale/--max-width",
                hint="Marks are placed in full-screen coordinates; crop a plain screenshot.",
            )
        from . import imaging
        from .providers.base import ScreenImage

        box = imaging.parse_region(region) if region else None
        captured = _route(engine, "screenshot", path=target, annotate=False)
        captured_path = (
            captured.get("detail")
            if isinstance(captured, dict)
            else getattr(captured, "detail", None)
        )
        if not isinstance(captured_path, str) or not captured_path:
            raise DeviceError("screenshot did not return a readable output path")
        raw = Path(captured_path).read_bytes()
        view = imaging.crop_and_scale(
            ScreenImage(raw, path=captured_path),
            region=box,
            scale=scale,
            max_width=max_width,
        )
        view.save(captured_path)
        emit_captured(captured)

    _run(ctx, go)


@app.command()
def inspect(
    ctx: typer.Context,
    element_id: str = typer.Argument(..., metavar="ID", help="Published element id from the last analyze (legacy integers also accepted)."),
) -> None:
    """Print full attributes for one element from the last analyze."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        target = int(element_id) if element_id.isdecimal() else element_id
        _emit(_route(engine, "inspect", element_id=target), fmt)

    _run(ctx, go)


# --------------------------------------------------------------------------- quick check


@app.command()
def has(
    ctx: typer.Context,
    text: str | None = typer.Argument(None, help="Text to look for on screen."),
    match: str = typer.Option("contains", "--match", help="exact|contains|regex."),
    ignore_case: bool = typer.Option(False, "--ignore-case", help="Case-insensitive match."),
    ocr_fallback: bool = typer.Option(
        True,
        "--ocr-fallback/--no-ocr-fallback",
        help="OCR the screenshot on a hierarchy miss.",
    ),
    source: str = typer.Option("auto", "--source", help="hierarchy|vision|auto."),
    timeout: int = typer.Option(
        0, "--timeout", "--timeout-ms", help="Poll until present or timeout ms (0 = instant)."
    ),
    by: str = typer.Option(
        "text", "--by", help="Match by: text (default) | id (resource-id) | desc."
    ),
    rid: str | None = _SEL_RID,
    text_sel: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
) -> None:
    """Is this on screen right now? Exit 0 if present, 1 if not.

    ``--by id`` checks a resource-id (a bare tail works) — verifies containers the element
    list prunes, i.e. Maestro-style ``assertVisible: id:``.

    Takes the same one-shot selectors as the action commands, so a check reads like the act
    it guards: `aua has --rid buttonSettings` then `aua tap-and-analyze --rid buttonSettings`.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        target, target_by = _has_target(text, by=by, rid=rid, text_sel=text_sel, desc=desc)
        result = _route(
            engine,
            "has",
            text=target,
            match=match,
            ignore_case=ignore_case,
            ocr_fallback=ocr_fallback,
            source=source,
            timeout_ms=timeout,
            by=target_by,
        )
        _emit(result, fmt)
        found = result.get("found") if isinstance(result, dict) else getattr(result, "found", False)
        if not found:
            raise typer.Exit(1)

    _run(ctx, go)


# --------------------------------------------------------------------------- actions


@app.command(name="click-and-analyze", cls=AnalyzeCommand)
@app.command(name="tap-and-analyze", cls=AnalyzeCommand)
def tap(
    ctx: typer.Context,
    ident: str | None = typer.Argument(
        None, metavar="[ID]", help="Element id from the last analyze (or the selector value)."
    ),
    id_opt: int | None = typer.Option(
        None,
        "--id",
        min=0,
        help="Element id from the last analyze; accepted as an explicit alias for positional ID.",
    ),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    key: str | None = _SEL_KEY,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    point: str | None = typer.Option(
        None,
        "--point",
        metavar="X,Y",
        help="Tap this exact coordinate instead of an element (for a canvas or cell-less grid).",
    ),
    mouse: bool = typer.Option(
        False,
        "--mouse",
        help="Mac apps: click the button as a mouse would, for one that ignores a normal tap.",
    ),
    observe: bool = typer.Option(
        True,
        "--observe/--no-observe",
        help="Also return the screen after the tap (skips a follow-up analyze).",
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
) -> None:
    """Tap an element — by id from the last analyze, or by a one-shot selector.

    `aua tap-and-analyze 9` (or `--id 9`) · `aua tap-and-analyze --rid notificationsButton` · `aua tap-and-analyze --text "Create an app"` ·
    `aua tap-and-analyze --by id homeTabBROWSE`. A selector resolves on the live screen in this one
    call; matching nothing exits 6 and matching several exits 7 with the candidates — it
    never silently taps nothing.

    `aua tap-and-analyze --point 412,733` addresses a coordinate directly, for a canvas or a grid whose
    cells publish no node of their own. It is recorded like any other action, so a journey
    across such a surface can still be captured as a flow.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        effective_ident = ident
        if id_opt is not None:
            if ident is not None or rid or text or desc or by:
                raise UsageError(
                    "--id is one complete target; do not combine it with another selector",
                    hint="Use either `tap-and-analyze --id 4` or one --rid/--text/--desc target.",
                )
            effective_ident = str(id_opt)
        if point is not None:
            if effective_ident or rid or text or desc or key or by or index is not None or first:
                raise UsageError(
                    "--point taps a coordinate, so it cannot be combined with a selector",
                    hint="drop the selector, or drop --point and address the element",
                )
            if mouse:
                raise UsageError("--mouse needs a button's id or selector, not --point")
            xy = _parse_point(point)
            if xy is None:
                raise UsageError(
                    f"--point wants two non-negative numbers like 412,733 — got {point!r}"
                )
            _emit(
                _route(
                    engine,
                    "tap_point",
                    x=xy[0],
                    y=xy[1],
                    observe=observe,
                    with_image=_annotate_arg(with_image),
                    **({"_await_arrival": True} if _UNTIL is not None else {}),
                ),
                fmt,
            )
            return
        selector = _selector(
            ident=effective_ident,
            by=by,
            rid=rid,
            text=text,
            desc=desc,
            key=key,
            index=index,
            first=first,
        )
        _emit(
            _route(
                engine,
                "tap",
                element_id=_require_target("tap", effective_ident, selector),
                selector=selector,
                observe=observe,
                with_image=_annotate_arg(with_image),
                **({"mouse": True} if mouse else {}),
                **({"_await_arrival": True} if _UNTIL is not None else {}),
            ),
            fmt,
        )

    _run(ctx, go)


@app.command(name="pick-file", cls=AnalyzeCommand)
@app.command(name="upload-and-analyze", cls=AnalyzeCommand)
def upload_cmd(
    ctx: typer.Context,
    files: list[str] | None = typer.Argument(None, metavar="[FILE]...", help="Absolute paths of local files."),
    id_opt: str | None = typer.Option(
        None, "--id", help="Published id of the file field or of the button that asks for a file."
    ),
    rid: str | None = typer.Option(
        None, "--rid", help="Resource/test id. Also finds a hidden file input by id or name."
    ),
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    point: str | None = typer.Option(None, "--point", metavar="X,Y", help="The control at this coordinate."),
    clear: bool = typer.Option(False, "--clear", help="Clear the current selection instead."),
    observe: bool = typer.Option(True, "--observe/--no-observe", help="Return the resulting screen."),
    with_image: str | None = typer.Option(None, "--with-image", metavar="[PATH]", show_default=False),
) -> None:
    """Give a page local files with no native dialog, or pick them in a Mac app's open file window.

    `aua upload-and-analyze --text "Add photo" /abs/a.png /abs/b.mp4` clicks that button once and
    answers its file request. A file input, its label or a hidden input (`--rid`) is set directly.
    With no target, the page must hold exactly one file input. The app may upload at once, so
    check its own receipt or preview, for example with `--until text:Uploaded`.

    With `--platform macos`, press the app's Open button first, then run
    `aua --platform macos pick-file /abs/a.png`. Open is pressed only for exactly these files.
    """
    def go(engine: Engine, fmt: OutputFormat) -> None:
        if clear == bool(files):
            raise UsageError("upload-and-analyze needs either file paths or --clear")
        if sum(value is not None for value in (id_opt, rid, text, desc, point)) > 1:
            raise UsageError("name one target: --id, --rid, --text, --desc or --point")
        xy = _parse_point(point) if point is not None else None
        if point is not None and xy is None:
            raise UsageError(f"--point wants two non-negative numbers like 412,733 — got {point!r}")
        named = any(value is not None for value in (id_opt, rid, text, desc))
        selector = _selector(
            ident=id_opt, rid=rid, text=text, desc=desc, index=index, first=first,
        ) if named else None
        _emit(_route(
            engine, "set_files", element_id=_element_id(id_opt, selector) if named else None,
            selector=selector, files=files or [], point=xy, observe=observe,
            with_image=_annotate_arg(with_image),
            **({"_await_arrival": True} if _UNTIL is not None else {}),
        ), fmt)
    _run(ctx, go)


@app.command(name="save-as", cls=AnalyzeCommand)
def save_as_cmd(
    ctx: typer.Context,
    path: str = typer.Argument(..., metavar="PATH", help="Full path of the file to write."),
    allow_destructive: bool = typer.Option(
        False, "--allow-destructive", help="Permit replacing a file that is there already."
    ),
    observe: bool = typer.Option(True, "--observe/--no-observe", help="Return the resulting screen."),
    with_image: str | None = typer.Option(None, "--with-image", metavar="[PATH]", show_default=False),
) -> None:
    """Save under an exact path in a Mac app's open Save window, and check the file on disk.

    Run the app's own command first, for example `menu-and-analyze "File > Save As"`.
    """
    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(
            engine, "save_as", path=os.path.expanduser(path), allow_destructive=allow_destructive,
            observe=observe, with_image=_annotate_arg(with_image),
            **({"_await_arrival": True} if _UNTIL is not None else {}),
        ), fmt)
    _run(ctx, go)


@app.command(name="select-option")
def select_option_cmd(
    ctx: typer.Context,
    ident: str | None = typer.Argument(None, metavar="[ID]", help="Observed native choice control."),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    key: str | None = _SEL_KEY,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    value: str | None = typer.Option(None, "--value", help="Exact option value; empty is valid."),
    label: str | None = typer.Option(None, "--label", help="Exact option label instead of value."),
    observe: bool = typer.Option(True, "--observe/--no-observe", help="Return the post-selection screen."),
    with_image: str | None = typer.Option(None, "--with-image", metavar="[PATH]", show_default=False),
) -> None:
    """Select a native single-choice control by stable id or selector, with frontend events."""
    def go(engine: Engine, fmt: OutputFormat) -> None:
        selector = _selector(ident=ident, by=by, rid=rid, text=text, desc=desc, key=key, index=index, first=first)
        _emit(_route(engine, "select_option", element_id=_require_target("select-option", ident, selector),
                     selector=selector, value=value, label=label, observe=observe,
                     with_image=_annotate_arg(with_image),
                     **({"_await_arrival": True} if _UNTIL is not None else {})), fmt)
    _run(ctx, go)


@app.command(name="await-and-analyze", cls=AnalyzeCommand)
def await_cmd(
    ctx: typer.Context,
    predicate: str = typer.Argument(
        ...,
        metavar="PREDICATE",
        help="Comma-separated terms, all of which must hold: `text:Done`, `rid:resultCard`, "
        "`desc:Play`; prefix a term with `!` to require absence.",
    ),
    timeout: int = typer.Option(60000, "--timeout-ms", help="Give up after this long."),
    poll: int = typer.Option(500, "--poll-ms", help="How often to re-check the predicate."),
    match: str = typer.Option("contains", "--match", help="exact|contains|regex."),
    ignore_case: bool = typer.Option(False, "--ignore-case", help="Case-insensitive match."),
    observe: bool = typer.Option(
        False, "--observe/--no-observe", help="Also return the screen when the wait ends."
    ),
    no_meta: bool = typer.Option(
        False,
        "--no-meta",
        help="Omit meta from the returned observation (same meaning as analyze).",
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Save the returned frame; a bare flag uses a timestamped path. No extra capture.",
        show_default=False,
    ),
) -> None:
    """Wait for a condition, distinguishing success, navigation, and timeout.

    `await_outcome` is `satisfied`, `screen-changed` (the foreground activity moved while
    waiting — the surface is gone, so more waiting cannot help) or `timeout`. That distinction
    is the point: a coordinator twice had to ask a lane "is that a hang or a slow backend?"
    because nothing in the output could tell them apart. Per-term results come back either way,
    so "spinner gone but results absent" reads differently from "spinner still spinning".

        aua await-and-analyze 'rid:resultCard,!text:Generating' --timeout-ms 240000

    Deliberately not network idle: this app never is (analytics post continuously, chat
    streams), so idleness would be a flaky proxy for readiness.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _set_no_meta_observation_view(fmt, no_meta)
        result = _route(
            engine,
            "await_predicate",
            predicate=predicate,
            timeout_ms=timeout,
            poll_ms=poll,
            match=match,
            ignore_case=ignore_case,
            observe=observe,
            with_image=_annotate_arg(with_image),
        )
        _emit(result, fmt)
        # A wait that did not get what it was told to wait for must not exit 0.
        _exit_unless_ok(
            result,
            ExitCode.NOT_FOUND,
            code="await_unsatisfied",
            hint="`await_outcome` says which: `screen-changed` means the surface moved on, "
            "`timeout` means it never arrived.",
        )

    _run(ctx, go)


@app.command(name="target")
def target_cmd(
    ctx: typer.Context,
    ident: str | None = typer.Argument(
        None, metavar="[VALUE]", help="Selector value; pair with --by, or use --rid/--text/--desc."
    ),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    key: str | None = _SEL_KEY,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
) -> None:
    """What does this label actually address? Reads the screen; touches nothing.

    A visible title is often *not* the node that acts. A design-system tile puts the click on
    an inner Box and renders the caption outside those bounds, so the caption reports
    `clickable:false` and its `enabled` describes a caption rather than a control — the same
    pair of values whether the real control is enabled or disabled. A lane read that as a
    broken product and filed a critical failure against a working one.

    Prints the node named, the node that acts, their relation, the state that belongs to the
    control, and the point a tap would use.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        selector = _selector(
            ident=ident, by=by, rid=rid, text=text, desc=desc, key=key, index=index, first=first
        )
        if not selector:
            raise UsageError(
                "target needs a selector",
                hint="`aua target --text 'Beat Painter'` or `aua target --by id tileHit`",
            )
        _emit(
            _route(
                engine,
                "target_report",
                rid=selector.get("rid"),
                text=selector.get("text"),
                desc=selector.get("desc"),
                index=selector.get("index"),
                first=bool(selector.get("first")),
            ),
            fmt,
        )

    _run(ctx, go)


@app.command(name="long-press-and-analyze", cls=AnalyzeCommand)
def long_press(
    ctx: typer.Context,
    ident: str | None = typer.Argument(
        None, metavar="[ID]", help="Element id to long-press (or the selector value)."
    ),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    key: str | None = _SEL_KEY,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    ms: int = typer.Option(600, "--ms", help="Press duration in milliseconds."),
    observe: bool = typer.Option(
        True, "--observe/--no-observe", help="Also return the post-action screen."
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
) -> None:
    """Long-press an element (id or selector, same as ``tap``)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        selector = _selector(
            ident=ident, by=by, rid=rid, text=text, desc=desc, key=key, index=index, first=first
        )
        _emit(
            _route(
                engine,
                "long_press",
                element_id=_element_id(ident, selector),
                selector=selector,
                ms=ms,
                observe=observe,
                with_image=_annotate_arg(with_image),
            ),
            fmt,
        )

    _run(ctx, go)


@app.command(name="drag-and-analyze", cls=AnalyzeCommand)
def drag(
    ctx: typer.Context,
    ident: str | None = typer.Argument(
        None, metavar="[ID]", help="Element id to start the drag on (or the selector value)."
    ),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    key: str | None = _SEL_KEY,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    to: str | None = typer.Option(None, "--to", help="Element id to end the drag on."),
    to_rid: str | None = typer.Option(None, "--to-rid", help="End on this resource-id."),
    to_text: str | None = typer.Option(None, "--to-text", help="End on this label."),
    to_desc: str | None = typer.Option(None, "--to-desc", help="End on this content-desc."),
    from_coords: tuple[int, int] | None = typer.Option(
        None, "--from-coords", help="Start at this x y instead of an element."
    ),
    to_coords: tuple[int, int] | None = typer.Option(
        None, "--to-coords", help="End at this x y instead of an element."
    ),
    coords: tuple[int, int, int, int] | None = typer.Option(
        None, "--coords", help="Explicit x1 y1 x2 y2 (start and end)."
    ),
    duration_ms: int = typer.Option(
        500, "--duration-ms", help="Time to move from start to end, in milliseconds."
    ),
    hold_ms: int = typer.Option(
        0, "--hold-ms", help="Hold still at the start before moving (long-press drag)."
    ),
    observe: bool = typer.Option(
        True, "--observe/--no-observe", help="Also return the post-drag screen."
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
) -> None:
    """Press, move smoothly and release: games, sliders, pull-to-aim, drag-and-drop, reordering.

    `aua drag-and-analyze --coords 200 600 200 300` · `aua drag-and-analyze --rid handle --to-rid slot`.
    Use ``swipe-and-analyze``/``scroll-and-analyze`` to move content; a drag moves a pointer the
    app tracks. ``--hold-ms`` holds still before moving (iOS simulators cannot hold).
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        selector = _selector(
            ident=ident, by=by, rid=rid, text=text, desc=desc, key=key, index=index, first=first
        )
        to_selector = _selector(ident=to, rid=to_rid, text=to_text, desc=to_desc)
        _emit(
            _route(
                engine,
                "drag",
                element_id=_element_id(ident, selector),
                selector=selector,
                to_id=_element_id(to, to_selector),
                to_selector=to_selector,
                from_coords=from_coords,
                to_coords=to_coords,
                coords=coords,
                duration_ms=duration_ms,
                hold_ms=hold_ms,
                observe=observe,
                with_image=_annotate_arg(with_image),
            ),
            fmt,
        )

    _run(ctx, go)


@app.command(name="double-tap-and-analyze", cls=AnalyzeCommand)
def double_tap(
    ctx: typer.Context,
    ident: str | None = typer.Argument(
        None, metavar="[ID]", help="Element id to double-tap (or the selector value)."
    ),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    key: str | None = _SEL_KEY,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    observe: bool = typer.Option(
        True, "--observe/--no-observe", help="Also return the post-action screen."
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
) -> None:
    """Double-tap an element (id or selector, same as ``tap``)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        selector = _selector(
            ident=ident, by=by, rid=rid, text=text, desc=desc, key=key, index=index, first=first
        )
        _emit(
            _route(
                engine,
                "double_tap",
                element_id=_element_id(ident, selector),
                selector=selector,
                observe=observe,
                with_image=_annotate_arg(with_image),
            ),
            fmt,
        )

    _run(ctx, go)


@app.command(name="input-and-analyze", cls=AnalyzeCommand)
def input_cmd(
    ctx: typer.Context,
    first_arg: str | None = typer.Argument(
        None, metavar="[ID] TEXT", help="Element id then text — or just the text with --rid/--by."
    ),
    second_arg: str | None = typer.Argument(None, metavar="", help="", show_default=False),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    desc: str | None = _SEL_DESC,
    key: str | None = _SEL_KEY,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    # Accepted only to answer it properly: `--text` is a selector on every other command, so
    # click's nearest-name hint here was "--index", which sends people further from the fix.
    text_opt: str | None = typer.Option(None, "--text", hidden=True),
    submit: bool = typer.Option(False, "--submit", help="Send the IME action after typing."),
    send: str | None = typer.Option(
        None,
        "--send",
        metavar="STABLE_ID",
        help=(
            "After typing, tap this explicit semantic app send control in the same call; "
            "unlike --submit, this does not rely on the IME action."
        ),
    ),
    observe: bool = typer.Option(
        True,
        "--observe/--no-observe",
        help="Also return the screen after typing (skips a follow-up analyze).",
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
) -> None:
    """Focus an element and type text (fast path built-in); ``--submit`` sends the IME action.

    Prefers accessibility ``set_text``, then clipboard paste (clipboard restored), then IME
    keys — no need for a manual ``clipboard set`` + ``paste`` workaround.

    `aua input-and-analyze 9 "hello"` · `aua input-and-analyze --rid promptField "hello" --submit` ·
    `aua input-and-analyze --by id promptField "hello"`. With ``--rid``/``--desc`` the single positional
    is the text; with ``--by`` (or a plain id) the first positional addresses the field and
    the second is the text. ``--text`` is not a selector here — it would read as the value.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        if submit and send:
            raise UsageError(
                "pass either --submit or --send, not both",
                hint="Use --submit for the IME action or --send rid:<send-control> for the app control.",
            )
        if text_opt is not None:
            raise UsageError(
                "input-and-analyze takes the text to type positionally, not with --text",
                hint=f'e.g. `aua input-and-analyze --rid <resourceId> "{text_opt}"`; on other '
                "commands --text selects an element by its label, so input cannot reuse it",
            )
        selector = _selector(
            ident=first_arg, by=by, rid=rid, desc=desc, key=key, index=index, first=first
        )
        # --rid/--desc address the field, so the lone positional is the text to type; --by and
        # a bare published id consume the first positional as the selector value.
        # `--by` consumes the first positional as the selector *value*, so it groups with a
        # bare positional, not with the flags that leave the positional as the text.
        selector_from_flag = any(v is not None for v in (rid, desc, key))
        typed = _input_text_argument(
            first_arg, second_arg, selector=selector, from_flag=selector_from_flag
        )
        if selector is not None and selector_from_flag and by is None and second_arg is not None:
            raise UsageError(
                "with --rid/--desc, pass only the text to type",
                hint='e.g. `aua input-and-analyze --rid promptField "hello"`',
            )
        if typed is None and first_arg is not None:
            # The caller DID pass text; it was consumed as the target. "needs the text to type"
            # reads as false from their side, so name what actually happened to their argument.
            raise UsageError(
                f'"{first_arg}" was read as the element to type INTO, not the text to type — '
                "without --rid/--desc the first positional addresses the field",
                hint=f'`aua input-and-analyze --rid <resourceId> "{first_arg}"` addresses the '
                f'field by resource-id, or `aua input-and-analyze <id> "{first_arg}"` gives both.',
            )
        if typed is None:
            raise UsageError(
                "input-and-analyze needs the text to type",
                hint='e.g. `aua input-and-analyze 9 "hello"` or '
                '`aua input-and-analyze --rid promptField "hello"`',
            )
        _emit(
            _route(
                engine,
                "input_text",
                element_id=_element_id(first_arg, selector),
                selector=selector,
                text=typed,
                submit=submit,
                send_key=send,
                observe=observe,
                with_image=_annotate_arg(with_image),
                **({"_await_arrival": True} if _UNTIL is not None else {}),
            ),
            fmt,
        )

    _run(ctx, go)


@app.command(name="clear-and-analyze", cls=AnalyzeCommand)
def clear(
    ctx: typer.Context,
    ident: str | None = typer.Argument(
        None, metavar="[ID]", help="Element id to clear (or the selector value)."
    ),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    key: str | None = _SEL_KEY,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    observe: bool = typer.Option(
        True, "--observe/--no-observe", help="Also return the post-action screen."
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
) -> None:
    """Clear the text of an element (id or selector, same as ``tap``)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        selector = _selector(
            ident=ident, by=by, rid=rid, text=text, desc=desc, key=key, index=index, first=first
        )
        _emit(
            _route(
                engine,
                "clear",
                element_id=_element_id(ident, selector),
                selector=selector,
                observe=observe,
                with_image=_annotate_arg(with_image),
            ),
            fmt,
        )

    _run(ctx, go)


def _scroll_anchor(ident: str | None, rid: str | None) -> dict[str, Any]:
    """Accept the same published ids as taps, never silently ignore a supplied anchor."""
    if ident is not None and rid is not None:
        raise UsageError("choose one scroll anchor, either an element id or a resource-id")
    if any(value is not None and not value.strip() for value in (ident, rid)):
        raise UsageError("a scroll anchor must be nonempty")
    selector = _selector(ident=ident, rid=rid)
    return {"from_id": _element_id(ident, selector), "selector": selector}


@app.command(name="swipe-and-analyze", cls=AnalyzeCommand)
def swipe(
    ctx: typer.Context,
    direction_arg: str | None = typer.Argument(
        None, metavar="[DIRECTION]", help="up|down|left|right (or use --direction / --coords)."
    ),
    direction_opt: str | None = typer.Option(
        None, "--direction", "-d", help="Same as the positional direction."
    ),
    from_id: str | None = typer.Option(None, "--from", help="Anchor at a returned element id."),
    from_rid: str | None = typer.Option(
        None, "--from-rid", help="Anchor the swipe at this resource-id (no analyze needed)."
    ),
    percent: int = typer.Option(
        70, "--percent", help="Swipe distance as a % of the scrolled container."
    ),
    coords: tuple[int, int, int, int] | None = typer.Option(
        None,
        "--coords",
        help="Explicit x1 y1 x2 y2 (overrides direction).",
    ),
    observe: bool = typer.Option(
        True, "--observe/--no-observe", help="Also return the post-swipe screen."
    ),
    verify: bool = typer.Option(
        False,
        "--verify/--no-verify",
        help="Also probe whether the list moved (slower; default is cheap browse swipe).",
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
) -> None:
    """Swipe in a direction, from an element, or by explicit coordinates.

    `aua swipe-and-analyze up` · `aua swipe-and-analyze --direction up` · `aua swipe-and-analyze --from-rid notificationList up`.
    No anchor needed: the gesture is aimed at the scrollable container on screen rather than
    the middle of the display, and ``detail`` reports ``moved``/``no-change`` so a swipe that
    did nothing cannot look like a swipe that worked. For list scrolling prefer
    ``aua scroll-and-analyze``, which turns that verdict into an exit code.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        coord_tuple = tuple(coords) if coords is not None else None
        _emit(
            _route(
                engine,
                "swipe",
                direction=direction_arg or direction_opt,
                **_scroll_anchor(from_id, from_rid),
                percent=percent,
                coords=coord_tuple,
                observe=observe,
                verify=verify,
                with_image=_annotate_arg(with_image),
            ),
            fmt,
        )

    _run(ctx, go)


@app.command(name="scroll-and-analyze", cls=AnalyzeCommand)
def scroll(
    ctx: typer.Context,
    direction_arg: str | None = typer.Argument(
        None, metavar="[DIRECTION]",
        help="page-down (default) or page-up. Legacy up/down/left/right follow the finger."
    ),
    direction_opt: str | None = typer.Option(
        None, "--direction", "-d", help="Same as the positional direction."
    ),
    pages: int = typer.Option(1, "--pages", help="Scroll this many screenfuls."),
    to_end: bool = typer.Option(False, "--to-end", help="Scroll until nothing moves any more."),
    to_start: bool = typer.Option(False, "--to-start", help="Scroll back to the top/start."),
    from_id: str | None = typer.Option(
        None, "--from", help="Scroll the panel containing this element id (el:… or ordinal)."
    ),
    in_rid: str | None = typer.Option(
        None, "--in-rid", help="Scroll the container at this resource-id."
    ),
    percent: int = typer.Option(70, "--percent", help="Travel per step as a % of the container."),
    max_steps: int = typer.Option(25, "--max-steps", help="Safety cap for --to-end/--to-start."),
    observe: bool = typer.Option(
        True, "--observe/--no-observe", help="Also return the screen after scrolling."
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
) -> None:
    """Scroll a container and say what happened — verified, with a real exit code.

    `aua scroll-and-analyze page-down --from <id>` · `aua scroll-and-analyze --pages 3` · `aua scroll-and-analyze --to-end` · `aua scroll-and-analyze --to-start`.
    ``detail`` starts with the outcome: ``moved`` · ``reached-end`` · ``already-at-end``.
    A scroll that moved nothing exits 6 (except with ``--to-end/--to-start``, where already
    being at the end is success), so "nothing left to scroll" is never confused with
    "my swipe missed the list".
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = _route(
            engine,
            "scroll",
            direction=direction_arg or direction_opt,
            pages=pages,
            to_end=to_end,
            to_start=to_start,
            **_scroll_anchor(from_id, in_rid),
            percent=percent,
            max_steps=max_steps,
            observe=observe,
            with_image=_annotate_arg(with_image),
            **({"_await_arrival": True} if _UNTIL is not None else {}),
        )
        _emit(result, fmt)
        _exit_unless_ok(
            result,
            ExitCode.NOT_FOUND,
            code="scroll_no_movement",
            hint="`already-at-end` means there is nothing more in that direction; "
            "`scrollable=false` means no scrollable container was found on this screen. "
            "Directions follow the finger, as on a phone: `up` shows what is further down.",
        )

    _run(ctx, go)


@app.command(name="read-list")
def read_list(
    ctx: typer.Context,
    direction_arg: str | None = typer.Argument(
        None, metavar="[DIRECTION]", help="page-up for earlier rows (default) or page-down."
    ),
    pages: int = typer.Option(
        0, "--pages", min=0, help="Also scroll this many screenfuls and join their rows."
    ),
    from_id: str | None = typer.Option(
        None, "--from", help="Read the list with this element id, or the one around it (el:…)."
    ),
    in_rid: str | None = typer.Option(
        None, "--in-rid", help="Read the list at this resource-id."
    ),
) -> None:
    """Read the text of a long list without OCR and without repeats (Mac apps).

    `aua read-list` · `aua read-list --from <id> --pages 10` · `aua read-list page-down --pages 3`.
    Rows come from the accessibility tree, off-screen ones included, from top to bottom. Nothing
    is sent but the scrolling. ``outcome`` is ``read``, ``reached-end`` or
    ``movement-unverified``; the last one exits 6 and still returns the rows read so far.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = _route(
            engine,
            "read_list",
            direction=direction_arg or "page-up",
            pages=pages,
            **_scroll_anchor(from_id, in_rid),
        )
        from .screen_text import render_text

        if fmt is OutputFormat.text and isinstance(result, dict):
            typer.echo(render_text(result) or "")
        else:
            _echo_json(result, fmt)
        if not result.get("ok"):
            raise typer.Exit(int(ExitCode.NOT_FOUND))

    _run(ctx, go)


@app.command(name="scroll-to-and-analyze", cls=AnalyzeCommand)
def scroll_to(
    ctx: typer.Context,
    text: str | None = typer.Argument(
        None, metavar="[TEXT]", help="Text or resource-id to scroll to (or use --rid)."
    ),
    rid: str | None = typer.Option(
        None, "--rid", help="Scroll to this resource-id (same as `--by id <TEXT>`)."
    ),
    match: str = typer.Option("contains", "--match", help="exact|contains|regex."),
    ignore_case: bool = typer.Option(False, "--ignore-case", help="Case-insensitive match."),
    observe: bool = typer.Option(
        True,
        "--observe/--no-observe",
        help="Also return the screen after scrolling (skips a follow-up analyze).",
    ),
    by: str = typer.Option("text", "--by", help="Match by: text (default) | id | desc."),
    from_id: str | None = typer.Option(None, "--from", help="Search only within this panel or row's panel."),
    in_rid: str | None = typer.Option(None, "--in-rid", help="Search within this container resource-id."),
    direction: str = typer.Option(
        "up", "--direction", "-d",
        help="page-down for later items, page-up for earlier. Legacy directions follow the finger.",
    ),
    max_swipes: int = typer.Option(10, "--max-swipes", help="Give up after this many steps."),
    percent: int = typer.Option(70, "--percent", help="Travel per step as a % of the container."),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
) -> None:
    """Scroll until something is on screen, verifying every step actually moved.

    `aua scroll-to-and-analyze "Red Square Tap"` · `aua scroll-to-and-analyze --rid listRow_7`.
    ``detail`` starts with the outcome: ``already-visible`` · ``moved`` (with ``dy``) ·
    ``already-at-end`` (nothing scrolled, so it is not on this screen) ·
    ``target-not-found`` (scrolled the whole way, never saw it). The last two exit 6, so a
    miss is no longer reported as a silent success.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        query = rid or text
        if not query:
            raise UsageError(
                "scroll-to needs the text to look for (or --rid)",
                hint='e.g. `aua scroll-to-and-analyze "Red Square Tap"`',
            )
        result = _route(
            engine,
            "scroll_to",
            query=query,
            **_scroll_anchor(from_id, in_rid),
            match=match,
            ignore_case=ignore_case,
            observe=observe,
            by="id" if rid else by,
            direction=direction,
            max_swipes=max_swipes,
            percent=percent,
            with_image=_annotate_arg(with_image),
        )
        _emit(result, fmt)
        _exit_unless_ok(
            result,
            ExitCode.NOT_FOUND,
            code="selector_not_found",
            hint="`already-at-end` means the screen never scrolled (it is not there); "
            "`target-not-found` means it scrolled the whole way without finding it.",
        )

    _run(ctx, go)


@app.command(name="expect-and-analyze", cls=AnalyzeCommand)
def expect(
    ctx: typer.Context,
    rid: str | None = typer.Option(None, "--rid", help="Assert about this resource-id."),
    text: str | None = typer.Option(None, "--text", help="Assert about this label."),
    desc: str | None = typer.Option(None, "--desc", help="Assert about this content-desc."),
    exists: bool = typer.Option(False, "--exists", help="It must be on screen (the default)."),
    absent: bool = typer.Option(False, "--absent", help="It must NOT be on screen."),
    text_is: str | None = typer.Option(None, "--text-is", help="Its label must equal this."),
    text_contains: str | None = typer.Option(
        None, "--text-contains", help="Its label must contain this."
    ),
    checked: bool | None = typer.Option(
        None, "--checked/--unchecked", help="Toggle/checkbox state."
    ),
    enabled: bool | None = typer.Option(None, "--enabled/--disabled", help="Enabled state."),
    selected: bool | None = typer.Option(
        None, "--selected/--unselected", help="Selected state (tabs)."
    ),
    focused: bool | None = typer.Option(None, "--focused/--unfocused", help="Focus state."),
    count: int | None = typer.Option(
        None, "--count", min=0, help="Exactly this many elements must match."
    ),
    within: str | None = typer.Option(
        None,
        "--within",
        help="Keep matches descended from this selector, e.g. 'rid:card'.",
    ),
    same_parent_as: str | None = typer.Option(
        None,
        "--same-parent-as",
        help="Require the same canonical parent as this selector.",
    ),
    contains: list[str] | None = typer.Option(
        None,
        "--contains",
        help="Require a matching descendant; repeat for contains_all.",
    ),
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    timeout: int = typer.Option(
        0,
        "--timeout",
        "--timeout-ms",
        help="Poll until it holds, up to this many ms (capped by perf.max_wait_ms).",
    ),
) -> None:
    """Assert one thing about the screen. Exit 0 = pass, 8 = the assertion failed.

    `aua expect-and-analyze --rid notificationsButton --exists` ·
    `aua expect-and-analyze --text "Loading" --absent --timeout 5000` ·
    `aua expect-and-analyze --rid itemDetailLikeCount --text-is "7"` ·
    `aua expect-and-analyze --rid settingsPushToggleSwitch --checked`

    One acceptance criterion per call, so a criteria list becomes a script instead of a pile
    of eyeballed screenshots. Exit 8 is a *test* failure and stays distinct from 3 (device)
    and 6 (a selector that matches nothing). On failure stderr says what was sought, what
    was actually there, and the nearest candidates. ``--timeout`` polls — it is what
    replaces a ``sleep`` guess.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = _route(
            engine,
            "expect",
            rid=rid,
            text=text,
            desc=desc,
            exists=exists,
            absent=absent,
            text_is=text_is,
            text_contains=text_contains,
            checked=checked,
            enabled=enabled,
            selected=selected,
            focused=focused,
            count=count,
            within=(parse_selector_expression(within, field="--within") if within else None),
            same_parent_as=(
                parse_selector_expression(same_parent_as, field="--same-parent-as")
                if same_parent_as
                else None
            ),
            contains_all=[
                parse_selector_expression(value, field="--contains") for value in (contains or ())
            ]
            or None,
            index=index,
            first=first,
            timeout_ms=timeout,
        )
        _emit(result, fmt)
        _exit_unless_ok(result, ExitCode.ASSERTION, code="expectation_failed")

    _run(ctx, go)


@app.command(name="key-and-analyze", cls=AnalyzeCommand)
def key(
    ctx: typer.Context,
    name: str = typer.Argument(
        ..., help="back|home|enter|recents|KEYCODE_*. On a Mac also copy|paste|select-all|find|"
        "new-tab|close-tab|new-window|save|undo|reload|settings or a chord like cmd+o.",
    ),
    observe: bool = typer.Option(
        True,
        "--observe/--no-observe",
        help="Also return the screen after the key (skips a follow-up analyze).",
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
) -> None:
    """Press a hardware/navigation key."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "key",
                name=name,
                observe=observe,
                with_image=_annotate_arg(with_image),
                **({"_await_arrival": True} if _UNTIL is not None else {}),
            ),
            fmt,
        )

    _run(ctx, go)


@app.command(name="menu-and-analyze", cls=AnalyzeCommand)
def menu_cmd(
    ctx: typer.Context,
    path: str = typer.Argument(..., metavar="ITEM", help="'File > Export…', or one loose name."),
    find: bool = typer.Option(False, "--find", help="Only list matching commands and their keys."),
    allow_destructive: bool = typer.Option(
        False, "--allow-destructive", help="Permit quitting, deleting, sending or paying."
    ),
    observe: bool = typer.Option(True, "--observe/--no-observe", help="Return the resulting screen."),
    with_image: str | None = typer.Option(None, "--with-image", metavar="[PATH]", show_default=False),
) -> None:
    """Run a command from the Mac app's menu bar, in the background when the app allows it.

    `aua --platform macos menu-and-analyze "File > Export…"` ignores case and dots, and a
    unique beginning is enough. `--find export` searches without running anything.
    """
    def go(engine: Engine, fmt: OutputFormat) -> None:
        if find:
            _emit(_route(engine, "menu_find", words=path), fmt)
            return
        _emit(_route(
            engine, "menu", path=path, allow_destructive=allow_destructive, observe=observe,
            with_image=_annotate_arg(with_image),
            **({"_await_arrival": True} if _UNTIL is not None else {}),
        ), fmt)
    _run(ctx, go)


@app.command(name="do")
def do_cmd(
    ctx: typer.Context,
    steps: list[str] = typer.Argument(..., metavar="STEP...", help="One quoted step each."),
    allow_destructive: bool = typer.Option(
        False, "--allow-destructive", help="Permit steps that delete, send, pay or quit."
    ),
    observe: bool = typer.Option(True, "--observe/--no-observe", help="Return the last screen."),
    with_image: str | None = typer.Option(None, "--with-image", metavar="[PATH]", show_default=False),
) -> None:
    """Do several steps in one call and get the last screen back.

    `aua do "open textedit" "menu File > New" "type Hello" "wait Hello"`. Steps: open, tap,
    double-click, right-click, hold, type TEXT [into FIELD], clear, turn on|off, pick CHOICE in X,
    set X to VALUE, key, back, menu, window, wait, wait gone, see, scroll up|down|top|bottom and
    scroll to. It stops at the first step that fails and says which.
    """
    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = _route(
            engine, "do_steps", steps=list(steps), allow_destructive=allow_destructive,
            observe=observe, with_image=_annotate_arg(with_image),
        )
        ok = result.get("ok") if isinstance(result, dict) else result.ok
        _emit(result, fmt)
        if not ok:
            raise typer.Exit(1)
    _run(ctx, go)


@app.command(name="back-gesture-and-analyze", cls=AnalyzeCommand)
def back_gesture_cmd(
    ctx: typer.Context,
    observe: bool = typer.Option(
        True,
        "--observe/--no-observe",
        help="Also return the screen after the edge-back gesture.",
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
) -> None:
    """Perform Android's left-edge back gesture without caller coordinates."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "back_gesture",
                observe=observe,
                with_image=_annotate_arg(with_image),
            ),
            fmt,
        )

    _run(ctx, go)


@app.command(name="back-until-and-analyze", cls=AnalyzeCommand)
def back_until_cmd(
    ctx: typer.Context,
    predicate: str = typer.Argument(
        ...,
        help=(
            "Mapped known_screen name or destination evidence, e.g. 'home', 'rid:bottomNav', "
            "or 'text:Grammar,text:Mathematics'."
        ),
    ),
    max_steps: int = typer.Option(
        4,
        "--max-steps",
        min=1,
        max=12,
        help="Maximum semantic Back/navigation-up steps before returning unmet evidence.",
    ),
    max_back: int | None = typer.Option(
        None,
        "--max-back",
        min=1,
        max=12,
        help="Deprecated alias for --max-steps; use --max-steps in new calls.",
    ),
    step_timeout_ms: int = typer.Option(
        1_200,
        "--step-timeout",
        min=0,
        help="Milliseconds to wait for the destination after each Back press.",
    ),
    poll_ms: int = typer.Option(
        200,
        "--poll",
        min=10,
        help="Milliseconds between semantic destination checks.",
    ),
    back_id: int | None = typer.Option(
        None,
        "--back-id",
        min=0,
        help="Fresh frame-local id for an unlabeled Back control; used only for the first step.",
    ),
    back_rid: str | None = typer.Option(
        None,
        "--back-rid",
        help="Stable resource id for the app-owned Back control, re-resolved on each frame.",
    ),
    back_text: str | None = typer.Option(
        None,
        "--back-text",
        help="Exact visible text for the app-owned Back control, re-resolved on each frame.",
    ),
    back_desc: str | None = typer.Option(
        None,
        "--back-desc",
        help="Exact content description for Back, re-resolved on each frame.",
    ),
) -> None:
    """Return from nested screens, stopping on a mapped screen or semantic evidence."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        effective_max_steps = max_steps
        if max_back is not None:
            source = getattr(ctx.get_parameter_source("max_steps"), "name", None)
            if source == "COMMANDLINE":
                raise UsageError(
                    "pass only one of --max-steps or deprecated --max-back",
                    hint="Use `--max-steps N`; it is the canonical spelling.",
                )
            typer.echo("warning: --max-back is deprecated; use --max-steps.", err=True)
            effective_max_steps = max_back
        if _UNTIL is not None:
            raise UsageError(
                "back-until owns its destination predicate; do not combine it with global --until",
                hint="Pass the destination as the command argument, for example "
                "`aua back-until-and-analyze 'rid:bottomNav'`.",
            )
        supplied = {"rid": back_rid, "text": back_text, "desc": back_desc}
        selector = {key: value for key, value in supplied.items() if value}
        if len(selector) > 1 or (back_id is not None and selector):
            raise UsageError(
                "choose only one of --back-id, --back-rid, --back-text, or --back-desc"
            )
        result = _route(
            engine,
            "back_until",
            predicate=predicate,
            back_id=back_id,
            back_selector=selector or None,
            max_steps=effective_max_steps,
            step_timeout_ms=step_timeout_ms,
            poll_ms=poll_ms,
        )
        _emit(result, fmt)
        ok = result.get("ok") if isinstance(result, dict) else getattr(result, "ok", None)
        if ok is False:
            raise typer.Exit(1)

    _run(ctx, go)


@app.command(name="hide-keyboard-and-analyze", cls=AnalyzeCommand)
def hide_keyboard(
    ctx: typer.Context,
    observe: bool = typer.Option(
        True,
        "--observe/--no-observe",
        help="Also return the screen after dismissing the keyboard.",
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
) -> None:
    """Dismiss the soft keyboard (prefer this over ``key back`` when the IME is up)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "hide_keyboard",
                observe=observe,
                with_image=_annotate_arg(with_image),
            ),
            fmt,
        )

    _run(ctx, go)


@app.command(name="open-and-analyze", cls=AnalyzeCommand)
def open(  # noqa: A001 - matches the user-facing verb `aua open-and-analyze`
    ctx: typer.Context,
    uri: str = typer.Argument(
        ..., help="Deeplink URI, or an HTTP(S) URL with --platform chrome. On a Mac also a file or "
        "folder path, an app name or settings:NAME.",
    ),
    desktop_fallback: bool | None = typer.Option(
        None, "--desktop-fallback/--no-desktop-fallback", " /--background",
        help="Use existing Mac permission by default. --background requests an inactive Chrome "
        "tab and disables desktop recovery. Requires a running browser and extension token.",
    ),
    app_pkg: str | None = typer.Option(
        None,
        "--package",
        "--app",
        help="Pin the VIEW intent to this package (default: foreground app). Skips 'Open with…'.",
    ),
    profile: str | None = typer.Option(
        None, "--in", metavar="PROFILE|APP",
        help="On a Mac: open a web address in a new window of this browser profile, or a file in this app.",
    ),
    prefer: str | None = typer.Option(
        None,
        "--prefer",
        help="If a chooser still appears, auto-pick the row matching this package/label.",
    ),
    pin_package: bool = typer.Option(
        True,
        "--package-pin/--no-package-pin",
        help="Pin to foreground/known package by default; --no-package-pin exercises the chooser.",
    ),
    observe: bool = typer.Option(
        True, "--observe/--no-observe", help="Also return the screen after opening."
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the raw screenshot; bare flag uses a timestamped default path.",
        show_default=False,
    ),
) -> None:
    """Open a link. With --platform chrome, start or reuse one approved tab.

    Pins the target package by default (foreground app, or ``--package``) so emulators
    with both prod + dev installs never hit Android's "Open with…" chooser. If a chooser
    still appears, aua errors with the competing app names rather than leaving you there.
    Use ``--no-package-pin`` only when you intentionally want to test the chooser.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        if desktop_fallback is not None and not _opts(ctx).chrome:
            raise UsageError("The fallback option requires --platform chrome.")
        if _opts(ctx).chrome:
            from . import leases
            from .platforms.web import chrome_destination
            from .session import active_session_metadata

            if app_pkg or prefer or not pin_package:
                raise UsageError("Package selection is unavailable in Chrome.")
            destination = chrome_destination(uri)
            active = active_session_metadata(
                engine.config.cache.dir, engine.config.device.serial,
                leases.resolve_owner(_opts(ctx).owner), platform=engine.platform.name,
            )
            if not active:
                # The adapter navigates exactly once while attaching. Reuse
                # that observation instead of issuing a second open_link.
                result = _route(
                    engine, "session_start", goal="Inspect the requested page",
                    _initial_link=destination, _desktop_fallback=desktop_fallback, evidence="none",
                    _initial_wait=_UNTIL, _initial_image=_annotate_arg(with_image),
                )
                if isinstance(result, dict):
                    if isinstance(result.get("cleanup_call"), dict):
                        result["cleanup_call"]["cli"] = "aua --platform chrome session finish"
                    if not observe:
                        result.pop("observation", None)
                    if _OBSERVATION_VIEW is not None and fmt is not OutputFormat.text:
                        result = trim_observation_payload(result, _OBSERVATION_VIEW, fmt=fmt)
                _emit(result, fmt)
                return
            if desktop_fallback is not None:
                raise UsageError(
                    "Choose the fallback setting at session start.",
                    hint="Omit the flag for subsequent pages.",
                )
        else:
            destination = uri
        _emit(
            _route(
                engine,
                "open_link",
                uri=destination,
                package=app_pkg,
                prefer=prefer,
                pin_package=pin_package,
                observe=observe,
                with_image=_annotate_arg(with_image),
                **({"profile": profile} if profile else {}),
            ),
            fmt,
        )

    _run(ctx, go)


@app.command()
def resolve(
    ctx: typer.Context,
    target: str = typer.Argument(
        ...,
        help="Previous-frame element id (integer) or a stable_key (e.g. rid:continue_btn).",
    ),
) -> None:
    """Remap a prior id or ``stable_key`` onto the current screen (cross-frame binding).

    Integer ids are rewritten every analyze; ``stable_key`` survives. Use this after a
    state-changing action when you still hold an old id.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = _route(engine, "resolve", target=target)
        _emit(result, fmt)

    _run(ctx, go)


@app.command(name="wait-and-analyze", cls=AnalyzeCommand)
def wait(
    ctx: typer.Context,
    for_: str | None = typer.Option(None, "--for", help="Text/resource-id to wait for."),
    idle: bool = typer.Option(False, "--idle", help="Wait for the UI to go idle."),
    for_stable: bool = typer.Option(
        False, "--for-stable", help="Wait until the screen stops visually changing."
    ),
    changed: bool = typer.Option(
        False,
        "--changed",
        help="Wait until the hierarchy fingerprint changes (any UI tree change).",
    ),
    after_change: bool = typer.Option(
        False,
        "--after-change",
        help="Wait for the screen to CHANGE and then settle. Use for network-driven content "
        "(AI replies, image generation): plain --for-stable can return before anything starts.",
    ),
    interval: int = typer.Option(
        120, "--interval", help="--for-stable/--changed: poll interval ms."
    ),
    settle: int = typer.Option(
        200, "--settle", help="--for-stable: ms of no (non-animated) change to settle."
    ),
    timeout: int | None = typer.Option(
        None,
        "--timeout",
        "--timeout-ms",
        help="Timeout in ms (default 5000; 30000 for --for-stable; 15000 for --changed). "
        "Capped by perf.max_wait_ms — a clamped wait says so and you call again.",
    ),
    match: str = typer.Option("contains", "--match", help="exact|contains|regex."),
    ignore_case: bool = typer.Option(False, "--ignore-case", help="Case-insensitive match."),
    observe: bool = typer.Option(
        False,
        "--observe",
        help="Also return the (settled) screen with fresh ids — act on it without a re-analyze.",
    ),
    by: str = typer.Option(
        "text", "--by", help="--for match by: text (default) | id/rid (resource-id) | desc."
    ),
    absent: bool = typer.Option(
        False, "--absent", help="With --for: wait until it DISAPPEARS (loading spinners, dialogs)."
    ),
    no_meta: bool = typer.Option(
        False,
        "--no-meta",
        help="Omit meta from the returned observation (same meaning as analyze).",
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Save the returned frame; a bare flag uses a timestamped path. No extra capture.",
        show_default=False,
    ),
) -> None:
    """Wait for text to appear (or with ``--absent`` disappear), for idle, or for settle.

    FIRST: if you are waiting on your own last action, you do not need this command. Pass the
    global ``--until`` to the action — `aua tap-and-analyze --rid send --until 'text:Sent'` —
    and it waits and returns the settled screen in one call, reporting ``await_outcome`` so
    "arrived" is distinguishable from "timed out". Reach for ``wait-and-analyze`` when there is
    no action to attach to, or when you need ``--for-stable``/``--after-change`` semantics.

    ``--for-stable`` polls cheap screenshots (a perceptual-hash "settled" check — no OCR,
    no hierarchy parse; works on opaque screens) and returns once the screen stops changing
    for ``--settle`` ms. ``--changed`` waits for any hierarchy-tree change (host-polled
    stand-in for a11y event push). ``--observe`` folds in the post-wait screen so you can act
    on what you waited for in one fewer call.

    For anything network-driven — an AI reply, image generation, a slow load — use
    ``--after-change``, NOT ``--for-stable`` on its own. Immediately after you tap send the
    screen has not started changing yet, so it is already "stable" and ``--for-stable``
    returns at once (measured: 1.2s, before the reply existed) leaving you to discover the
    emptiness and wait again. ``--after-change`` waits for the first change, then for the
    screen to settle (measured on the same reply: 22s, and the answer was there).
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _set_no_meta_observation_view(fmt, no_meta)
        _warn_if_wait_could_have_been_until(engine, for_)
        global _UNTIL
        if not (for_ or idle or for_stable or after_change or changed) and _UNTIL:
            # `--until` is the global "then wait for this" that every action takes, and on a
            # wait command it IS the wait — the same concept in a richer predicate language
            # (`!text:`, `rid:`, comma-separated terms) than `--for`. Refusing it with "wait
            # needs --for <text> or --idle" reads as "--until is not a thing here", which is
            # false: it parsed, and it names exactly what the caller is waiting for.
            predicate, timeout_ms, poll_ms = _UNTIL
            _UNTIL = None  # this IS the wait; the post-action pass must not repeat it
            _emit(
                _route(
                    engine,
                    "await_predicate",
                    predicate=predicate,
                    timeout_ms=timeout_ms,
                    poll_ms=poll_ms,
                    observe=observe,
                    with_image=_annotate_arg(with_image),
                ),
                fmt,
            )
            return
        if after_change:
            # One bounded engine contract owns all three phases: first change, visual settle,
            # then a quiet confirmation window that catches a result arriving after a stable
            # loading shell. Keeping it in the engine also makes daemon and in-process calls
            # behave identically.
            _emit(
                _route(
                    engine,
                    "wait_after_change",
                    interval_ms=interval,
                    settle_ms=settle if settle != 200 else 1200,
                    timeout_ms=timeout if timeout is not None else 60000,
                    observe=observe,
                    with_image=_annotate_arg(with_image),
                ),
                fmt,
            )
            return
        if for_stable:
            eff = timeout if timeout is not None else 30000
            _emit(
                _route(
                    engine,
                    "wait_stable",
                    interval_ms=interval,
                    settle_ms=settle,
                    timeout_ms=eff,
                    observe=observe,
                    with_image=_annotate_arg(with_image),
                ),
                fmt,
            )
            return
        if changed:
            eff = timeout if timeout is not None else 15000
            result = _route(
                engine,
                "wait_changed",
                timeout_ms=eff,
                interval_ms=interval,
                observe=observe,
                with_image=_annotate_arg(with_image),
            )
            _emit(result, fmt)
            return
        eff = timeout if timeout is not None else 5000
        result = _route(
            engine,
            "wait",
            for_=for_,
            idle=idle,
            timeout_ms=eff,
            match=match,
            ignore_case=ignore_case,
            observe=observe,
            with_image=_annotate_arg(with_image),
            by=by,
            absent=absent,
        )
        _emit(result, fmt)
        # Misses used to exit 0 with ok:false — silent and costly to debug. Non-zero now,
        # with detail naming match mode / fields / closest candidates.
        if not idle:
            _exit_unless_ok(
                result,
                ExitCode.DEVICE,
                code="wait_timeout",
                hint="Check --match (contains vs regex), --by, and the closest candidates in detail.",
            )

    _run(ctx, go)


# --------------------------------------------------------------------------- navigate


@app.command()
def goto(
    ctx: typer.Context,
    goal: str = typer.Argument(..., help="Target screen/goal (fuzzy match against memory)."),
    plan: bool = typer.Option(False, "--plan", help="Print the route only; do not act."),
    max_steps: int = typer.Option(8, "--max-steps", help="Max hops before handing off."),
    allow_destructive: bool = typer.Option(
        False,
        "--allow-destructive",
        help="Replay steps whose label matches memory.destructive_labels (delete/sign out/…).",
    ),
    allow_unsafe: bool = typer.Option(
        False,
        "--allow-unsafe",
        help="After reviewing the risk preview, permit deeplinks, external packages, "
        "settings/data/environment mutation, lifecycle changes, and other non-navigation steps.",
    ),
    assist: bool = typer.Option(
        False,
        "--assist",
        help="On divergence, let the opt-in planner LLM try to recover (needs planner.enabled).",
    ),
    from_here: bool = typer.Option(
        False,
        "--from-here",
        help="Resume mid-edge: you already opened part of the journey; skip steps that "
        "already match the current screen (same idea as mid-auth resume).",
    ),
) -> None:
    """Navigate to a known screen using app memory — drives and verifies each hop (§6b).

    Resolves the goal against the learned map, then replays each edge's recorded steps
    along the shortest route from the current screen, confirming ``known_screen`` after
    every hop. Stops and returns the remaining route/steps + current screen if anything
    diverges. ``--plan`` prints every step and its risk without acting. Destructive steps are
    refused without ``--allow-destructive``; deeplinks, external/settings/data/lifecycle and
    other non-navigation effects are refused without ``--allow-unsafe``. A refusal happens
    before the first route action. ``--assist`` lets a fast model recover a divergence.
    ``--from-here`` resumes mid-edge when you already navigated part of the way yourself.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = _route(
            engine,
            "goto",
            goal=goal,
            plan=plan,
            max_steps=max_steps,
            allow_destructive=allow_destructive,
            allow_unsafe=allow_unsafe,
            assist=assist,
            from_here=from_here,
        )
        _emit(result, fmt)
        if isinstance(result, dict) and result.get("ok") is False:
            raise typer.Exit(1)

    _run(ctx, go)


@app.command()
def navigate(
    ctx: typer.Context,
    goal: str = typer.Argument(
        ..., help="Natural-language destination, e.g. 'open the image generator'."
    ),
    until: str | None = typer.Option(
        None, "--until", help="Stop when this text appears (a deterministic arrival check)."
    ),
    max_steps: int = typer.Option(12, "--max-steps", help="Max planner actions."),
    allow_destructive: bool = typer.Option(
        False, "--allow-destructive", help="Permit destructive taps (delete/sign out/…)."
    ),
    save_flow: str | None = typer.Option(
        None, "--save-flow", help="Also save the taken path as a reusable flow with this name."
    ),
) -> None:
    """Drive to a goal with the opt-in planner LLM, recording the path for a free replay.

    Needs `planner.enabled` (this command is the explicit opt-in). The planner chooses
    each action; because they run through the normal actions, the journey is learned into
    memory — next time, `aua goto <that screen>` replays it deterministically. `--save-flow`
    also writes the path as a YAML flow.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = _route(
            engine,
            "navigate",
            goal=goal,
            until=until,
            max_steps=max_steps,
            allow_destructive=allow_destructive,
            save_flow=save_flow,
        )
        _emit(result, fmt)
        if isinstance(result, dict) and result.get("ok") is False:
            raise typer.Exit(1)

    _run(ctx, go)


# --------------------------------------------------------------------------- goal sessions


session_app = typer.Typer(
    help="Goal-aware bootstrap, efficiency review, and reversible cleanup.",
    no_args_is_help=True,
)
app.add_typer(session_app, name="session")


@session_app.command("start")
def session_start_cmd(
    ctx: typer.Context,
    goal: str = typer.Option(..., "--goal", help="The end-to-end verification goal."),
    url: str | None = typer.Option(None, "--url", help="Initial URL for --platform chrome."),
    desktop_fallback: bool | None = typer.Option(
        None, "--desktop-fallback/--no-desktop-fallback", " /--background",
        help="Use existing Mac permission by default. --background requests an inactive Chrome "
        "tab and disables desktop recovery. Requires a running browser and extension token.",
    ),
    contract: Path | None = typer.Option(
        None,
        "--contract",
        exists=True,
        dir_okay=False,
        readable=True,
        help="Authored YAML checkpoints that only fresh UI assertions can complete.",
    ),
    contract_yaml: str | None = typer.Option(
        None,
        "--contract-yaml",
        help="Inline authored checkpoint YAML (MCP-equivalent input).",
    ),
    artifacts_dir: Path | None = typer.Option(
        None,
        "--artifacts-dir",
        help="Portable cross-command session evidence bundle directory.",
    ),
    evidence: str = typer.Option(
        "failures",
        "--evidence",
        help="Observation/screenshot capture: none|failures|all (needs --artifacts-dir).",
    ),
    junit: bool = typer.Option(False, "--junit", help="Write JUnit XML in the artifact bundle."),
    wait_for_lease: float = typer.Option(
        0,
        "--wait-for-lease",
        min=0,
        help="Wait up to this many seconds for the requested/eligible device; never steal.",
    ),
    start_emulator: bool = typer.Option(
        True,
        "--start-emulator/--no-start-emulator",
        help="Android compatibility alias for --provision-target/--no-provision-target.",
    ),
    provision_target: bool | None = typer.Option(
        None,
        "--provision-target/--no-provision-target",
        help="Start a compatible selected-platform virtual target when none is available.",
    ),
    headed: bool = typer.Option(
        False,
        "--headed",
        help=(
            "Require a visible emulator for this session; when AuA boots one, "
            "show its window instead of using headless mode."
        ),
    ),
    audio: bool = typer.Option(
        False,
        "--audio/--no-audio",
        help=("When AuA boots one, keep host audio enabled so microphone injection is available."),
    ),
    animations: bool = typer.Option(
        False,
        "--animations",
        help=(
            "Enable Android animations for this session and restore their prior scales at finish. "
            "AuA also enables them when the goal explicitly names animation or motion."
        ),
    ),
    avd: str | None = typer.Option(None, "--avd", help="Use this AVD and no other; AuA starts it when it is not running."),
    virtual_target: str | None = typer.Option(
        None,
        "--virtual-target",
        help="Use this virtual-target definition and no other; --avd is the Android alias.",
    ),
    avoid_target: list[str] | None = typer.Option(
        None,
        "--avoid-target",
        help=(
            "A serial this session must not use, such as a target a failed run broke on. "
            "Repeatable. AuA picks another free target or provisions a new one."
        ),
    ),
    needs: str | None = typer.Option(
        None,
        "--needs",
        help=(
            "Requirements: root, play, proxy, medium-phone, animations. AuA selects/boots a "
            "matching target and owns reversible session setup. medium-phone is a 1080x(1920-2400) "
            "Android screen, the standard for recorded evidence."
        ),
    ),
    package: str | None = typer.Option(
        None,
        "--app",
        "--package",
        help=(
            "Require an available target where this package is installed, then launch and "
            "observe it before planning. With --apk, AuA installs it on the selected target."
        ),
    ),
    activity: str | None = typer.Option(
        None,
        "--activity",
        help="With --app/--package, pin a launcher Activity.",
    ),
    apk: str | None = typer.Option(
        None,
        "--apk",
        help="Install this .apk before launching (skipped when that build is already there). "
        "The bundle names the package, so --app is optional with it.",
    ),
    reinstall: bool = typer.Option(
        False, "--reinstall", help="With --apk, push the bundle even if that version is present."
    ),
    fresh: bool = typer.Option(
        False,
        "--fresh",
        help="With --apk, uninstall any existing copy first (wipes app data). Needs --yes.",
    ),
    yes: bool = typer.Option(False, "--yes", help="Required for --fresh."),
    grant_permissions: bool = typer.Option(
        False,
        "--grant-permissions",
        help="Grant runtime permissions after app installation.",
    ),
    launch_app: bool = typer.Option(
        True,
        "--launch-app/--no-launch-app",
        help="Launch the selected package during bootstrap.",
    ),
    helper: bool = typer.Option(
        False,
        "--helper",
        help=(
            "Run the authored contract end-to-end inside the helper, then finish and clean up."
        ),
    ),
) -> None:
    """Observe once and return the safest exact CLI and MCP next call.

    With ``--apk <path>`` this is the entire bootstrap in one call: choose or boot a compatible
    target, lease it, install the build, launch it, observe, and return the goal plan.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        initial: dict[str, Any] = {}
        if desktop_fallback is not None and not url:
            raise UsageError("The fallback option requires --platform chrome and --url.")
        if url is not None:
            if not _opts(ctx).chrome:
                raise UsageError(
                    "--url requires --platform chrome.",
                    hint="For AuA's own browser name the page as the target: "
                    "`aua --platform web --serial URL session start --goal ...`.",
                )
            from .platforms.web import chrome_destination

            initial["_initial_link"] = chrome_destination(url)
            initial["_desktop_fallback"] = desktop_fallback
            initial["_initial_wait"] = _UNTIL
        if (reinstall or fresh) and not apk:
            raise UsageError(
                "--reinstall/--fresh only apply to --apk",
                hint="Add `--apk <path>`, or drop the flag.",
            )
        from . import companions

        companions.warm_once()
        result = _route(
            engine,
            "session_start",
            goal=goal,
            contract_file=str(contract.resolve()) if contract is not None else None,
            contract_yaml=contract_yaml,
            artifacts_dir=str(artifacts_dir.expanduser().resolve()) if artifacts_dir else None,
            evidence=evidence,
            junit=junit,
            wait_for_lease_s=wait_for_lease,
            start_emulator=start_emulator,
            provision_target=provision_target,
            headed=headed,
            audio=audio,
            animations=animations,
            avd=avd,
            virtual_target=virtual_target,
            needs=(
                _split_needs(needs)
                if needs is not None
                else list(getattr(engine, "_lease_needs", None) or [])
            ),
            package=package,
            activity=activity,
            apk=apk,
            reinstall=reinstall,
            fresh=fresh,
            confirmed=yes,
            grant_permissions=grant_permissions,
            launch_app=launch_app,
            helper=helper,
            **initial,
            **({"avoid_targets": list(avoid_target)} if avoid_target else {}),
        )
        if isinstance(result, dict):
            _hand_over_app(engine, result)
        if isinstance(result, dict) and _OBSERVATION_VIEW is not None and fmt is not OutputFormat.text:
            result = trim_observation_payload(result, _OBSERVATION_VIEW, fmt=fmt)
        _emit(result, fmt)
        if helper and isinstance(result, dict) and result.get("ok") is False:
            raise typer.Exit(1)

    _run(ctx, go)


@session_app.command("review")
def session_review_cmd(
    ctx: typer.Context,
    session_id: str | None = typer.Option(None, "--session-id", help="Review a prior session."),
) -> None:
    """Report exact top-level/task/lifecycle calls, folded events, failures, and savings."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "session_review", session_id=session_id), fmt)

    _run(ctx, go)


@session_app.command("progress")
def session_progress_cmd(
    ctx: typer.Context,
    session_id: str | None = typer.Option(None, "--session-id", help="Inspect a prior session."),
) -> None:
    """Return ordered goal phases and the current phase's exact next call."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "session_progress", session_id=session_id), fmt)

    _run(ctx, go)


@session_app.command("walk")
def session_walk_cmd(
    ctx: typer.Context,
    steps: list[str] = typer.Argument(..., help="Exact label, el: ID, rid: ID or JSON step."),
    compare: bool = typer.Option(False, "--compare", help="Check two routes and both returns."),
    with_image: bool | None = typer.Option(None, "--images/--no-images"),
    with_video: bool = typer.Option(False, "--video", help="Export recorded samples if available."),
    session_id: str | None = typer.Option(None, "--session-id"),
) -> None:
    """Run up to four known navigation steps. Use only on authorized, reversible routes."""
    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .walk import parse_steps

        try:
            plan = [json.loads(s) if s.lstrip().startswith("{") else s for s in steps]
        except ValueError as exc:
            raise UsageError("Invalid JSON walk step.") from exc
        parse_steps(plan, compare)
        result = _route(
            engine, "session_walk", steps=plan, compare=compare, with_image=with_image,
            with_video=with_video, session_id=session_id,
        )
        if isinstance(result, dict) and _OBSERVATION_VIEW is not None:
            result = trim_observation_payload(result, _OBSERVATION_VIEW, fmt=fmt)
        _emit(result, fmt)
        _exit_unless_ok(
            result, ExitCode.ASSERTION, code="walk_stopped",
            hint="Read reason and steps in the result. Never replay a partial walk.",
        )

    _run(ctx, go)


@session_app.command("autopilot")
def session_autopilot_cmd(
    ctx: typer.Context,
    session_id: str | None = typer.Option(None, "--session-id", help="Continue a prior session."),
    max_steps: int = typer.Option(
        6,
        "--max-steps",
        min=1,
        max=20,
        help="Maximum guard-approved local actions before handing control back.",
    ),
    max_duration_ms: int = typer.Option(
        30_000,
        "--max-duration-ms",
        min=1_000,
        max=300_000,
        help="Wall-time budget for the complete local policy stretch.",
    ),
) -> None:
    """Let the warm local policy execute a bounded safe navigation stretch."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = _route(
            engine,
            "session_autopilot",
            session_id=session_id,
            max_steps=max_steps,
            max_duration_ms=max_duration_ms,
        )
        if isinstance(result, dict) and _OBSERVATION_VIEW is not None:
            result = trim_observation_payload(result, _OBSERVATION_VIEW, fmt=fmt)
        _emit(result, fmt)

    _run(ctx, go)


@session_app.command("finish")
def session_finish_cmd(
    ctx: typer.Context,
    session_id: str | None = typer.Option(None, "--session-id", help="Finish a prior session."),
    allow_incomplete: bool = typer.Option(
        False,
        "--allow-incomplete",
        help="Explicitly terminate even though goal checkpoints are incomplete.",
    ),
    summary: bool = typer.Option(
        True,
        "--summary/--full",
        help="Return the compact closure verdict (default), or the complete review and evidence.",
    ),
    retain_started_target: bool = typer.Option(
        True,
        "--retain-started-target/--stop-started-target",
        help=(
            "Keep an AuA-started target in the warm pool (default), or stop that exact boot after "
            "cleanup. Reused/pre-existing targets are never stopped."
        ),
    ),
) -> None:
    """Restore session-owned state and return a compact final verdict; use --full for detail."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = _route(
            engine,
            "session_finish",
            session_id=session_id,
            allow_incomplete=allow_incomplete,
            summary=summary,
            retain_started_target=retain_started_target,
        )
        _emit(result, fmt)
        if isinstance(result, dict) and not result.get("ok", False):
            raise typer.Exit(1)

    _run(ctx, go)


@session_app.command("candidate-flow")
def session_candidate_flow_cmd(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Name for the candidate and eventual saved flow."),
    session_id: str | None = typer.Option(None, "--session-id"),
    reset_flow: str | None = typer.Option(
        None,
        "--reset-flow",
        help="Saved flow name or YAML file that deterministically restores state before replay.",
    ),
    replay: bool = typer.Option(False, "--replay", help="Reset and replay the candidate."),
    save: bool = typer.Option(
        False,
        "--save",
        help="Reset, replay successfully, then save without overwriting an existing flow.",
    ),
) -> None:
    """Preview a proven session path; replay with explicit reset before promotion."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        reset_value = reset_flow
        if reset_flow:
            reset_path = Path(reset_flow).expanduser()
            if reset_path.is_file():
                reset_value = str(reset_path.resolve())
        result = _route(
            engine,
            "session_candidate_flow",
            name=name,
            session_id=session_id,
            reset_flow=reset_value,
            replay=replay,
            save=save,
        )
        _emit(result, fmt)
        if isinstance(result, dict) and result.get("ok") is False:
            raise typer.Exit(1)

    _run(ctx, go)


# --------------------------------------------------------------------------- durable jobs


job_app = typer.Typer(
    help="Run long read-only waits with reconnectable status and cancellation.",
    no_args_is_help=True,
)
app.add_typer(job_app, name="job")


@job_app.command("start")
def job_start_cmd(
    ctx: typer.Context,
    operation: str = typer.Argument(
        ...,
        help="await|wait-stable|wait-changed|wait-after-change|idle-duration",
    ),
    predicate: str | None = typer.Option(
        None,
        "--predicate",
        help="Semantic predicate for await, e.g. 'rid:result,!text:Loading'.",
    ),
    timeout_ms: int | None = typer.Option(None, "--timeout-ms", help="Complete job budget."),
    poll_ms: int = typer.Option(120, "--poll-ms", help="Milliseconds between device reads."),
    settle_ms: int = typer.Option(1_200, "--settle-ms", help="Visual settle duration."),
    confirmation_ms: int = typer.Option(
        1_800,
        "--confirmation-ms",
        help="Quiet confirmation after a late screen change.",
    ),
    observe: bool = typer.Option(
        True,
        "--observe/--no-observe",
        help="Attach a fresh analyzed screen to a successful terminal result.",
    ),
) -> None:
    """Start one durable wait and immediately return its job id."""
    normalized = operation.casefold().replace("_", "-")
    defaults = {
        "await": 60_000,
        "wait-stable": 30_000,
        "wait-changed": 15_000,
        "wait-after-change": 60_000,
        "idle-duration": 0,
    }

    def go(engine: Engine, fmt: OutputFormat) -> None:
        effective_timeout = timeout_ms if timeout_ms is not None else defaults.get(normalized, 0)
        args: dict[str, Any] = {
            "operation": normalized,
            "timeout_ms": effective_timeout,
            "poll_ms": poll_ms,
            "observe": observe,
        }
        if predicate is not None:
            args["predicate"] = predicate
        if normalized in {"wait-stable", "wait-after-change"}:
            args["settle_ms"] = settle_ms
        if normalized == "wait-after-change":
            args["confirmation_ms"] = confirmation_ms
        if normalized == "idle-duration" and timeout_ms is None:
            raise UsageError("idle-duration needs an explicit --timeout-ms")
        _emit(_route(engine, "job_start", **args), fmt)

    _run(ctx, go)


@job_app.command("status")
def job_status_cmd(
    ctx: typer.Context,
    job_id: str = typer.Argument(...),
    recent_output: bool = typer.Option(
        False,
        "--recent-output",
        help="Include persisted lifecycle events and the latest result/error.",
    ),
) -> None:
    """Reconnect to a job without restarting its wait."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(engine, "job_status", job_id=job_id, recent_output=recent_output),
            fmt,
        )

    _run(ctx, go)


@job_app.command("wait")
def job_wait_cmd(
    ctx: typer.Context,
    job_id: str = typer.Argument(...),
    timeout_ms: int = typer.Option(
        5_000,
        "--timeout-ms",
        min=0,
        max=10_000,
        help="Bound this reconnect call; the underlying job keeps running.",
    ),
) -> None:
    """Wait briefly for completion; return running state when the call budget expires."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "job_wait", job_id=job_id, timeout_ms=timeout_ms), fmt)

    _run(ctx, go)


@job_app.command("cancel")
def job_cancel_cmd(
    ctx: typer.Context,
    job_id: str = typer.Argument(...),
    wait_ms: int = typer.Option(
        1_000,
        "--wait-ms",
        min=0,
        max=10_000,
        help="Briefly wait for a terminal cancellation acknowledgement.",
    ),
) -> None:
    """Cancel and briefly wait for the worker's safe device-read boundary."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "job_cancel", job_id=job_id, wait_ms=wait_ms), fmt)

    _run(ctx, go)


@job_app.command("list")
def job_list_cmd(
    ctx: typer.Context,
    limit: int = typer.Option(20, "--limit", min=1, max=100),
) -> None:
    """List recent jobs visible to the current owner."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "job_list", limit=limit), fmt)

    _run(ctx, go)


@app.command("reach")
def reach_cmd(
    ctx: typer.Context,
    goal: str = typer.Argument(..., help="Natural-language destination."),
    until: str | None = typer.Option(
        None,
        "--until",
        help="Semantic arrival evidence, e.g. 'rid:result,!text:Loading'.",
    ),
    timeout_ms: int = typer.Option(30_000, "--timeout-ms", help="Arrival evidence timeout."),
    poll_ms: int = typer.Option(300, "--poll-ms", help="Arrival evidence polling interval."),
    allow_unsafe: bool = typer.Option(
        False, "--allow-unsafe", help="Permit disclosed unsafe effects."
    ),
    allow_destructive: bool = typer.Option(
        False, "--allow-destructive", help="Permit disclosed destructive effects."
    ),
    assist: bool = typer.Option(False, "--assist", help="Permit configured planner recovery."),
) -> None:
    """Reach a goal through verified goto, then a matching safe flow, with arrival proof."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        if until:
            _parse_await_terms(until, require_positive=True)
        result = _route(
            engine,
            "reach",
            goal=goal,
            until=until,
            timeout_ms=timeout_ms,
            interval_ms=poll_ms,
            allow_unsafe=allow_unsafe,
            allow_destructive=allow_destructive,
            assist=assist,
        )
        _emit(result, fmt)
        if isinstance(result, dict) and not result.get("ok", False):
            raise typer.Exit(1)

    _run(ctx, go)


# --------------------------------------------------------------------------- device/session


@app.command()
def devices(ctx: typer.Context) -> None:
    """List attached devices (serial, model, platform version, locale, state)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        infos = engine.list_devices()
        payload = [d.model_dump(mode="json") for d in infos]
        indent = 2 if fmt is OutputFormat.pretty else None
        sep = None if indent else (",", ":")
        typer.echo(json.dumps(payload, indent=indent, separators=sep, ensure_ascii=False))

    _run(ctx, go)


@app.command()
def fanout(
    ctx: typer.Context,
    command: list[str] = typer.Argument(..., help="Subcommand + args, e.g. analyze or has Sign."),
    serials: str | None = typer.Option(
        None,
        "--serials",
        help="Comma-separated serials (default: every online device from `aua devices`).",
    ),
    parallel: bool = typer.Option(True, "--parallel/--serial", help="Run devices concurrently."),
) -> None:
    """Run one aua subcommand on many devices and gather JSON results (phase 5).

    Each serial gets its own warm-daemon socket (``daemon.sock.<serial>``). Example::

        aua fanout --serials emulator-5554,emulator-5556 analyze
        aua fanout has "Sign in"
    """
    import json
    import subprocess
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from . import leases as lease_mod

    opts = _opts(ctx)
    cfg = opts.load()
    base_owner = lease_mod.resolve_owner(opts.owner)
    base_held = set(
        lease_mod.primary_held_by(
            cfg.lease.registry_dir,
            base_owner,
            platform=cfg.device.platform,
        )
    )
    targets = [s.strip() for s in (serials or "").split(",") if s.strip()]
    if not targets:
        targets = [
            d.serial
            for d in opts.engine().list_devices()
            if getattr(d, "state", "device") == "device"
        ]
    if not targets:
        raise UsageError(
            "no devices for fanout",
            hint="Attach emulators or pass --serials emulator-5554,emulator-5556.",
        )

    def one(ser: str) -> dict[str, Any]:
        scoped_owner = str(base_owner) if ser in base_held else f"{base_owner}:fanout:{ser}"
        cmd = [
            "aua",
            "--owner",
            scoped_owner,
            "--serial",
            ser,
            "--format",
            "compact",
            # The parent may have selected this through a profile or environment rather than an
            # explicit flag. Child processes must drive the same strategy that discovered and
            # leased these target ids.
            "--platform",
            cfg.device.platform,
        ]
        if opts.config:
            cmd.extend(["--config", opts.config])
        if opts.profile:
            cmd.extend(["--profile", opts.profile])
        cmd.extend(command)
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            return {"serial": ser, "ok": False, "error": "timeout"}
        out = proc.stdout.strip()
        payload: Any
        try:
            payload = json.loads(out) if out else None
        except json.JSONDecodeError:
            payload = out
        return {
            "serial": ser,
            "lease_owner": scoped_owner,
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "result": payload,
            "stderr": proc.stderr.strip() or None,
        }

    results: list[dict[str, Any]] = []
    if parallel and len(targets) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
            futs = {pool.submit(one, s): s for s in targets}
            for fut in as_completed(futs):
                results.append(fut.result())
        results.sort(key=lambda r: targets.index(r["serial"]))
    else:
        results = [one(s) for s in targets]
    typer.echo(json.dumps({"ok": all(r["ok"] for r in results), "devices": results}, indent=2))
    if not all(r["ok"] for r in results):
        raise typer.Exit(1)


emulator_app = typer.Typer(
    help="Boot / list / stop Android AVDs (headless by default for unattended agent runs).",
    no_args_is_help=True,
)
app.add_typer(emulator_app, name="emulator")


def _emulator_emit(payload: dict[str, Any], ctx: typer.Context) -> None:
    import json

    opts = _opts(ctx)
    fmt = (opts.format or "json").lower()
    indent = 2 if fmt == "pretty" else None
    sep = None if indent else (",", ":")
    typer.echo(json.dumps(payload, indent=indent, separators=sep, ensure_ascii=False))


_EMULATOR_PROGRESS_INTERVAL_S = 10.0


@contextlib.contextmanager
def _emulator_start_progress(
    *,
    avd: str | None = None,
    definition_id: str | None = None,
    headless: bool,
    wait_s: float,
    action: str = "emulator-start",
) -> Iterator[None]:
    """Keep a long emulator bootstrap visibly alive without polluting result stdout.

    Agent shells commonly yield control while a command is still running. With no output,
    that non-terminal yield looks enough like a completed empty command that a caller may start
    a duplicate and then broadly clean up both. Progress is therefore unconditional, sent to
    stderr, and says exactly how to continue. The final machine result remains the one JSON
    document on stdout.
    """
    import json

    started = time.monotonic()
    stopped = threading.Event()
    interval = max(0.01, float(_EMULATOR_PROGRESS_INTERVAL_S))

    def emit(stage: str, message: str) -> None:
        payload = {
            "action": action,
            "stage": stage,
            "mode": "headless" if headless else "windowed",
            "elapsed_s": round(max(0.0, time.monotonic() - started), 1),
            "message": message,
        }
        if definition_id is not None or action.startswith("virtual-target"):
            payload["definition_id"] = definition_id or "auto"
        else:
            payload["avd"] = avd or "auto"
        with contextlib.suppress(OSError):
            typer.echo(
                "AUA_PROGRESS " + json.dumps(payload, separators=(",", ":"), ensure_ascii=False),
                err=True,
            )

    emit(
        "starting",
        f"command is running and may take up to {int(wait_s)}s; if your runner yields, "
        "poll the same process and do not start another emulator",
    )

    def heartbeat() -> None:
        while not stopped.wait(interval):
            emit(
                "waiting",
                "command is still running; keep polling the same process and do not retry",
            )

    thread = threading.Thread(
        target=heartbeat,
        name="aua-emulator-start-progress",
        daemon=True,
    )
    thread.start()
    outcome = "failed"
    try:
        yield
        outcome = "completed"
    except KeyboardInterrupt:
        outcome = "cancelled"
        raise
    finally:
        stopped.set()
        thread.join(timeout=min(0.2, interval))
        if outcome == "completed":
            emit("completed", "startup completed; the final result follows on stdout")
        elif outcome == "cancelled":
            emit("cancelled", "startup was interrupted; no final result will be emitted")
        else:
            emit("failed", "startup failed; the structured error follows on stderr")


virtual_target_app = typer.Typer(
    help="List, create, provision, start, inspect, and stop platform virtual targets.",
    no_args_is_help=True,
)
app.add_typer(virtual_target_app, name="virtual-target")


def _virtual_target_options(values: list[str]) -> dict[str, Any]:
    """Parse repeatable plugin-owned ``KEY=JSON`` options without interpreting their names."""

    import json

    options: dict[str, Any] = {}
    for raw in values:
        key, separator, value = raw.partition("=")
        key = key.strip()
        if not separator or not key:
            raise UsageError(
                f"virtual-target option must be KEY=VALUE, got {raw!r}",
                hint="Repeat --option for more values; JSON scalars/arrays/objects are accepted.",
            )
        if key in options:
            raise UsageError(f"duplicate virtual-target option {key!r}")
        try:
            options[key] = json.loads(value)
        except json.JSONDecodeError:
            options[key] = value
    return options


@virtual_target_app.command("list")
def virtual_target_list_cmd(ctx: typer.Context) -> None:
    """List reusable virtual-target definitions for the selected platform."""

    try:
        _emulator_emit(_opts(ctx).engine().virtual_target_list(), ctx)
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@virtual_target_app.command("status")
def virtual_target_status_cmd(ctx: typer.Context) -> None:
    """Show configured, running, and AuA-owned virtual targets."""

    try:
        _emulator_emit(_opts(ctx).engine().virtual_target_status(), ctx)
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@virtual_target_app.command("start")
def virtual_target_start_cmd(
    ctx: typer.Context,
    definition_id: str | None = typer.Option(
        None,
        "--definition",
        help="Platform-local reusable target definition (auto-select when omitted).",
    ),
    headless: bool = typer.Option(True, "--headless/--windowed"),
    audio: bool = typer.Option(False, "--audio/--no-audio"),
    animations: bool = typer.Option(False, "--animations/--no-animations"),
    wait: float = typer.Option(120, "--wait", min=0),
    owner: str | None = typer.Option(None, "--owner"),
    parallel: bool = typer.Option(False, "--parallel"),
    option: list[str] | None = typer.Option(
        None,
        "--option",
        metavar="KEY=VALUE",
        help="Adapter-owned start option; repeat for more (VALUE accepts JSON).",
    ),
) -> None:
    """Start one selected-platform virtual target without opening a goal session."""

    try:
        with _emulator_start_progress(
            definition_id=definition_id,
            headless=headless,
            wait_s=wait,
            action="virtual-target-start",
        ):
            payload = (
                _opts(ctx)
                .engine()
                .virtual_target_start(
                    definition_id,
                    headless=headless,
                    audio=audio,
                    animations=animations,
                    wait_s=wait,
                    owner=owner,
                    parallel=parallel,
                    options=_virtual_target_options(option or []),
                )
            )
        _emulator_emit(payload, ctx)
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@virtual_target_app.command("provision")
def virtual_target_provision_cmd(
    ctx: typer.Context,
    definition_id: str | None = typer.Option(None, "--definition"),
    needs: str | None = typer.Option(
        None,
        "--needs",
        help="Comma-separated target requirements interpreted by the selected adapter.",
    ),
    headless: bool = typer.Option(True, "--headless/--windowed"),
    audio: bool = typer.Option(False, "--audio/--no-audio"),
    animations: bool = typer.Option(False, "--animations/--no-animations"),
    wait: float = typer.Option(120, "--wait", min=0),
    owner: str | None = typer.Option(None, "--owner"),
    parallel: bool = typer.Option(True, "--parallel/--no-parallel"),
    option: list[str] | None = typer.Option(
        None,
        "--option",
        metavar="KEY=VALUE",
        help="Adapter-owned provisioning option; repeat for more (VALUE accepts JSON).",
    ),
) -> None:
    """Select and start a compatible virtual target through one Engine operation."""

    try:
        with _emulator_start_progress(
            definition_id=definition_id,
            headless=headless,
            wait_s=wait,
            action="virtual-target-provision",
        ):
            payload = (
                _opts(ctx)
                .engine()
                .virtual_target_provision(
                    definition_id,
                    needs=_split_needs(needs) if needs is not None else [],
                    headless=headless,
                    audio=audio,
                    animations=animations,
                    wait_s=wait,
                    owner=owner,
                    parallel=parallel,
                    options=_virtual_target_options(option or []),
                )
            )
        _emulator_emit(payload, ctx)
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@virtual_target_app.command("create")
def virtual_target_create_cmd(
    ctx: typer.Context,
    definition_id: str = typer.Argument(..., help="Platform-local definition id."),
    replace_existing: bool = typer.Option(False, "--replace"),
    yes: bool = typer.Option(False, "--yes", help="Required with --replace."),
    option: list[str] | None = typer.Option(
        None,
        "--option",
        metavar="KEY=VALUE",
        help="Adapter-owned creation option; repeat for more (VALUE accepts JSON).",
    ),
) -> None:
    """Create or reuse one virtual-target definition."""

    try:
        if replace_existing and not yes:
            raise UsageError(
                "--replace needs --yes",
                hint="Replacement may discard the existing virtual target's saved data.",
            )
        _emulator_emit(
            _opts(ctx)
            .engine()
            .virtual_target_create(
                definition_id,
                replace=replace_existing,
                options=_virtual_target_options(option or []),
            ),
            ctx,
        )
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@virtual_target_app.command("delete")
def virtual_target_delete_cmd(
    ctx: typer.Context,
    definition_id: str = typer.Argument(..., help="Stopped definition id to delete."),
    yes: bool = typer.Option(False, "--yes", help="Confirm deletion and its saved target data."),
    option: list[str] | None = typer.Option(
        None,
        "--option",
        metavar="KEY=VALUE",
        help="Adapter-owned deletion option; repeat for more (VALUE accepts JSON).",
    ),
) -> None:
    """Delete a stopped virtual-target definition after explicit confirmation."""

    try:
        _emulator_emit(
            _opts(ctx)
            .engine()
            .virtual_target_delete(
                definition_id,
                confirmed=yes,
                options=_virtual_target_options(option or []),
            ),
            ctx,
        )
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@virtual_target_app.command("stop")
def virtual_target_stop_cmd(
    ctx: typer.Context,
    target_id: str | None = typer.Option(None, "--target-id"),
    definition_id: str | None = typer.Option(None, "--definition"),
    owner: str | None = typer.Option(None, "--owner"),
    mine: bool = typer.Option(False, "--mine"),
    all_targets: bool = typer.Option(False, "--all"),
) -> None:
    """Stop explicitly selected virtual targets, preserving foreign live leases."""

    from . import leases

    try:
        _emulator_emit(
            _opts(ctx)
            .engine()
            .virtual_target_stop(
                target_id=target_id,
                definition_id=definition_id,
                owner=owner,
                mine=mine,
                all_targets=all_targets,
                lease_owner=leases.resolve_owner(owner),
            ),
            ctx,
        )
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@virtual_target_app.command("reclaim")
def virtual_target_reclaim_cmd(
    ctx: typer.Context,
    idle_stop: float | None = typer.Option(
        None,
        "--idle-stop",
        min=0,
        help="Retirement timeout; default comes from teardown.emulator_idle_stop_s.",
    ),
) -> None:
    """Re-arm retirement supervision for AuA-owned orphan instances."""

    opts = _opts(ctx)
    cfg = opts.load()
    timeout = (
        float(idle_stop)
        if idle_stop is not None
        else float(getattr(cfg.teardown, "emulator_idle_stop_s", 1200.0))
    )
    try:
        _emulator_emit(opts.engine().virtual_target_reclaim(idle_timeout_s=timeout), ctx)
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@emulator_app.command("list")
def emulator_list_cmd(ctx: typer.Context) -> None:
    """List configured AVDs (marks Play Store vs rootable Google APIs)."""
    try:
        _emulator_emit(_opts(ctx).engine().emulator_list(), ctx)
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@emulator_app.command("recommend-proxy")
def emulator_recommend_proxy_cmd(
    ctx: typer.Context,
    name: str = typer.Option("aua_proxy", "--name", help="Suggested AVD name for ensure-proxy."),
    api: int = typer.Option(
        30,
        "--api",
        help="API level for the google_apis system image (30 = small/fast default).",
    ),
) -> None:
    """Suggest a small rootable Google APIs AVD for HTTPS proxy / system CA install.

    Google Play images refuse `adb root`, so mitm system-CA install fails. This prints
    the package + commands; does not download or create anything.
    """
    try:
        _emulator_emit(_opts(ctx).engine().emulator_recommend_proxy(api=api, name=name), ctx)
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@emulator_app.command("ensure-proxy")
def emulator_ensure_proxy_cmd(
    ctx: typer.Context,
    name: str = typer.Option("aua_proxy", "--name", help="AVD name to create or reuse."),
    api: int = typer.Option(
        30,
        "--api",
        help="API level (google_apis, not Play Store). Lower = smaller/faster.",
    ),
    force: bool = typer.Option(False, "--force", help="Recreate even if the AVD already exists."),
    start_after: bool = typer.Option(
        False,
        "--start/--no-start",
        help="Boot the AVD headless after create/reuse.",
    ),
    wait: int = typer.Option(180, "--wait", help="Seconds to wait for adb when --start is set."),
) -> None:
    """Install a small google_apis system image (if needed) and create a rootable AVD.

    Needed for `aua proxy` HTTPS capture when the app only trusts system CAs. Prefer this
    over Google Play AVDs — those block `adb root`. Downloads can take several minutes.
    """
    opts = _opts(ctx)
    engine = opts.engine()
    try:
        payload = engine.emulator_ensure_proxy(name=name, api=api, force=force)
        if start_after:
            with _emulator_start_progress(avd=name, headless=True, wait_s=float(wait)):
                boot = engine.emulator_start(
                    name,
                    headless=True,
                    wait_s=float(wait),
                )
            payload["started"] = boot
            payload["hint"] = (
                f"Booted {boot.get('serial')}. Start goal work with "
                "`aua session start --goal <goal> --needs root,proxy`; AuA selects and leases "
                "automatically. Then run `aua proxy start` without a serial."
            )
        _emulator_emit(payload, ctx)
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@emulator_app.command("status")
def emulator_status_cmd(ctx: typer.Context) -> None:
    """SDK / AVD tooling + currently running emulator-* serials."""
    opts = _opts(ctx)
    try:
        _emulator_emit(opts.engine().emulator_status(), ctx)
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@emulator_app.command("start")
def emulator_start_cmd(
    ctx: typer.Context,
    avd: str | None = typer.Option(
        None, "--avd", help="AVD name (`aua emulator list`). Default: the only configured AVD."
    ),
    headless: bool = typer.Option(
        True,
        "--headless/--windowed",
        help="Headless (-no-window) so agents can verify without stealing the desktop UI.",
    ),
    gpu: str | None = typer.Option(
        None,
        "--gpu",
        help="Emulator -gpu mode (default: host on Mac/Windows, swiftshader on headless Linux CI). "
        "Never use swiftshader on a laptop unless you must — it pegs the CPU.",
    ),
    audio: bool = typer.Option(
        False,
        "--audio/--no-audio",
        help="Give a headless emulator a real audio device. Off by default; a scenario that "
        "checks sound needs it (playback state is readable via dumpsys either way).",
    ),
    animations: bool = typer.Option(
        False,
        "--animations/--no-animations",
        help="Keep system animations. Off by default: a tap settles in 272ms instead of 357ms "
        "and the spread narrows from 225ms to 69ms, and every wait is sized by the worst case.",
    ),
    wait: int = typer.Option(
        120, "--wait", help="Seconds to wait for adb state=device after boot."
    ),
    idle_stop: int | None = typer.Option(
        None,
        "--idle-stop",
        help="Auto-stop this AVD after N seconds idle AND unleased (0=never, and that choice "
        "is remembered). Defaults to `teardown.emulator_idle_stop_s` (1200 = 20 min). Safety net "
        "when agents forget `aua emulator stop --mine`, or are killed before they can.",
    ),
    parallel: bool = typer.Option(
        False,
        "--parallel",
        help="Safe for concurrent agents: allocate a free -port, pass -read-only, tag an owner. "
        "Standalone start does not retarget a lease. Select it only when unleased, or explicitly "
        "switch with lease acquire --replace; ordinary commands then stay unpinned. Stop with "
        "--serial or AUA_OWNER=… --mine.",
    ),
    port: int | None = typer.Option(
        None,
        "--port",
        help="Emulator console port (even, 5554–5682). Implies a fixed serial emulator-{port}. "
        "Auto-allocated with --parallel.",
    ),
    read_only: bool | None = typer.Option(
        None,
        "--read-only/--no-read-only",
        help="Pass -read-only so the same AVD can run multiple times (default on with --parallel).",
    ),
    owner: str | None = typer.Option(
        None,
        "--owner",
        help="Owner tag for parallel cleanup (default: $AUA_OWNER, or auto id with --parallel). "
        "Then `AUA_OWNER=… aua emulator stop --mine` only kills yours.",
    ),
    apk: str | None = typer.Option(
        None,
        "--apk",
        help="Also install this .apk on the emulator once it boots (see `aua install`). "
        "Skipped when the same build is already there.",
    ),
    launch: bool = typer.Option(
        False,
        "--launch",
        help="With --apk, also open the app and return the screen it landed on — boot, install, "
        "launch, and observe in one call.",
    ),
    reinstall: bool = typer.Option(
        False, "--reinstall", help="With --apk, push the bundle even if that version is present."
    ),
    fresh: bool = typer.Option(
        False,
        "--fresh",
        help="With --apk, uninstall any existing copy first (wipes app data). Needs --yes.",
    ),
    yes: bool = typer.Option(False, "--yes", help="Required for --fresh."),
) -> None:
    """Boot an AVD and wait until adb sees it (headless by default).

    With ``--apk … --launch`` this is the whole bootstrap in one call: boot, install the build if
    it is not already there, open it, and return the first screen with usable element ids.
    Startup progress and ten-second heartbeats go to stderr; the final JSON stays on stdout.
    If a runner yields while this command is active, poll that process instead of retrying it.
    A confirmed unowned proxy black hole inherited from the AVD is cleared before app launch;
    reachable foreign proxies and AuA-owned proxies are preserved.

    Standalone start provisions an emulator. Agents should use ``aua session start`` for goal
    work; it owns pool selection, compatible provisioning, and process-bound leasing.
    """
    opts = _opts(ctx)
    cfg = opts.load()
    engine = opts.engine()
    if (launch or reinstall or fresh) and not apk:
        err = UsageError(
            "--launch/--reinstall/--fresh only apply to --apk",
            hint="Add `--apk <path>`, or drop the flag.",
        )
        emit_error(err)
        raise typer.Exit(int(err.exit_code))
    try:
        with _emulator_start_progress(avd=avd, headless=headless, wait_s=float(wait)):
            booted = engine.emulator_start(
                avd,
                headless=headless,
                animations=animations,
                audio=audio,
                wait_s=float(wait),
                gpu=gpu,
                # No `if headless` gate: a windowed AVD nobody has touched for the timeout is just
                # as forgotten as a headless one, and it was the case with no safety net at all.
                idle_timeout_s=float(
                    idle_stop
                    if idle_stop is not None
                    else getattr(cfg.teardown, "emulator_idle_stop_s", 1200.0)
                ),
                parallel=parallel,
                port=port,
                read_only=read_only,
                owner=owner,
            )
        if apk:
            booted["install"] = _install_on_booted_emulator(
                ctx,
                serial=str(booted["serial"]),
                bundle=apk,
                launch=launch,
                reinstall=reinstall,
                fresh=fresh,
                confirmed=yes,
            )
        _emulator_emit(booted, ctx)
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


def _install_on_booted_emulator(
    ctx: typer.Context,
    *,
    serial: str,
    bundle: str,
    launch: bool,
    reinstall: bool,
    fresh: bool,
    confirmed: bool,
) -> dict[str, Any]:
    """Install (and optionally launch) a bundle on the emulator this command just booted.

    A second ``GlobalOpts`` pinned to the new serial rather than the ambient one: the boot may
    have allocated a console port nobody has named yet, and an Engine that reconnected by
    "the only attached device" would pick a different emulator on any host running two.
    """

    opts = _opts(ctx)
    pinned = replace(opts, serial=serial, _cfg=None)
    engine = pinned.engine()
    result = engine.install_app(
        bundle,
        mode="fresh" if fresh else "reinstall" if reinstall else "if-needed",
        confirmed=confirmed,
        launch=launch,
        observe=launch,
    )
    payload = result.model_dump(mode="json", exclude_none=True)
    if _OBSERVATION_VIEW is not None:
        payload = trim_observation_payload(payload, _OBSERVATION_VIEW, fmt=pinned.fmt())
    return payload


@emulator_app.command("stop")
def emulator_stop_cmd(
    ctx: typer.Context,
    serial: str | None = typer.Option(
        None, "--serial", help="Emulator serial to kill (e.g. emulator-5554)."
    ),
    avd: str | None = typer.Option(None, "--avd", help="Stop the AVD AuA started by name."),
    owner: str | None = typer.Option(
        None,
        "--owner",
        help="Stop only instances tagged with this owner (or set $AUA_OWNER).",
    ),
    mine: bool = typer.Option(
        False,
        "--mine",
        help="Stop emulators aua recorded as started. With $AUA_OWNER/--owner, only yours.",
    ),
    all_devices: bool = typer.Option(
        False, "--all", help="Kill EVERY running emulator (needed when no --serial/--avd/--mine)."
    ),
) -> None:
    """Stop a running emulator (`adb emu kill`).

    Needs an explicit target: an emulator may hold a signed-in session or seeded data, and
    killing it cannot be undone. Prefer `--serial` or `--mine` (scoped by `$AUA_OWNER` when
    parallel agents share a host).
    """
    opts = _opts(ctx)
    # A *global* `--serial` — written before the subcommand, the position every other command
    # wants it in — used to be dropped on the floor here. `emulator stop` declares its own
    # `--serial`, so `hoist_global_options` rightly leaves the subcommand's flag alone, and this
    # function only ever read the local one. `aua --serial X emulator stop --owner Y` then fell
    # into the owner branch, reported `ok:true` with an empty `stopped` list, and left qemu
    # running. Honour the global flag here too; a teardown that silently does nothing is how
    # orphaned instances (and one coordinator killing a live worker) happened.
    if serial and opts.serial and serial != opts.serial:
        err = UsageError(
            f"conflicting serials: global --serial {opts.serial} vs "
            f"`emulator stop --serial` {serial}",
            hint="Pass one target. Both positions work; naming two different devices cannot.",
        )
        emit_error(err)
        raise typer.Exit(int(err.exit_code))
    serial = serial or opts.serial
    from . import leases

    try:
        _emulator_emit(
            opts.engine().emulator_stop(
                serial=serial,
                avd=avd,
                all_devices=all_devices,
                mine=mine,
                owner=owner,
                # A target another live agent leases is skipped, never killed; the caller's
                # own lease (matched by process identity) still authorises its own stop.
                lease_owner=leases.resolve_owner(owner),
            ),
            ctx,
        )
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


_INSTALL_MODE_HELP = (
    "Only when the app is ALREADY installed do these differ. Default: leave it alone unless the "
    "bundle's version or build differs. --reinstall: push anyway, keeping app data. --fresh: uninstall "
    "first (wipes data; the only mode that survives a signing-key change) — needs --yes."
)


@app.command(name="install")
def install_cmd(
    ctx: typer.Context,
    bundle: str = typer.Argument(
        ...,
        metavar="APK",
        help="Path to the .apk to install (e.g. app/build/outputs/apk/debug/app-debug.apk).",
    ),
    launch: bool = typer.Option(
        False,
        "--launch",
        help="Open the app afterwards and return the screen it landed on — install, launch, and "
        "observe in one call instead of three.",
    ),
    reinstall: bool = typer.Option(
        False, "--reinstall", help=f"Reinstall mode. {_INSTALL_MODE_HELP}"
    ),
    fresh: bool = typer.Option(
        False, "--fresh", help="Uninstall first, then install. Needs --yes."
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        help="Required for --fresh: confirms removing the installed app and ALL its data "
        "(feature-flag overrides, login session, local config).",
    ),
    grant: bool = typer.Option(
        False,
        "--grant",
        help="Auto-grant declared runtime permissions. Off by default — pre-granting silently "
        "skips the permission dialog a scenario may be there to verify.",
    ),
    package: str | None = typer.Option(
        None,
        "--package",
        help="Assert the bundle's package id; the install fails if the APK declares another.",
    ),
    activity: str | None = typer.Option(
        None, "--activity", help="With --launch, pin the entry Activity on multi-launcher builds."
    ),
    observe: bool = typer.Option(
        True, "--observe/--no-observe", help="With --launch, fold in the resulting screen."
    ),
    install_timeout: int = typer.Option(
        300,
        "--install-timeout",
        help="Seconds to allow the install itself; a cold emulator is slow.",
    ),
) -> None:
    """Put a build on the device — replaces a hand-rolled `adb install`.

    Idempotent by default: an app already installed at the bundle's version is left alone, so a
    repeated run costs one package query instead of a multi-second push. Version is compared, not
    assumed — a rebuilt bundle with *any* different version installs, including an older one, so
    pointing this at a previous build deliberately downgrades rather than refusing.

    It also reports two things raw adb does not: it fails if the package manager never registered
    the package (adb can print Success anyway), and it says so when the target is a ``-read-only``
    emulator, where the install is real but disappears when the AVD stops.

    With ``--launch`` the whole bootstrap is one call. ``aua emulator start --apk`` goes further
    and boots the AVD too.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        if fresh and reinstall:
            raise UsageError(
                "pass --reinstall or --fresh, not both",
                hint="--reinstall keeps app data; --fresh wipes it.",
            )
        _emit(
            _route(
                engine,
                "install_app",
                bundle=bundle,
                package=package,
                mode="fresh" if fresh else "reinstall" if reinstall else "if-needed",
                confirmed=yes,
                grant_permissions=grant,
                launch=launch,
                activity=activity,
                observe=observe,
                timeout_ms=int(install_timeout) * 1000,
            ),
            fmt,
        )

    _run(ctx, go)


@app.command(name="app")
def app_cmd(
    ctx: typer.Context,
    action: str = typer.Argument(
        ...,
        metavar="ACTION",
        help="exists|status|foreground|launch-and-analyze|launch|restart-and-analyze|restart|"
        "stop|kill|clear|grant|uninstall|current. On a Mac also list|window.",
    ),
    package: str | None = typer.Argument(
        None, metavar="[PKG]", help="Package for exists/status/launch/stop/kill/clear/grant/uninstall."
    ),
    activity: str | None = typer.Option(
        None,
        "--activity",
        help="launch: pin the entry Activity (e.g. .LaunchActivity) on multi-launcher builds.",
    ),
    clear_state: bool = typer.Option(
        False,
        "--clear",
        help="launch: wipe app data first (Maestro launchApp clearState). Requires --yes.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "--yes-wipe-flags",
        help="Required for `uninstall` / `clear` / `launch --clear`: confirms wiping app data "
        "(feature-flag overrides, login session, local config, …).",
    ),
    observe: bool = typer.Option(
        True,
        "--observe/--no-observe",
        help="launch: also return the screen the app opened on (skips a follow-up analyze).",
    ),
    arg: list[str] = typer.Option(
        [],
        "--arg",
        metavar="ARG",
        help="launch / restart: one process argument for the app, repeatable "
        "(`--arg --uitesting --arg --feature-flag-x:on`). iOS simulators pass them through "
        "`simctl launch`; Android has no process arguments and refuses them.",
    ),
) -> None:
    """Inspect or control the foreground app.

    Some dev builds have several launcher activities (a Dev Tools menu next to the real
    entry), so a bare `launch` opens the wrong one nondeterministically — pass
    ``--activity`` to pin it.

    ``clear`` / ``launch --clear`` run ``pm clear`` — a **full wipe** of app data. Many apps
    keep feature-flag overrides and the login session in app data, so a wipe resets your test
    preconditions (re-auth required). Always pass ``--yes`` / ``--yes-wipe-flags`` to confirm;
    re-apply flags afterwards (e.g. via deeplink) before asserting experiment tabs.
    ``grant`` auto-grants declared runtime permissions so agents skip permission sheets.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        a = action.lower().replace("_", "-")
        if a == "list":
            _emit(_route(engine, "app_list", query=package), fmt)
            return
        if a == "window":
            _emit(_route(engine, "app_window", title=package or "", observe=observe), fmt)
            return
        if a in ("exists", "status"):
            if not package:
                raise UsageError(
                    f"app {a} needs a package",
                    hint=f"e.g. `aua app {a} com.example.app`",
                )
            result = _route(engine, "app_status", package=package)
            _emit(result, fmt)
            installed = (
                bool(result.get("installed"))
                if isinstance(result, dict)
                else bool(getattr(result, "installed", False))
            )
            if a == "exists" and not installed:
                raise typer.Exit(1)
            return
        explicit_analyze = a in ("launch-and-analyze", "restart-and-analyze")
        if a in ("launch-and-analyze", "restart-and-analyze"):
            a = a.removesuffix("-and-analyze")
        if a == "restart":
            # Replaces the two-step `adb shell am force-stop` + `adb shell am start -n pkg/act`
            # that every test setup was hand-rolling. Data is preserved on purpose — a reset that
            # silently wiped feature-flag overrides and the session would change the very
            # preconditions it is being used to establish; that is what `clear --yes` is for.
            if not package:
                raise UsageError(
                    "app restart needs a package",
                    hint="e.g. `aua app restart-and-analyze com.example.app "
                    "--activity .LaunchActivity`",
                )
            _route(
                engine,
                "app",
                _journal_component={
                    "parent_command": "app_restart",
                    "component": "stop",
                    "component_index": 0,
                    "component_count": 2,
                },
                action="stop",
                package=package,
                confirmed=yes,
                observe=False,
            )
            _emit(
                _route(
                    engine,
                    "app",
                    _journal_component={
                        "parent_command": "app_restart",
                        "component": "launch",
                        "component_index": 1,
                        "component_count": 2,
                    },
                    action="launch",
                    package=package,
                    activity=activity,
                    clear_state=False,
                    confirmed=yes,
                    observe=True if explicit_analyze else observe,
                    arguments=tuple(arg),
                ),
                fmt,
            )
            return
        if a == "uninstall" and not yes:
            raise UsageError(
                "app uninstall removes the app and ALL its data — pass --yes to confirm",
                hint="Example: `aua app uninstall com.example.app --yes`.",
            )
        wiping = a in ("clear", "clear-state", "clear_state") or (a == "launch" and clear_state)
        if wiping and not yes:
            raise UsageError(
                f"app {action}{' --clear' if a == 'launch' else ''} wipes ALL app data "
                f"(feature flags, login session, local config) — pass --yes to confirm",
                hint="Example: `aua app clear com.example.app --yes`. "
                "Then re-apply flag overrides / re-login before asserting experiment UI.",
            )
        if arg and a != "launch":
            raise UsageError(
                f"--arg only applies to launch, not to {action}",
                hint="e.g. `aua app launch com.example.app --arg --uitesting`",
            )
        _emit(
            _route(
                engine,
                "app",
                action=a,
                package=package,
                activity=activity,
                clear_state=clear_state,
                confirmed=yes,
                observe=True if explicit_analyze else observe,
                arguments=tuple(arg),
            ),
            fmt,
        )

    _run(ctx, go)


@app.command(name="shell")
def shell_cmd(
    ctx: typer.Context,
    command: list[str] = typer.Argument(
        ...,
        metavar="COMMAND...",
        help="Read-only command argv. Each output stream is capped at 256 KiB; use `--` before "
        "command flags, e.g. `aua shell -- logcat -d`.",
    ),
    shell_timeout: int = typer.Option(
        30,
        "--shell-timeout",
        min=1,
        max=120,
        help="Maximum seconds to wait (1-120).",
    ),
) -> None:
    """Run one bounded read-only command on AuA's leased target.

    Android's remote shell parses the command string, so AuA shell-quotes every argv item before
    handing it to adb; operators, substitutions, and newlines inside an argument stay literal. A
    conservative allow-list permits package/status and diagnostic reads such as ``pm path``,
    ``getprop``, ``dumpsys package``, ``settings get``, ``pidof`` and ``logcat -d``. Unknown or
    mutating verbs are refused. Stdout and stderr are each capped at 256 KiB and report truncation.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = _route(
            engine,
            "shell",
            argv=list(command),
            timeout_ms=int(shell_timeout) * 1000,
        )
        _emit(result, fmt)
        ok = bool(result.get("ok")) if isinstance(result, dict) else bool(result.ok)
        if not ok:
            raise typer.Exit(1)

    _run(ctx, go)


database_app = typer.Typer(
    help="Inspect, mutate, back up, and restore debuggable app SQLite databases.",
    no_args_is_help=True,
)
app.add_typer(database_app, name="db")

_DATABASE_RESTART = typer.Option(
    True,
    "--restart/--no-restart",
    help="Relaunch the package after the coherent stop-and-snapshot operation.",
)


def _database_sql(sql: str | None, file: str | None) -> str:
    if sql is not None and file is not None:
        raise UsageError("pass SQL as an argument or with --file, not both")
    if file is not None:
        path = Path(file).expanduser()
        try:
            value = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise UsageError(f"could not read SQL file {path}: {exc}") from exc
    else:
        value = sql or ""
    if not value.strip():
        raise UsageError("a SQL statement is required (argument or --file PATH)")
    return value


def _database_parameters(raw: str | None) -> dict[str, Any] | list[Any] | None:
    if raw is None:
        return None
    import json

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise UsageError(f"--params must be valid JSON: {exc}") from exc
    if not isinstance(parsed, (dict, list)):
        raise UsageError("--params must be a JSON object or array")
    return parsed


@database_app.command("list")
def database_list_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Debuggable app package id."),
) -> None:
    """List private database files and WAL/SHM sidecar sizes."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "database_list", package=package), fmt)

    _run(ctx, go)


@database_app.command("schema")
def database_schema_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Debuggable app package id."),
    database: str = typer.Argument(..., help="Database basename from `aua db list`."),
    table: str | None = typer.Option(None, "--table", help="Inspect one table or view."),
    restart: bool = _DATABASE_RESTART,
) -> None:
    """Return tables/views with columns, indexes, foreign keys, and CREATE SQL."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "database_schema",
                package=package,
                database=database,
                table=table,
                restart=restart,
            ),
            fmt,
        )

    _run(ctx, go)


@database_app.command("query")
def database_query_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Debuggable app package id."),
    database: str = typer.Argument(..., help="Database basename from `aua db list`."),
    sql: str | None = typer.Argument(None, help="One read-only SQLite statement."),
    file: str | None = typer.Option(None, "--file", help="Read SQL from a UTF-8 file."),
    params: str | None = typer.Option(
        None,
        "--params",
        help='JSON object/array bound as SQLite parameters, e.g. {"id":"abc"}.',
    ),
    limit: int = typer.Option(100, "--limit", help="Maximum rows returned (1-1000)."),
    timeout_ms: int = typer.Option(
        5000,
        "--sql-timeout",
        help="Abort host-side SQLite work after this many milliseconds.",
    ),
    restart: bool = _DATABASE_RESTART,
    live: bool = typer.Option(
        True,
        "--live/--coherent",
        help="Keep the app running and preserve navigation/UI state (default). Pass "
        "--coherent to stop the app for a transactionally coherent snapshot. Live copies "
        "may be point-in-time-ish if the app is mid-write; --restart applies only to "
        "--coherent.",
    ),
) -> None:
    """Run one read-only query without disturbing the current app screen.

    The default live snapshot preserves in-app navigation/UI state. Pass ``--coherent`` when a
    transactionally coherent snapshot is required; that mode force-stops the app and relaunches
    it by default (or leaves it stopped with ``--no-restart``), so its result warns that the
    previous UI state is gone.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "database_query",
                package=package,
                database=database,
                sql=_database_sql(sql, file),
                parameters=_database_parameters(params),
                limit=limit,
                timeout_ms=timeout_ms,
                restart=restart,
                live=live,
            ),
            fmt,
        )

    _run(ctx, go)


@database_app.command("execute")
def database_execute_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Debuggable app package id."),
    database: str = typer.Argument(..., help="Database basename from `aua db list`."),
    sql: str | None = typer.Argument(None, help="INSERT/UPDATE/DELETE/REPLACE/WITH SQL."),
    file: str | None = typer.Option(
        None, "--file", help="Read one or more statements from a file."
    ),
    params: str | None = typer.Option(
        None,
        "--params",
        help="JSON object/array; supported when executing one statement.",
    ),
    timeout_ms: int = typer.Option(
        5000,
        "--sql-timeout",
        help="Abort host-side SQLite work after this many milliseconds.",
    ),
    restart: bool = _DATABASE_RESTART,
    yes: bool = typer.Option(
        False,
        "--yes",
        help="Required: confirms direct app-data mutation after an automatic backup.",
    ),
) -> None:
    """Execute guarded data mutations, verify integrity, and keep a restore point."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "database_execute",
                package=package,
                database=database,
                sql=_database_sql(sql, file),
                parameters=_database_parameters(params),
                timeout_ms=timeout_ms,
                restart=restart,
                confirmed=yes,
            ),
            fmt,
        )

    _run(ctx, go)


@database_app.command("backup")
def database_backup_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Debuggable app package id."),
    database: str = typer.Argument(..., help="Database basename from `aua db list`."),
    restart: bool = _DATABASE_RESTART,
) -> None:
    """Create a private host restore point containing the database and sidecars."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "database_backup",
                package=package,
                database=database,
                restart=restart,
            ),
            fmt,
        )

    _run(ctx, go)


@database_app.command("backups")
def database_backups_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Debuggable app package id."),
    database: str = typer.Argument(..., help="Database basename from `aua db list`."),
) -> None:
    """List restore points for this device, package, and database."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "database_backups",
                package=package,
                database=database,
            ),
            fmt,
        )

    _run(ctx, go)


@database_app.command("restore")
def database_restore_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Debuggable app package id."),
    database: str = typer.Argument(..., help="Database basename from `aua db list`."),
    backup_id: str = typer.Argument(..., help="Restore point from `aua db backups`."),
    restart: bool = _DATABASE_RESTART,
    yes: bool = typer.Option(
        False,
        "--yes",
        help="Required: confirms replacing the current database with this restore point.",
    ),
) -> None:
    """Restore a backup after first preserving the current database as another backup."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "database_restore",
                package=package,
                database=database,
                backup_id=backup_id,
                restart=restart,
                confirmed=yes,
            ),
            fmt,
        )

    _run(ctx, go)


datastore_app = typer.Typer(
    help="Read, write, back up, and restore a debuggable app's Jetpack DataStore preferences.",
    no_args_is_help=True,
)
app.add_typer(datastore_app, name="datastore")

_DATASTORE_RESTART = typer.Option(
    True,
    "--restart/--no-restart",
    help="Relaunch the package after the write. DataStore is only re-read on a cold start.",
)


def _datastore_values(raw: str | None, file: str | None) -> dict[str, Any]:
    """Parse the ``{key: {type, value}}`` (or bare ``{key: value}``) mapping a write applies."""
    if raw is not None and file is not None:
        raise UsageError("pass values as an argument or with --file, not both")
    import json

    if file is not None:
        path = Path(file).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise UsageError(f"could not read values file {path}: {exc}") from exc
    else:
        text = raw or ""
    if not text.strip():
        raise UsageError("values are required (JSON argument or --file PATH)")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise UsageError(f"values must be valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise UsageError("values must be a JSON object keyed by preference name")
    return parsed


@datastore_app.command("list")
def datastore_list_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Debuggable app package id."),
) -> None:
    """List the app's `*.preferences_pb` files by the name its Kotlin code uses."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "datastore_list", package=package), fmt)

    _run(ctx, go)


@datastore_app.command("get")
def datastore_get_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Debuggable app package id."),
    datastore: str = typer.Argument(..., help="Datastore name from `aua datastore list`."),
    key: list[str] = typer.Option(
        [],
        "--key",
        "-k",
        help="Read only these keys; repeatable. Omit for the whole store.",
    ),
) -> None:
    """Read one DataStore file. Does not stop the app: the read costs no UI state."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "datastore_get",
                package=package,
                datastore=datastore,
                keys=list(key) or None,
            ),
            fmt,
        )

    _run(ctx, go)


@datastore_app.command("set")
def datastore_set_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Debuggable app package id."),
    datastore: str = typer.Argument(..., help="Datastore name from `aua datastore list`."),
    values: str = typer.Argument(
        None,
        help='JSON, e.g. \'{"themeMode": 1}\' or \'{"themeMode": {"type": "int", "value": 1}}\'.',
    ),
    file: str = typer.Option(None, "--file", help="Read the JSON values from this file instead."),
    restart: bool = _DATASTORE_RESTART,
    yes: bool = typer.Option(
        False,
        "--yes",
        help="Required: confirms force-stopping the app and rewriting its stored preferences.",
    ),
) -> None:
    """Merge values into one DataStore file: stop the app, back up, write, relaunch.

    The force-stop is not a precaution. A running app keeps DataStore's version counter in its
    own process, so it never notices a new file and may overwrite it from memory. Keys you do
    not name are preserved, in their original order.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "datastore_set",
                package=package,
                datastore=datastore,
                values=_datastore_values(values, file),
                restart=restart,
                confirmed=yes,
            ),
            fmt,
        )

    _run(ctx, go)


@datastore_app.command("backup")
def datastore_backup_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Debuggable app package id."),
    datastore: str = typer.Argument(..., help="Datastore name from `aua datastore list`."),
) -> None:
    """Copy one DataStore file to a private host restore point, leaving the app running."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(engine, "datastore_backup", package=package, datastore=datastore),
            fmt,
        )

    _run(ctx, go)


@datastore_app.command("backups")
def datastore_backups_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Debuggable app package id."),
    datastore: str = typer.Argument(..., help="Datastore name from `aua datastore list`."),
) -> None:
    """List restore points for this device, package, and datastore."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(engine, "datastore_backups", package=package, datastore=datastore),
            fmt,
        )

    _run(ctx, go)


@datastore_app.command("restore")
def datastore_restore_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="Debuggable app package id."),
    datastore: str = typer.Argument(..., help="Datastore name from `aua datastore list`."),
    backup_id: str = typer.Argument(..., help="Restore point from `aua datastore backups`."),
    restart: bool = _DATASTORE_RESTART,
    yes: bool = typer.Option(
        False,
        "--yes",
        help="Required: confirms replacing the current preferences with this restore point.",
    ),
) -> None:
    """Restore a backup after first preserving the current state as another backup."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "datastore_restore",
                package=package,
                datastore=datastore,
                backup_id=backup_id,
                restart=restart,
                confirmed=yes,
            ),
            fmt,
        )

    _run(ctx, go)


browser_app = typer.Typer(
    help="Browser storage, diagnostics, network, request, page, and trace controls. "
         "For local file uploads, use the top-level upload-and-analyze command.",
    no_args_is_help=True,
)
app.add_typer(browser_app, name="browser")

browser_extension_app = typer.Typer(
    help="Get the Playwright Extension that existing-Chrome attachment uses.",
    no_args_is_help=True,
)
browser_app.add_typer(browser_extension_app, name="extension")


def _browser_run(ctx: typer.Context, method: str, **kwargs: Any) -> None:
    # Browser state belongs to the same warm Engine that owns semantic UI actions.
    # A new in-process Engine would report success while changing a disposable context.
    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emulator_emit(_route(engine, method, **kwargs), ctx)

    _run(ctx, go)


def _browser_pairs(values: list[str], *, label: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for value in values:
        key, separator, item = value.partition("=")
        if not separator or not key.strip():
            raise UsageError(f"{label} must be NAME=VALUE, got {value!r}")
        pairs[key.strip()] = item
    return pairs


@browser_extension_app.command("install")
def browser_extension_install_cmd(
    ctx: typer.Context,
    show: bool = typer.Option(
        True, "--open/--no-open", help="macOS: open the Web Store page in Chrome."
    ),
) -> None:
    """Open Microsoft's Playwright Extension in the Chrome Web Store to add it to your profile."""

    from .platforms.playwright_extension import INSTALL_URL, TOKEN_ENV, open_install_page

    _emulator_emit(
        {
            "ok": True,
            "action": "browser-extension-install",
            "install_url": INSTALL_URL,
            "opened": open_install_page() if show else False,
            "next": "Add it to the Chrome profile in platforms.web.chrome_profile. Export "
            f"{TOKEN_ENV} with the token it shows to connect without approving each time.",
        },
        ctx,
    )


@browser_app.command("status")
def browser_status_cmd(ctx: typer.Context) -> None:
    """Show the selected page plus active browser controls."""

    _browser_run(ctx, "browser_status")


@browser_app.command("logs")
def browser_logs_cmd(
    ctx: typer.Context,
    limit: int = typer.Option(100, "--limit", min=1),
    kind: list[str] | None = typer.Option(None, "--kind"),
    since_ms: int | None = typer.Option(None, "--since-ms", min=0),
) -> None:
    """Read console, page error, request, response, and WebSocket events."""

    _browser_run(
        ctx,
        "browser_logs", limit=limit, kinds=kind or [], since_ms=since_ms,
    )


@browser_app.command("clear-logs")
def browser_clear_logs_cmd(ctx: typer.Context) -> None:
    _browser_run(ctx, "browser_logs_clear")


@browser_app.command("storage")
def browser_storage_cmd(
    ctx: typer.Context,
    include_values: bool = typer.Option(
        False, "--include-values", help="Include cookie and storage values (may be sensitive)."
    ),
) -> None:
    """Inspect cookies, local/session storage, IndexedDB, CacheStorage, and workers."""

    _browser_run(
        ctx,
        "browser_storage", include_values=include_values,
    )


@browser_app.command("storage-export")
def browser_storage_export_cmd(ctx: typer.Context, path: str = typer.Argument(...)) -> None:
    _browser_run(ctx, "browser_storage_export", path=str(Path(path).expanduser().resolve()))


@browser_app.command("storage-import")
def browser_storage_import_cmd(ctx: typer.Context, path: str = typer.Argument(...)) -> None:
    _browser_run(ctx, "browser_storage_import", path=str(Path(path).expanduser().resolve()))


@browser_app.command("storage-clear")
def browser_storage_clear_cmd(
    ctx: typer.Context,
    kind: list[str] | None = typer.Option(
        None,
        "--kind",
        help="cookies, local, session, indexeddb, cache, service-workers; omit for all.",
    ),
) -> None:
    _browser_run(ctx, "browser_storage_clear", kinds=kind or [])


@browser_app.command("cache-clear")
def browser_cache_clear_cmd(ctx: typer.Context) -> None:
    _browser_run(ctx, "browser_cache_clear")


@browser_app.command("reset")
def browser_reset_cmd(ctx: typer.Context) -> None:
    """Reset storage and every browser control to configured startup state."""

    _browser_run(ctx, "browser_reset")


@browser_app.command("network")
def browser_network_cmd(ctx: typer.Context) -> None:
    _browser_run(ctx, "browser_network_status")


@browser_app.command("offline")
def browser_offline_cmd(ctx: typer.Context) -> None:
    _browser_run(ctx, "browser_offline", offline=True)


@browser_app.command("online")
def browser_online_cmd(ctx: typer.Context) -> None:
    _browser_run(ctx, "browser_offline", offline=False)


@browser_app.command("throttle")
def browser_throttle_cmd(
    ctx: typer.Context,
    latency_ms: int = typer.Option(0, "--latency-ms", min=0),
    download_kbps: int = typer.Option(0, "--download-kbps", min=0),
    upload_kbps: int = typer.Option(0, "--upload-kbps", min=0),
) -> None:
    """Set network latency/bandwidth; all zeros clear throttling."""

    _browser_run(
        ctx,
        "browser_throttle",
        latency_ms=latency_ms,
        download_kbps=download_kbps,
        upload_kbps=upload_kbps,
    )


@browser_app.command("cors-add")
def browser_cors_add_cmd(
    ctx: typer.Context,
    origin: str = typer.Option(..., "--origin"),
    host: list[str] = typer.Option(..., "--host"),
    method: list[str] | None = typer.Option(None, "--method"),
    header: list[str] | None = typer.Option(None, "--header"),
    credentials: bool = typer.Option(False, "--credentials"),
) -> None:
    """Add scoped response-header CORS handling for selected hosts."""

    _browser_run(
        ctx,
        "browser_cors_add",
        origin=origin,
        hosts=host,
        methods=method or [],
        headers=header or [],
        credentials=credentials,
    )


@browser_app.command("cors-clear")
def browser_cors_clear_cmd(ctx: typer.Context) -> None:
    _browser_run(ctx, "browser_cors_clear")


@browser_app.command("proxy-set")
def browser_proxy_set_cmd(
    ctx: typer.Context,
    server: str = typer.Argument(...),
    bypass: str | None = typer.Option(None, "--bypass"),
    username: str | None = typer.Option(None, "--username"),
    password_env: str | None = typer.Option(
        None, "--password-env", help="Environment variable containing the proxy password."
    ),
) -> None:
    password: str | None = None
    if password_env is not None:
        password = os.environ.get(password_env)
        if password is None:
            err = UsageError(f"proxy password environment variable {password_env!r} is not set")
            emit_error(err)
            raise typer.Exit(int(err.exit_code))
    _browser_run(
        ctx,
        "browser_proxy_set",
        server=server,
        bypass=bypass,
        username=username,
        password=password,
    )


@browser_app.command("proxy-clear")
def browser_proxy_clear_cmd(ctx: typer.Context) -> None:
    _browser_run(ctx, "browser_proxy_clear")


@browser_app.command("har-start")
def browser_har_start_cmd(ctx: typer.Context, path: str = typer.Argument(...)) -> None:
    _browser_run(ctx, "browser_har_start", path=str(Path(path).expanduser().resolve()))


@browser_app.command("har-stop")
def browser_har_stop_cmd(ctx: typer.Context) -> None:
    _browser_run(ctx, "browser_har_stop")


@browser_app.command("har-replay")
def browser_har_replay_cmd(
    ctx: typer.Context,
    path: str = typer.Argument(...),
    url: str | None = typer.Option(None, "--url"),
    not_found: str = typer.Option("abort", "--not-found"),
) -> None:
    _browser_run(
        ctx,
        "browser_har_replay",
        path=str(Path(path).expanduser().resolve()), url=url, not_found=not_found,
    )


@browser_app.command("har-clear")
def browser_har_clear_cmd(ctx: typer.Context) -> None:
    _browser_run(ctx, "browser_har_clear")


@browser_app.command("mock-add")
def browser_mock_add_cmd(
    ctx: typer.Context,
    url: str = typer.Argument(..., help="Playwright URL glob."),
    status: int = typer.Option(200, "--status", min=100, max=599),
    body: str = typer.Option("", "--body"),
    header: list[str] | None = typer.Option(None, "--header"),
    abort: bool = typer.Option(False, "--abort"),
) -> None:
    try:
        headers = _browser_pairs(header or [], label="mock header")
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err
    _browser_run(
        ctx,
        "browser_mock_add",
        url=url,
        status=status,
        body=body,
        headers=headers,
        abort=abort,
    )


@browser_app.command("mock-clear")
def browser_mock_clear_cmd(
    ctx: typer.Context, rule_id: str | None = typer.Option(None, "--id")
) -> None:
    _browser_run(ctx, "browser_mock_clear", rule_id=rule_id)


@browser_app.command("pages")
def browser_pages_cmd(ctx: typer.Context) -> None:
    _browser_run(ctx, "browser_pages")


@browser_app.command("page-select")
def browser_page_select_cmd(ctx: typer.Context, page_id: str = typer.Argument(...)) -> None:
    _browser_run(ctx, "browser_page_select", page_id=page_id)


@browser_app.command("page-close")
def browser_page_close_cmd(ctx: typer.Context, page_id: str = typer.Argument(...)) -> None:
    _browser_run(ctx, "browser_page_close", page_id=page_id)


@browser_app.command("trace-start")
def browser_trace_start_cmd(ctx: typer.Context) -> None:
    _browser_run(ctx, "browser_trace_start")


@browser_app.command("trace-stop")
def browser_trace_stop_cmd(ctx: typer.Context, path: str = typer.Argument(...)) -> None:
    _browser_run(ctx, "browser_trace_stop", path=str(Path(path).expanduser().resolve()))


clipboard_app = typer.Typer(help="Clipboard — Maestro setClipboard / copyTextFrom / pasteText.")
app.add_typer(clipboard_app, name="clipboard")


@clipboard_app.command("set")
def clipboard_set(
    ctx: typer.Context, text: str = typer.Argument(..., help="Text to copy.")
) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.clipboard_set(text), fmt)

    _run(ctx, go)


@clipboard_app.command("get")
def clipboard_get(ctx: typer.Context) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.clipboard_get(), fmt)

    _run(ctx, go)


@app.command(name="paste-and-analyze", cls=AnalyzeCommand)
def paste(
    ctx: typer.Context,
    observe: bool = typer.Option(True, "--observe/--no-observe"),
    with_image: str | None = typer.Option(
        None, "--with-image", metavar="[PATH]", show_default=False
    ),
) -> None:
    """Paste the clipboard into the focused field (Maestro pasteText)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.paste(observe=observe, with_image=_annotate_arg(with_image)), fmt)

    _run(ctx, go)


@app.command(cls=AnnotateCommand)
def copy(
    ctx: typer.Context,
    ident: str | None = typer.Argument(None, metavar="[ID]"),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    key: str | None = _SEL_KEY,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
) -> None:
    """Copy an element's text/content-desc to the clipboard (Maestro copyTextFrom)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        selector = _selector(
            ident=ident, by=by, rid=rid, text=text, desc=desc, key=key, index=index, first=first
        )
        _emit(
            engine.copy_text(element_id=_element_id(ident, selector), selector=selector),
            fmt,
        )

    _run(ctx, go)


@app.command(name="erase-and-analyze", cls=AnalyzeCommand)
def erase(
    ctx: typer.Context,
    ident: str | None = typer.Argument(None, metavar="[ID]"),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    key: str | None = _SEL_KEY,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    chars: int | None = typer.Option(
        None, "--chars", help="Delete this many characters; omit to clear the whole field."
    ),
    observe: bool = typer.Option(True, "--observe/--no-observe"),
    with_image: str | None = typer.Option(
        None, "--with-image", metavar="[PATH]", show_default=False
    ),
) -> None:
    """Erase text in a field (Maestro eraseText)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        selector = _selector(
            ident=ident, by=by, rid=rid, text=text, desc=desc, key=key, index=index, first=first
        )
        _emit(
            engine.erase(
                _element_id(ident, selector),
                selector=selector,
                chars=chars,
                observe=observe,
                with_image=_annotate_arg(with_image),
            ),
            fmt,
        )

    _run(ctx, go)


location_app = typer.Typer(help="GPS mock location (Maestro setLocation).")
app.add_typer(location_app, name="location")


@location_app.command("set")
def location_set(
    ctx: typer.Context,
    coords: str = typer.Argument(..., help="LAT,LON (e.g. 37.42,-122.08)."),
) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        parts = [p.strip() for p in coords.split(",") if p.strip()]
        if len(parts) != 2:
            raise UsageError("location needs LAT,LON", hint="e.g. `aua location set 37.42,-122.08`")
        lat, lon = float(parts[0]), float(parts[1])
        _emit(engine.location_set(lat, lon), fmt)

    _run(ctx, go)


orientation_app = typer.Typer(help="Screen orientation (Maestro setOrientation).")
app.add_typer(orientation_app, name="orientation")


@orientation_app.command("set")
def orientation_set_cmd(
    ctx: typer.Context,
    mode: str = typer.Argument(..., help="portrait|landscape|left|right|natural."),
) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.orientation_set(mode), fmt)

    _run(ctx, go)


@orientation_app.command("get")
def orientation_get_cmd(ctx: typer.Context) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.orientation_get(), fmt)

    _run(ctx, go)


airplane_app = typer.Typer(help="Airplane mode (Maestro setAirplaneMode).")
app.add_typer(airplane_app, name="airplane")


@airplane_app.command("on")
def airplane_on(ctx: typer.Context) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.airplane_set(True), fmt)

    _run(ctx, go)


@airplane_app.command("off")
def airplane_off(ctx: typer.Context) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.airplane_set(False), fmt)

    _run(ctx, go)


@airplane_app.command("toggle")
def airplane_toggle_cmd(ctx: typer.Context) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.airplane_toggle(), fmt)

    _run(ctx, go)


network_app = typer.Typer(
    help="Inspect connectivity or enter a verified, reversible offline state."
)
app.add_typer(network_app, name="network")


@network_app.command("status")
def network_status_cmd(
    ctx: typer.Context,
    verify: bool = typer.Option(
        True,
        "--verify/--no-verify",
        help=(
            "Read Android's current radio controls and active default network. Status is "
            "already a read-back operation; --verify is accepted for command-family parity."
        ),
    ),
) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        # Reading status is itself the verification. Keep the explicit flag as an intuitive,
        # command-family-compatible spelling without asking older daemon/Engine adapters to
        # implement a second behavior.
        _ = verify
        _emit(_route(engine, "network_status"), fmt)

    _run(ctx, go)


@network_app.command("offline")
def network_offline_cmd(
    ctx: typer.Context,
    verify: bool = typer.Option(
        True,
        "--verify/--no-verify",
        help="Read back radio controls and the active default network (recommended).",
    ),
    timeout_ms: int = typer.Option(
        10_000,
        "--timeout",
        min=0,
        help="Milliseconds to wait for Android to detach active transports.",
    ),
) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = _route(engine, "network_offline", verify=verify, timeout_ms=timeout_ms)
        _emit(result, fmt)
        _exit_unless_ok(
            result,
            ExitCode.DEVICE,
            code="network_verification_failed",
            hint="Inspect `aua network status`, then retry or run `aua network restore`.",
        )

    _run(ctx, go)


@network_app.command("restore")
def network_restore_cmd(
    ctx: typer.Context,
    timeout_ms: int = typer.Option(
        15_000,
        "--timeout",
        min=0,
        help="Milliseconds to wait for the saved controls and connectivity to return.",
    ),
) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = _route(engine, "network_restore", timeout_ms=timeout_ms)
        _emit(result, fmt)
        _exit_unless_ok(
            result,
            ExitCode.DEVICE,
            code="network_restore_failed",
            hint="The restore point was retained; inspect `aua network status` and retry.",
        )

    _run(ctx, go)


network_profile_app = typer.Typer(help="Apply one reversible network condition at a time.")
network_app.add_typer(network_profile_app, name="profile")


@network_profile_app.command("list")
def network_profile_list_cmd(ctx: typer.Context) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.network_profile_list(), fmt)

    _run(ctx, go)


@network_profile_app.command("status")
def network_profile_status_cmd(ctx: typer.Context) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.network_profile_status(), fmt)

    _run(ctx, go)


@network_profile_app.command("apply")
def network_profile_apply_cmd(
    ctx: typer.Context,
    profile: str = typer.Argument(
        ...,
        help="wifi-only | cellular-only | slow | lossy",
    ),
    loss_percent: float = typer.Option(
        10.0,
        "--loss-percent",
        min=0.1,
        max=100.0,
        help="Packet loss for the lossy profile (rootable emulator required).",
    ),
    timeout_ms: int = typer.Option(
        15_000,
        "--timeout",
        min=0,
        help="Milliseconds to wait for the requested condition to verify.",
    ),
) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = engine.network_profile_apply(
            profile,
            loss_percent=loss_percent,
            timeout_ms=timeout_ms,
        )
        _emit(result, fmt)
        _exit_unless_ok(
            result,
            ExitCode.DEVICE,
            code="network_profile_verification_failed",
            hint="Inspect `aua network profile status`, then restore before retrying.",
        )

    _run(ctx, go)


@network_profile_app.command("restore")
def network_profile_restore_cmd(
    ctx: typer.Context,
    timeout_ms: int = typer.Option(
        20_000,
        "--timeout",
        min=0,
        help="Milliseconds to wait for the original conditions to return.",
    ),
) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = engine.network_profile_restore(timeout_ms=timeout_ms)
        _emit(result, fmt)
        _exit_unless_ok(
            result,
            ExitCode.DEVICE,
            code="network_profile_restore_failed",
            hint="The restore point was retained; inspect profile status and retry.",
        )

    _run(ctx, go)


media_app = typer.Typer(help="Push media into the device gallery (Maestro addMedia).")
app.add_typer(media_app, name="media")


@media_app.command("add")
def media_add_cmd(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Local image/video file to push."),
    remote_dir: str | None = typer.Option(
        None,
        "--dir",
        help="Target folder override; the selected platform chooses its default when omitted.",
    ),
) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.media_add(path, remote_dir=remote_dir), fmt)

    _run(ctx, go)


mic_app = typer.Typer(
    help="Inject PCM audio into an Android Emulator microphone.",
    no_args_is_help=True,
)
app.add_typer(mic_app, name="mic")


def _mic_control_target(
    *,
    ident: str | None,
    by: str | None,
    rid: str | None,
    text: str | None,
    desc: str | None,
    index: int | None,
    first: bool,
) -> tuple[int | None, dict[str, Any] | None]:
    """Build one optional control target with the same ambiguity rules as MCP."""

    direct_selectors = [value for value in (rid, text, desc) if value is not None]
    if len(direct_selectors) > 1 or (direct_selectors and (ident is not None or by is not None)):
        raise UsageError(
            "microphone control accepts only one id/rid/text/desc target",
            hint="Pass one fresh id or one stable selector; omit all four for audio-only input.",
        )
    selector = _selector(
        ident=ident,
        by=by,
        rid=rid,
        text=text,
        desc=desc,
        index=index,
        first=first,
    )
    if selector is None and (index is not None or first):
        raise UsageError(
            "--index/--first needs a microphone control selector",
            hint="Pass one of --rid/--text/--desc (or --by), or remove the modifier.",
        )
    return _element_id(ident, selector), selector


@mic_app.command("inject", cls=AnalyzeCommand)
def mic_inject_cmd(
    ctx: typer.Context,
    path: str = typer.Argument(..., metavar="PCM-WAV", help="Host PCM WAV file to inject."),
    ident: str | None = typer.Argument(
        None,
        metavar="[CONTROL-ID]",
        help="Optional hold/toggle control id (or a --by selector value).",
    ),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    control_mode: str = typer.Option(
        "hold",
        "--control-mode",
        metavar="hold|toggle",
        help="Target behavior: push-to-talk hold (default), or one tap to start and one to stop.",
    ),
    pre_roll_ms: int = typer.Option(
        250, "--pre-roll-ms", min=0, help="Wait this long after control start before audio."
    ),
    post_roll_ms: int = typer.Option(
        250, "--post-roll-ms", min=0, help="Wait this long after audio drains before control stop."
    ),
    observe: bool = typer.Option(
        True, "--observe/--no-observe", help="Also return the post-action screen."
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the post-action screenshot; bare flag uses a timestamped path.",
        show_default=False,
    ),
) -> None:
    """Inject U8/S16 PCM WAV audio with an optional hold or toggle control."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        element_id, selector = _mic_control_target(
            ident=ident,
            by=by,
            rid=rid,
            text=text,
            desc=desc,
            index=index,
            first=first,
        )
        # Resolve in the caller's cwd before daemon routing; a warm daemon can have a different
        # cwd and must never reinterpret a relative path as a different audio file.
        mic = engine.platform.capability("microphone")

        normalized_mode = mic.validate_control_mode(
            control_mode, has_target=element_id is not None or selector is not None
        )
        resolved_path = str(mic.inspect_pcm_wav(path).path)
        _emit(
            _route(
                engine,
                "mic_inject",
                wav_path=resolved_path,
                element_id=element_id,
                selector=selector,
                control_mode=normalized_mode,
                pre_roll_ms=pre_roll_ms,
                post_roll_ms=post_roll_ms,
                observe=observe,
                with_image=_annotate_arg(with_image),
            ),
            fmt,
        )

    _run(ctx, go)


@mic_app.command("speak", cls=AnalyzeCommand)
def mic_speak_cmd(
    ctx: typer.Context,
    speech: str = typer.Argument(..., metavar="TEXT", help="Text for macOS say to synthesize."),
    ident: str | None = typer.Argument(
        None,
        metavar="[CONTROL-ID]",
        help="Optional hold/toggle control id (or a --by selector value).",
    ),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    control_mode: str = typer.Option(
        "hold",
        "--control-mode",
        metavar="hold|toggle",
        help="Target behavior: push-to-talk hold (default), or one tap to start and one to stop.",
    ),
    voice: str | None = typer.Option(None, "--voice", help="Installed macOS say voice name."),
    rate: int | None = typer.Option(None, "--rate", min=1, help="Speech rate in words per minute."),
    pre_roll_ms: int = typer.Option(
        250, "--pre-roll-ms", min=0, help="Wait this long after control start before speech."
    ),
    post_roll_ms: int = typer.Option(
        250, "--post-roll-ms", min=0, help="Wait this long after speech drains before control stop."
    ),
    observe: bool = typer.Option(
        True, "--observe/--no-observe", help="Also return the post-action screen."
    ),
    with_image: str | None = typer.Option(
        None,
        "--with-image",
        metavar="[PATH]",
        help="Also save the post-action screenshot; bare flag uses a timestamped path.",
        show_default=False,
    ),
) -> None:
    """Synthesize speech, then inject it with an optional hold or toggle control."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        element_id, selector = _mic_control_target(
            ident=ident,
            by=by,
            rid=rid,
            text=text,
            desc=desc,
            index=index,
            first=first,
        )
        mic = engine.platform.capability("microphone")

        normalized_mode = mic.validate_control_mode(
            control_mode, has_target=element_id is not None or selector is not None
        )
        _emit(
            _route(
                engine,
                "mic_speak",
                text=speech,
                element_id=element_id,
                selector=selector,
                control_mode=normalized_mode,
                voice=voice,
                rate=rate,
                pre_roll_ms=pre_roll_ms,
                post_roll_ms=post_roll_ms,
                observe=observe,
                with_image=_annotate_arg(with_image),
            ),
            fmt,
        )

    _run(ctx, go)


record_app = typer.Typer(help="Native screen recording with lifecycle and coverage metadata.")
app.add_typer(record_app, name="record")


@record_app.command("start")
def record_start_cmd(
    ctx: typer.Context,
    remote: str | None = typer.Option(
        None,
        "--remote",
        help="Target path prefix; Android allocates an owned native-segment directory.",
    ),
) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "record_start", path=remote), fmt)

    _run(ctx, go)


@record_app.command("stop")
def record_stop_cmd(
    ctx: typer.Context,
    path: str = typer.Argument(
        ...,
        help="Playable MP4 path. Android also retains PATH.segments/ and PATH.recording.json; multiple segments require host ffmpeg.",
    ),
) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        # Resolve in the caller's cwd. A warm daemon may have been launched from a
        # different directory and must not save the recording there.
        requested = Path(path).expanduser().absolute()
        local_path = str(requested.parent.resolve() / requested.name)
        result = _route(engine, "record_stop", local_path=local_path)
        _emit(result, fmt)
        _exit_unless_ok(
            result,
            ExitCode.DEVICE,
            code="recording_coverage_failed",
            hint="Evidence was collected; inspect the recording manifest for missing coverage.",
        )

    _run(ctx, go)


journal_app = typer.Typer(
    help="What AuA has been doing on this host, read from its own command journal.",
    no_args_is_help=True,
)
app.add_typer(journal_app, name="journal")


@journal_app.command("stats")
def journal_stats_cmd(
    ctx: typer.Context,
    days: float | None = typer.Option(None, "--days", help="Only the last N days."),
    only: str | None = typer.Option(
        None, "--only", help="Only one platform: android, ios, ios-device or web."
    ),
) -> None:
    """Calls, failure rate, error codes, slow commands and usage mistakes per surface.

    Web is split by attachment: dedicated (AuA's own Chrome), extension and cdp.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .journal_stats import summarize

        summary = summarize(engine.config.cache.dir, platform=only, days=days)
        typer.echo(json.dumps(summary, indent=2, ensure_ascii=False))

    _run(ctx, go)


report_app = typer.Typer(
    help=(
        "Evidence pages for people: the guide, the video player and image viewer, and "
        "publishing to Drophere."
    ),
    no_args_is_help=True,
)
app.add_typer(report_app, name="report")


@report_app.command("guide")
def report_guide_cmd() -> None:
    """How to turn a run's recording and screenshots into a page people can open."""
    from .report import guide

    typer.echo(guide())


@report_app.command("player")
def report_player_cmd(
    ctx: typer.Context,
    pages: list[str] = typer.Argument(
        ..., help="HTML pages; ones with neither a <video> nor an <img> are left alone."
    ),
) -> None:
    """Put the video player and image viewer into each page, before </body>; reruns replace it."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .report import add_player

        typer.echo(json.dumps(add_player(pages), indent=2, ensure_ascii=False))

    _run(ctx, go)


@report_app.command("publish")
def report_publish_cmd(
    ctx: typer.Context,
    folder: str = typer.Argument(..., help="Folder with index.html at the top; dot files are skipped."),
    ttl: str | None = typer.Option(
        None, "--ttl", help="Expiry such as 24h or 7d (default 7d). Needs a Drophere API key."
    ),
    allow_domain: list[str] = typer.Option(
        [], "--allow-domain", help="Only people with an email at this domain can open it. Repeatable."
    ),
    allow_email: list[str] = typer.Option(
        [], "--allow-email", help="Only this email address can open it. Repeatable."
    ),
    slug: str | None = typer.Option(
        None, "--slug", help="Publish a new version at this existing link; its expiry stays."
    ),
) -> None:
    """Publish the folder to Drophere, then check the link, the expiry and who can open it.

    With an allow-list, access is set before anything is uploaded. Without a Drophere API key
    (DROPHERE_API_KEY or ~/.drophere/credentials) the page is public and expires after 24 hours.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .report import publish

        result = publish(
            folder, ttl=ttl, allow_domains=allow_domain, allow_emails=allow_email, slug=slug
        )
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))
        _exit_unless_ok(
            {**result, "detail": "published, but the check found a problem"},
            ExitCode.ASSERTION,
            code="publish_unverified",
            hint="Read anonymous_status, visibility and failed before sharing the link.",
        )

    _run(ctx, go)


clock_app = typer.Typer(help="Device clock (Maestro travel).")
app.add_typer(clock_app, name="clock")


@clock_app.command("set")
def clock_set_cmd(
    ctx: typer.Context,
    ms: int | None = typer.Option(None, "--ms", help="Unix timestamp in milliseconds."),
    restore: bool = typer.Option(
        False,
        "--restore",
        help="Restore the wall clock saved by the last `clock set` (undo time travel).",
    ),
) -> None:
    """Set the device clock (emulator/rooted). Invalidates auth tokens — always restore.

    One-shot tests only (e.g. >30-day notification expiry). After asserting, run
    ``aua clock restore`` (or ``aua clock set --restore``) so the app can talk to APIs again.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.clock_set(timestamp_ms=ms, restore=restore), fmt)

    _run(ctx, go)


@clock_app.command("restore")
def clock_restore_cmd(ctx: typer.Context) -> None:
    """Restore the device wall clock saved by the last ``clock set``."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.clock_set(restore=True), fmt)

    _run(ctx, go)


@app.command()
def orient(ctx: typer.Context) -> None:
    """What the tool already knows about the foreground app (playbook, deeplinks, recipes).

    This is the orientation blob ``daemon start`` prints. It is worth reading once per
    session and is pure noise afterwards, so it lives here too — start the daemon with
    ``--quiet`` and call this when you actually want it.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "orient"), fmt)

    _run(ctx, go)


dashboard_app = typer.Typer(
    help="Persistent browser dashboard: start, status, open, QR, stop, or foreground run.",
    invoke_without_command=True,
    no_args_is_help=False,
)
app.add_typer(dashboard_app, name="dashboard")


def _dashboard_access(
    cfg: Any, *, port: int | None, lan: bool | None, hostname: str | None, auth: bool | None
) -> tuple[int | None, bool, str | None, bool]:
    """Merge the access flags over ``dashboard`` config; an explicit flag always wins.

    The flags are tri-state on purpose: ``None`` means "not typed", which is the only way
    to tell ``--auth`` from a default that happens to agree with it.
    """
    defaults = cfg.dashboard
    name = defaults.name if hostname is None else hostname
    name = (name or "").strip() or None
    if lan is False and hostname is None:
        # --local means loopback. A name nobody typed must not drag the bind back onto the
        # network; a name the caller *did* type alongside --local is a contradiction, and
        # is left intact so start_service can say so.
        name = None
    return (
        defaults.port if port is None else port,
        (defaults.lan or bool(name)) if lan is None else lan,
        name,
        defaults.auth if auth is None else auth,
    )


def _dashboard_start(
    ctx: typer.Context,
    *,
    serial: str | None,
    grid: bool,
    port: int | None,
    lan: bool | None,
    hostname: str | None,
    auth: bool | None,
    open_browser: bool,
    poll_ms: int,
) -> None:
    from . import dashboard as dash

    opts = _opts(ctx)
    cfg = opts.load()
    if serial:
        cfg.device.serial = serial
    port, lan, hostname, auth = _dashboard_access(
        cfg, port=port, lan=lan, hostname=hostname, auth=auth
    )
    try:
        result = dash.start_service(
            cfg,
            serial=serial,
            port=port,
            poll_ms=poll_ms,
            grid=grid,
            lan=lan,
            hostname=hostname,
            auth=auth,
            explicit_config=opts.config,
            profile=opts.profile,
            platform=opts.platform,
        )
        if open_browser:
            import webbrowser

            result["opened"] = bool(webbrowser.open(str(result["access_url"])))
        _echo_json(result, opts.fmt())
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@dashboard_app.callback(invoke_without_command=True)
def dashboard_cmd(
    ctx: typer.Context,
    serial: str | None = typer.Option(
        None, "--serial", help="Pin the detail view to one device serial."
    ),
    grid: bool = typer.Option(
        True,
        "--grid/--detail",
        help="Start with the live device grid (default); --detail focuses the first device.",
    ),
    port: int | None = typer.Option(
        None,
        "--port",
        help="Dedicated exact dashboard port; never shifts if occupied (default 48765, or 80 with --name).",
    ),
    lan: bool | None = typer.Option(
        None,
        "--lan/--local",
        help="--lan serves every interface, --local serves loopback only. Default comes from `dashboard.lan`.",
    ),
    hostname: str | None = typer.Option(
        None,
        "--name",
        help="mDNS hostname to publish; `aua` serves http://aua.local/ and implies --lan. Pass `--name "
        "` to publish nothing. Default comes from `dashboard.name`.",
    ),
    auth: bool | None = typer.Option(
        None,
        "--auth/--no-auth",
        help="--auth requires an access token on network access; --no-auth serves the LAN with no token, so anything that can reach the port gets full device control. Default comes from `dashboard.auth`.",
    ),
    open_browser: bool = typer.Option(
        True, "--open/--no-open", help="Open the detached dashboard in your default browser."
    ),
    poll_ms: int = typer.Option(500, "--poll-ms", help="Browser live-frame poll interval."),
) -> None:
    """Start the persistent dashboard (compatibility alias for ``dashboard start``)."""
    if ctx.invoked_subcommand is not None:
        return
    _dashboard_start(
        ctx,
        serial=serial,
        grid=grid,
        port=port,
        lan=lan,
        hostname=hostname,
        auth=auth,
        open_browser=open_browser,
        poll_ms=poll_ms,
    )


@dashboard_app.command("start")
def dashboard_start_cmd(
    ctx: typer.Context,
    serial: str | None = typer.Option(None, "--serial", help="Pin detail to one device."),
    grid: bool = typer.Option(True, "--grid/--detail", help="Grid or one-device detail view."),
    port: int | None = typer.Option(
        None, "--port", help="Dedicated exact dashboard port (default 48765, or 80 with --name)."
    ),
    lan: bool | None = typer.Option(
        None,
        "--lan/--local",
        help="--lan serves every interface, --local serves loopback only. Default comes from `dashboard.lan`.",
    ),
    hostname: str | None = typer.Option(
        None,
        "--name",
        help="mDNS hostname to publish; `aua` serves http://aua.local/ and implies --lan. Pass `--name "
        "` to publish nothing. Default comes from `dashboard.name`.",
    ),
    auth: bool | None = typer.Option(
        None,
        "--auth/--no-auth",
        help="--auth requires an access token on network access; --no-auth serves the LAN with no token, so anything that can reach the port gets full device control. Default comes from `dashboard.auth`.",
    ),
    open_browser: bool = typer.Option(
        True, "--open/--no-open", help="Open the dashboard after ensuring it is running."
    ),
    poll_ms: int = typer.Option(500, "--poll-ms", help="Browser live-frame poll interval."),
) -> None:
    """Start once in the background; repeated calls reuse the same dashboard."""
    _dashboard_start(
        ctx,
        serial=serial,
        grid=grid,
        port=port,
        lan=lan,
        hostname=hostname,
        auth=auth,
        open_browser=open_browser,
        poll_ms=poll_ms,
    )


@dashboard_app.command("status")
def dashboard_status_cmd(
    ctx: typer.Context,
    port: int | None = typer.Option(
        None, "--port", help="Dedicated dashboard port (default: the running dashboard's)."
    ),
) -> None:
    """Show process, network scope, and authenticated phone URLs."""
    from . import dashboard as dash

    opts = _opts(ctx)
    _echo_json(dash.service_status(opts.load(), port=port), opts.fmt())


@dashboard_app.command("open")
def dashboard_open_cmd(
    ctx: typer.Context,
    port: int | None = typer.Option(
        None, "--port", help="Dedicated dashboard port (default: the running dashboard's)."
    ),
) -> None:
    """Open the already-running dashboard in the default browser."""
    from . import dashboard as dash

    opts = _opts(ctx)
    try:
        _echo_json(dash.open_service(opts.load(), port=port), opts.fmt())
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@dashboard_app.command("qr")
def dashboard_qr_cmd(
    ctx: typer.Context,
    port: int | None = typer.Option(
        None, "--port", help="Dedicated dashboard port (default: the running dashboard's)."
    ),
    output: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        dir_okay=False,
        help="PNG destination (default: the private AuA cache).",
    ),
    open_image: bool = typer.Option(
        True,
        "--open/--no-open",
        help="Open the generated QR image after writing it.",
    ),
) -> None:
    """Generate the authenticated phone-access QR for a running LAN dashboard."""
    import webbrowser

    from . import dashboard as dash

    opts = _opts(ctx)
    try:
        result = dash.create_access_qr(opts.load(), port=port, output=output)
        if open_image:
            result["opened"] = bool(webbrowser.open(Path(result["path"]).as_uri()))
        _echo_json(result, opts.fmt())
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@dashboard_app.command("stop")
def dashboard_stop_cmd(
    ctx: typer.Context,
    port: int | None = typer.Option(
        None, "--port", help="Dedicated dashboard port (default: the running dashboard's)."
    ),
) -> None:
    """Stop the owned background dashboard without touching another port owner."""
    from . import dashboard as dash

    opts = _opts(ctx)
    try:
        _echo_json(dash.stop_service(opts.load(), port=port), opts.fmt())
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@dashboard_app.command("run")
def dashboard_run_cmd(
    ctx: typer.Context,
    serial: str | None = typer.Option(None, "--serial", help="Pin detail to one device."),
    grid: bool = typer.Option(True, "--grid/--detail", help="Grid or one-device detail view."),
    port: int | None = typer.Option(
        None, "--port", help="Exact foreground dashboard port (default 48765, or 80 with --name)."
    ),
    lan: bool | None = typer.Option(
        None,
        "--lan/--local",
        help="--lan serves every interface, --local serves loopback only. Default comes from `dashboard.lan`.",
    ),
    hostname: str | None = typer.Option(
        None,
        "--name",
        help="mDNS hostname to publish; `aua` serves http://aua.local/ and implies --lan. Pass `--name "
        "` to publish nothing. Default comes from `dashboard.name`.",
    ),
    auth: bool | None = typer.Option(
        None,
        "--auth/--no-auth",
        help="--auth requires an access token on network access; --no-auth serves the LAN with no token, so anything that can reach the port gets full device control. Default comes from `dashboard.auth`.",
    ),
    open_browser: bool = typer.Option(
        True, "--open/--no-open", help="Open the page in your default browser."
    ),
    poll_ms: int = typer.Option(500, "--poll-ms", help="Browser live-frame poll interval."),
) -> None:
    """Run in the foreground for debugging; Ctrl-C stops it."""
    import secrets

    from . import dashboard as dash

    opts = _opts(ctx)
    cfg = opts.load()
    port, lan, hostname, auth = _dashboard_access(
        cfg, port=port, lan=lan, hostname=hostname, auth=auth
    )
    try:
        if hostname:
            hostname = dash.bonjour.normalise_hostname(hostname)
        if port is None:
            port = 80 if hostname else dash.DEFAULT_DASHBOARD_PORT
            if port != dash.DEFAULT_DASHBOARD_PORT and not dash._can_bind(
                "0.0.0.0" if lan else "127.0.0.1", port
            ):
                port = dash.DEFAULT_DASHBOARD_PORT
        require_auth = bool(lan and auth)
        token = secrets.token_urlsafe(32) if require_auth else None
        if lan:
            urls = dash._service_urls(port=port, lan=True, access_token=token)
            _echo_json({"ok": True, "action": "dashboard-run", **urls}, opts.fmt())
        dash.run(
            serial=serial,
            port=port,
            config=cfg,
            open_browser=open_browser,
            poll_ms=poll_ms,
            grid=grid,
            block=True,
            bind_host="0.0.0.0" if lan else "127.0.0.1",
            exact_port=True,
            require_auth=require_auth,
            access_token=token,
            hostname=hostname,
        )
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


@app.command()
def daemon(
    ctx: typer.Context,
    action: str = typer.Argument(..., help="start|stop|status|reap."),
    quiet: bool = typer.Option(
        False,
        "--quiet",
        "-q",
        help="On start, skip the app orientation blob (get it later with `aua orient`).",
    ),
    stop_all: bool = typer.Option(
        False,
        "--all",
        help=(
            "On stop, stop every live daemon, including the per-serial ones an unpinned "
            "`daemon stop` cannot reach."
        ),
    ),
) -> None:
    """Manage the optional warm-state daemon (§10)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        a = action.lower()
        try:
            from . import daemon as daemon_mod
        except Exception as exc:
            raise UsageError(
                "daemon support is not available in this build",
                hint="The optional daemon module could not be imported.",
            ) from exc
        cfg = engine.config
        sole = engine.platform.single_target_id
        if sole and not daemon_mod.effective_serial(cfg):
            # Every other command talks to the daemon of the only target there is; so does this one.
            cfg = cfg.model_copy(deep=True)
            cfg.device.serial = sole
        if a == "start":
            started = daemon_mod.start(cfg) or {}
            detail = daemon_mod.status(cfg)
            # Report the daemon's OBSERVED state, not a flat ok=True: a child that dies at
            # startup (a bad config slice is enough) left agents believing they had warm
            # state while every later command silently paid the full device attach cost.
            running = bool(detail.get("running")) or daemon_mod.is_running(cfg)
            out: dict[str, Any] = {
                "ok": running,
                "action": "daemon-start",
                "detail": detail,
            }
            if not running:
                out["error"] = {
                    "code": "daemon_not_started",
                    "message": f"the daemon did not come up ({started.get('status') or 'unknown'})",
                    "hint": (
                        "Commands still work, they just pay full device attach cost each "
                        f"time. The child's traceback is in {cfg.cache.dir}/daemon.log."
                    ),
                }
            # Best-effort: surface what we already know about the foreground app, so an
            # agent that starts the daemon first immediately sees the map + top gotos.
            if daemon_mod.is_running(cfg) and not quiet:
                try:
                    out["orientation"] = _route(engine, "orient")
                except Exception:  # noqa: BLE001 - orientation is purely advisory
                    logger.debug("daemon-start orientation unavailable")
            elif quiet:
                out["hint"] = "orientation suppressed; run `aua orient` for the app playbook"
        elif a == "stop":
            if stop_all:
                # The only command that ends every daemon whatever it is named. Kept explicit
                # rather than made the default for a bare `stop`: agents run concurrently, one
                # warm daemon per emulator, and stopping a colleague's device by omission
                # would be worse than the trap this replaces.
                out = {"action": "daemon-stop", **daemon_mod.stop_all(cfg)}
            else:
                result = daemon_mod.stop(cfg)
                # Emit what `stop` actually returned. It reports `status` and
                # `others_still_running` precisely so a caller can learn it signalled a socket
                # nobody uses; hard-coding `{"ok": True}` over the top of that is what closed
                # the loop behind the skew refusal, whose hint said to run exactly this.
                survivors = result.get("others_still_running") or []
                stopped = result.get("status") == "stopped"
                pinned = bool(daemon_mod.effective_serial(cfg))
                out = {
                    "ok": result.get("status") in {"stopped", "not_running"}
                    and (pinned or not survivors),
                    "action": "daemon-stop",
                    **result,
                }
                if not stopped and survivors:
                    commands = [
                        daemon_mod.describe_socket(sock)["stop_command"] for sock in survivors
                    ]
                    out["error"] = {
                        "code": "daemon_not_stopped",
                        "message": (
                            f"nothing was listening on {result.get('socket')}, and "
                            f"{len(survivors)} daemon(s) are still serving other sockets"
                        ),
                        "hint": (
                            "A daemon started for a device lives on `daemon.sock.<serial>`, "
                            "which an unpinned stop cannot reach. Run "
                            + " ; ".join(f"`{c}`" for c in commands)
                            + " — or `aua daemon stop --all` for every one of them."
                        ),
                    }
        elif a == "status":
            detail = daemon_mod.status(cfg)
            # One key, one meaning, per payload. The top-level `running` used to be widened to
            # "any daemon on this host" while `detail.running` stayed scoped to this socket, so
            # a single answer read `running: true` over `running: false` — both true of their
            # own socket, and useless together. The concern that widening addressed was real (a
            # bare status said "not running" while routed commands were using
            # `daemon.sock.<serial>`), so it is answered under its own name instead:
            # `any_running` plus `daemons`, which names every live socket and its serial.
            #
            # `detail.running` keeps its scope because `daemon start` reads it to decide
            # whether the child it just spawned came up.
            out = {
                "ok": True,
                "action": "daemon-status",
                "running": bool(detail.get("running")),
                "socket": detail.get("socket"),
                "any_running": bool(detail.get("daemons")),
                "daemons": detail.get("daemons") or [],
                "detail": detail,
            }
        elif a == "reap":
            out = daemon_mod.reap(cfg)
        else:
            raise UsageError(f"unknown daemon action '{action}'", hint="start|stop|status|reap")
        indent = 2 if fmt is OutputFormat.pretty else None
        sep = None if indent else (",", ":")
        typer.echo(json.dumps(out, indent=indent, separators=sep, ensure_ascii=False, default=str))
        if out.get("ok") is False:
            raise typer.Exit(1)

    _run(ctx, go)


# --------------------------------------------------------------------------- config


config_app = typer.Typer(
    name="config",
    help="Inspect configuration, save credentials, or launch a configured command.",
    no_args_is_help=True,
)
app.add_typer(config_app, name="config")


class CredentialExecCommand(JournalCommand):
    """Keep the child argv boundary explicit before Click consumes the separator."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        ctx.meta["credential_exec_command"] = args[args.index("--") + 1 :] if "--" in args else None
        return super().parse_args(ctx, args)


@config_app.command("exec", cls=CredentialExecCommand)
def config_exec(
    ctx: typer.Context,
    command: list[str] = typer.Argument(
        ..., metavar="COMMAND [ARGS]...", help="Child command and arguments, after --."
    ),
    env_file: Path = typer.Option(Path(".env"), "--env-file", help="Exact host .env file to read."),
    require: list[str] = typer.Option(
        ...,
        "--require",
        metavar="NAME",
        help="Required environment variable name; repeat for each.",
    ),
    optional: list[str] = typer.Option(
        [],
        "--optional",
        metavar="NAME",
        help="Pass this variable too when it is set or in the .env file; never ask for it.",
    ),
    timeout: int = typer.Option(300, "--timeout", help="Private dialog timeout in seconds."),
    no_prompt: bool = typer.Option(
        False, "--no-prompt", help="Fail if a required credential is missing; never open a dialog."
    ),
) -> None:
    """Resolve required credentials, then launch COMMAND once automatically after Save.

    Existing nonempty process values win; only named variables are loaded from .env into
    the child. Missing values open a private host dialog. Cancellation prevents launch.
    Child text output is redacted. Wrapper errors can override the child's exit status;
    an error with started=true must not trigger a repeat of side effects.
    """
    import json

    from .credential_exec import run_with_credentials

    if command != ctx.meta.get("credential_exec_command"):
        typer.echo(
            json.dumps(
                {
                    "ok": False,
                    "status": "error",
                    "started": False,
                    "error": {
                        "code": "credential_command_separator_required",
                        "message": "Put -- before the child command and its arguments.",
                    },
                }
            ),
            err=True,
        )
        raise typer.Exit(2)
    result, exit_code = run_with_credentials(
        command, required=require, env_file=env_file, timeout_s=timeout, prompt=not no_prompt,
        optional=optional,
    )
    if not result.get("started") or result.get("error"):
        typer.echo(json.dumps(result, ensure_ascii=False, separators=(",", ":")), err=True)
    if exit_code:
        raise typer.Exit(exit_code)


@config_app.command("secret")
def config_secret(
    name: str = typer.Argument(..., help="Environment variable name, never its secret value."),
    env_file: Path = typer.Option(Path(".env"), "--env-file", help="Host .env file to update."),
    replace: bool = typer.Option(
        False, "--replace", help="Ask for a replacement even when a nonempty value is saved."
    ),
    timeout: int = typer.Option(300, "--timeout", help="Seconds to leave the private dialog open."),
) -> None:
    """Open a private Save/Cancel dialog and return JSON status without the secret.

    No device or session is required. The dialog opens on this host. Saving .env does not
    load it into AuA or the shell; the consuming program must load that file as data.
    """
    import json

    from .credentials import request_secret

    # Keep this host operation outside _run, Engine, the daemon, and device evidence.
    result = request_secret(name, env_file, replace=replace, timeout_s=timeout)
    typer.echo(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    if not result.get("ok"):
        raise typer.Exit(130 if result.get("status") == "cancelled" else 1)


@config_app.command("init")
def config_init(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", help="Overwrite an existing config file."),
) -> None:
    """Write a commented default config to the user config path."""
    path = user_config_path()
    try:
        if path.exists() and not force:
            typer.echo(f"config already exists at {path} (use --force to overwrite)")
            raise typer.Exit(ExitCode.OK)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(default_config_yaml(), encoding="utf-8")
    except typer.Exit:
        raise
    except OSError as exc:
        err = ConfigError(f"could not write config to {path}: {exc}")
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from exc
    typer.echo(str(path))


@config_app.command("show")
def config_show(
    ctx: typer.Context,
    effective: bool = typer.Option(
        False,
        "--effective",
        help="Print the merged config after precedence (default shows it too).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON instead of YAML."),
) -> None:
    """Print the merged, masked config (secrets never shown). YAML by default; ``--json``
    (or ``--format compact``) emits JSON. ``--effective`` is the default behaviour."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        import yaml

        data = engine.config.masked_dict()
        if as_json or fmt is OutputFormat.compact:
            sep = (",", ":") if fmt is OutputFormat.compact else None
            indent = None if fmt is OutputFormat.compact else 2
            typer.echo(json.dumps(data, indent=indent, separators=sep, ensure_ascii=False))
        else:
            typer.echo(yaml.safe_dump(data, sort_keys=False, default_flow_style=False).rstrip())

    _run(ctx, go)


@config_app.command("path")
def config_path(ctx: typer.Context) -> None:
    """Print the resolved config file path."""
    opts = _opts(ctx)
    if opts.config:
        typer.echo(str(opts.config))
        return
    project = find_project_config()
    typer.echo(str(project) if project is not None else str(user_config_path()))


# --------------------------------------------------------------------------- policy


@app.command("companions")
def companions_cmd(
    ctx: typer.Context,
    refresh: bool = typer.Option(False, "--refresh", help="Refresh local CLI metadata now."),
    details: bool = typer.Option(False, "--details", help="Include the model list and capabilities."),
) -> None:
    """Inspect cached local agent choices without opening a device or asking a model."""
    from . import companions

    if refresh:
        try:
            companions.refresh(force=True)
        except (OSError, ValueError):
            _echo_json({"status": "unavailable", "choices": {}}, _opts(ctx).fmt())
            raise typer.Exit(1) from None
    else:
        companions.warm_once()
    _echo_json(companions.status(details=details), _opts(ctx).fmt())


policy_app = typer.Typer(
    name="policy", help="Inspect the optional guarded local policy.", no_args_is_help=True
)
app.add_typer(policy_app, name="policy")


@policy_app.command("status")
def policy_status_cmd(ctx: typer.Context) -> None:
    """Report local config, dependency, artifact, hash, and warm-daemon readiness."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        from .daemon import policy_runtime_status

        _echo_json(policy_runtime_status(engine.config), fmt)

    _run(ctx, go)


# --------------------------------------------------------------------------- doctor


@app.command(name="lease")
def lease_cmd(
    ctx: typer.Context,
    action: str = typer.Argument(
        "list",
        metavar="ACTION",
        help="list|acquire|renew|release|transfer|accept|cancel-transfer",
    ),
    serial_arg: str | None = typer.Argument(
        None, metavar="[SERIAL_OR_TOKEN]", help="Device to act on, or a transfer token to accept."
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="On release: drop a lease this agent does not own (wedged device escape hatch).",
    ),
    replace_lease: bool = typer.Option(
        False,
        "--replace",
        help="On acquire: acknowledge cleaning and releasing this agent's previous device.",
    ),
) -> None:
    """Who is driving which emulator — and claim one for this agent.

    Parallel agents otherwise all land on "the only/first device" and silently drive each
    other's screens. A lease is claimed automatically by any command, so this is for
    reserving one up front (with `--needs`), inspecting who holds what, or handing one back
    early.

        aua lease list
        aua lease acquire --needs root,proxy
        aua lease release emulator-5554
        aua lease transfer emulator-5554     # returns a one-time token
        aua lease accept <token>              # run from the receiving agent
        aua lease cancel-transfer emulator-5554

    A lease ages out once its owning process is gone. It does NOT age out while that process
    is still alive — and an owner is stable for the life of the calling process, so a
    long-running orchestrator that touched a device keeps holding it (a warm daemon serving
    that device keeps the entry fresh). `aua emulator stop` drops the lease of every device
    it stops, and a lease holds an emulator's console port only while that console still
    answers. The sole exception to process-bound ageing is an explicitly pending transfer:
    its reservation survives a source crash for at most five minutes so the receiver can accept
    it. When a device is wedged, break it with
    `aua lease release <serial> --force`; `aua lease list` names the holder.

    `--owner` (or `$AUA_OWNER`) names the agent; otherwise it is derived and stable for the
    life of the calling process.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        from . import leases as lease_mod
        from .teardown import cleanup_complete as _lease_cleanup_complete

        cache = engine.config.lease.registry_dir
        platform_name = engine.platform.name
        owner = lease_mod.resolve_owner(_opts(ctx).owner)
        verb = (action or "list").strip().lower()

        if replace_lease and verb != "acquire":
            raise UsageError("--replace is only valid with `lease acquire`")
        if force and verb != "release":
            raise UsageError("--force is only valid with `lease release`")

        if verb == "list":
            live = {e["serial"]: e for e in lease_mod.list_leases(cache, platform=platform_name)}
            rows = []
            for d in engine.list_devices():
                held = live.get(d.serial)
                handoff = lease_mod.pending_handoff(held) if held else None
                rows.append(
                    {
                        "serial": d.serial,
                        "model": d.model,
                        "owner": held.get("owner") if held else None,
                        "idle_s": round(lease_mod.idle_seconds(held), 1) if held else None,
                        "app": held.get("app") if held else None,
                        "needs": held.get("needs") if held else None,
                        "role": held.get("role", "primary") if held else None,
                        "mine": lease_mod.entry_owned_by(held, owner),
                        "handoff_pending": bool(handoff),
                        "handoff_expires_in_s": (
                            max(0, int(float(handoff.get("expires") or 0) - time.time()))
                            if handoff
                            else None
                        ),
                    }
                )
            _echo_json({"owner": owner, "devices": rows}, fmt)
            return

        if verb == "acquire":
            with lease_mod.owner_transaction(cache, owner):
                # Claiming is device resolution, so it shares the exact path every command uses.
                # The positional target is more specific than an ambient config/env pin.
                if serial_arg:
                    engine.config.device.serial = serial_arg
                previous = lease_mod.held_by(cache, owner, platform=platform_name)
                engine._lease_allow_replacement = replace_lease
                try:
                    serial = engine._lease_device()
                finally:
                    engine._lease_allow_replacement = False
                if not serial:
                    raise DeviceError("no device was available to lease")
                replaced = [old_serial for old_serial in previous if old_serial != serial]
                resets: list[dict[str, Any]] = []
                if replaced:
                    # The new target is reserved first. Old targets remain leased until every
                    # durable device mutation is reset, so no other agent can inherit dirty state.
                    with contextlib.ExitStack() as cleanup_locks:
                        for locked_serial in sorted({serial, *replaced}):
                            cleanup_locks.enter_context(
                                lease_mod.device_transaction(
                                    cache,
                                    locked_serial,
                                    platform=platform_name,
                                )
                            )
                        if not lease_mod.renew(
                            cache,
                            serial,
                            owner=owner,
                            platform=platform_name,
                        ):
                            raise DeviceError(
                                f"the replacement reservation on {serial} changed before cleanup",
                                hint=(
                                    "The original lease was kept. Run `aua lease list`, then retry "
                                    "the replacement against a free target."
                                ),
                            )
                        for old_serial in replaced:
                            reset = engine.teardown_run(serial=old_serial, force=True)
                            resets.append({"serial": old_serial, "result": reset})
                        failed = [
                            item for item in resets if not _lease_cleanup_complete(item["result"])
                        ]
                        if failed:
                            if serial not in previous:
                                lease_mod.release(
                                    cache,
                                    serial,
                                    owner=owner,
                                    platform=platform_name,
                                )
                            raise DeviceError(
                                "the replacement device was reserved, but the previous device "
                                "could not be cleaned; the original lease was kept",
                                hint=(
                                    "Run `aua teardown status`, fix the reported cleanup failure, "
                                    "then retry the same `lease acquire … --replace` command."
                                ),
                            )
                        unreleased = [
                            old_serial
                            for old_serial in replaced
                            if not lease_mod.release(
                                cache,
                                old_serial,
                                owner=owner,
                                platform=platform_name,
                            )
                        ]
                        if unreleased:
                            raise DeviceError(
                                "cleaned but could not release previous lease(s): "
                                f"{', '.join(unreleased)}",
                                hint="Run `aua lease list`, then retry the replacement.",
                            )
                        if not lease_mod.promote_replacement(
                            cache,
                            serial,
                            owner=owner,
                            platform=platform_name,
                        ):
                            raise DeviceError(
                                f"{serial} is reserved but could not be promoted",
                                hint=(
                                    f"Resume with `aua lease acquire {serial} --replace`; the old "
                                    "device is already clean and no ordinary call will misroute."
                                ),
                            )
                payload = {
                    "ok": True,
                    "action": "lease-acquire",
                    "serial": serial,
                    "owner": owner,
                    "replaced": replaced,
                    "resets": resets,
                    "warning": (
                        f"cleaned and released previous lease(s): {', '.join(replaced)}"
                        if replaced
                        else None
                    ),
                }
            _echo_json(payload, fmt)
            return

        if verb == "transfer":
            target = serial_arg or engine.config.device.serial
            if not target:
                raise UsageError(
                    "`lease transfer` needs a serial",
                    hint="e.g. `aua lease transfer emulator-5554`.",
                )
            handoff = lease_mod.create_handoff(
                cache,
                target,
                owner=owner,
                platform=platform_name,
            )
            token = str(handoff["token"])
            _echo_json(
                {
                    "ok": True,
                    "action": "lease-transfer",
                    **handoff,
                    "accept_call": f"aua lease accept {token}",
                    "detail": (
                        "Pass the one-time token to the receiving agent. The device stays reserved "
                        "but frozen for the current owner until accept, cancel, or expiry."
                    ),
                },
                fmt,
            )
            return

        if verb == "cancel-transfer":
            target = serial_arg or engine.config.device.serial
            if not target:
                raise UsageError(
                    "`lease cancel-transfer` needs a serial",
                    hint="e.g. `aua lease cancel-transfer emulator-5554`.",
                )
            cancelled = lease_mod.cancel_handoff(
                cache,
                target,
                owner=owner,
                platform=platform_name,
            )
            if not cancelled:
                raise UsageError(
                    f"{target} has no pending handoff owned by this agent",
                    hint="Run `aua lease list` to confirm the current holder.",
                )
            _echo_json(
                {
                    "ok": True,
                    "action": "lease-cancel-transfer",
                    "serial": target,
                    "owner": owner,
                },
                fmt,
            )
            return

        if verb == "accept":
            if not serial_arg:
                raise UsageError(
                    "`lease accept` needs the one-time token",
                    hint="The current holder gets it from `aua lease transfer <serial>`.",
                )
            accepted = lease_mod.accept_handoff(
                cache,
                serial_arg,
                owner=owner,
                platform=platform_name,
            )
            _echo_json(
                {
                    "ok": True,
                    "action": "lease-accept",
                    **accepted,
                    "detail": (
                        "The lease now follows this agent process. Goal-session ownership was not "
                        "transferred."
                    ),
                },
                fmt,
            )
            return

        target = serial_arg or engine.config.device.serial
        if not target:
            raise UsageError(
                f"`lease {verb}` needs a serial",
                hint="e.g. `aua lease release emulator-5554`, or pass --serial.",
            )
        if verb == "renew":
            ok = lease_mod.renew(
                cache,
                target,
                owner=owner,
                platform=platform_name,
            )
            _echo_json({"ok": ok, "action": "lease-renew", "serial": target, "owner": owner}, fmt)
            if not ok:
                raise DeviceLeasedError(
                    f"{target} is not leased by {owner}",
                    hint="`aua lease list` shows the holder.",
                )
            return
        if verb == "release":
            # Handing the device back means handing it back *clean*. Releasing the lease and
            # then resetting it races the next acquirer; reset while it is still quarantined by
            # this lease, and keep the lease if cleanup fails.
            with lease_mod.device_transaction(cache, target, platform=platform_name):
                # One that only went quiet is still this agent's to give back clean.
                lease_mod.resume_idle(cache, target, owner=owner, platform=platform_name)
                owned = force or lease_mod.renew(
                    cache,
                    target,
                    owner=owner,
                    platform=platform_name,
                )
                if not owned and lease_mod.holder(cache, target, platform=platform_name) is None:
                    # Nothing to give back, and changes that others still own are not touched.
                    _echo_json(
                        {
                            "ok": True,
                            "action": "lease-release",
                            "serial": target,
                            "forced": False,
                            "detail": "nobody held this lease, so there was nothing to release",
                        },
                        fmt,
                    )
                    return
                if not owned:
                    raise DeviceLeasedError(
                        f"{target} is held by another agent",
                        hint=(
                            "An agent may only release its own lease. If a transfer is pending, "
                            f"cancel it first with `aua lease cancel-transfer {target}`. Use "
                            f"`aua lease release {target} --force` only for a known wedged run."
                        ),
                    )
                reset = engine.teardown_run(serial=target, force=True)
                if not _lease_cleanup_complete(reset):
                    raise DeviceError(
                        f"could not clean {target}; its lease was kept",
                        hint=(
                            "Run `aua teardown status`, fix the reported undo, then retry release."
                        ),
                    )
                # `--force` skips ownership only after operator-authorized cleanup.
                ok = lease_mod.release(
                    cache,
                    target,
                    owner=None if force else owner,
                    platform=platform_name,
                )
            _echo_json(
                {
                    "ok": ok,
                    "action": "lease-release",
                    "serial": target,
                    "forced": force,
                    "reset": reset.get("reports"),
                },
                fmt,
            )
            if not ok:
                raise DeviceError(
                    f"{target} was cleaned but its lease file could not be removed",
                    hint="Run `aua lease list`, then retry release.",
                )
            return
        raise UsageError(
            f"unknown lease action {verb!r}",
            hint=("Use list, acquire, renew, release, transfer, accept or cancel-transfer."),
        )

    _run(ctx, go)


@app.command(name="teardown")
def teardown_cmd(
    ctx: typer.Context,
    action: str = typer.Argument("status", metavar="ACTION", help="status|run|discard"),
    serial_arg: str | None = typer.Option(
        None, "--serial-target", help="Only this device (defaults to every dirty device)."
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Undo even while a holder looks live — for a device you know is yours.",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Say what would be undone without touching any device."
    ),
    keys: list[str] | None = typer.Option(
        None, "--key", help="Exact undo key to discard (repeatable)."
    ),
    reason: str = typer.Option("", "--reason", help="Why automatic recovery is being abandoned."),
    confirmed: bool = typer.Option(
        False,
        "--confirmed",
        help="Confirm discard: archive undo evidence without restoring the device.",
    ),
) -> None:
    """Show or undo persistent device changes AuA is still holding on your behalf.

    A proxy, an offline network, a moved clock and disabled animations all outlive the agent
    that set them: they are device-global settings, and an agent is a process that can be
    killed. Every such change is journalled with its undo, so it can be reversed by a later
    command, by a detached watchdog, or by hand here.

        aua teardown status                    # what is still pending, and on which device
        aua teardown run                       # undo everything no live agent still holds
        aua teardown run --serial-target emulator-5554 --force

    Changes on a device a live agent holds are reported, never undone — pulling a proxy out
    from under a running test is worse than leaving it set. `--force` overrides that for a
    device you know is yours.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        verb = (action or "status").strip().lower()
        if verb == "status":
            _emit(engine.teardown_status(), fmt)
            return
        if verb == "run":
            result = engine.teardown_run(serial=serial_arg, force=force, dry_run=dry_run)
            _emit(result, fmt)
            return
        if verb == "discard":
            if not serial_arg or force or dry_run:
                raise UsageError(
                    "discard needs --serial-target and does not accept --force or --dry-run"
                )
            _emit(
                engine.teardown_discard(
                    serial=serial_arg,
                    keys=list(keys or []),
                    reason=reason,
                    confirmed=confirmed,
                ),
                fmt,
            )
            return
        raise UsageError(
            f"unknown teardown action {verb!r}", hint="Use `status`, `run`, or `discard`."
        )

    _run(ctx, go)


@app.command()
def doctor(
    ctx: typer.Context,
    fix: bool = typer.Option(
        False,
        "--fix",
        help="Install the host tooling doctor finds missing, when the platform knows how "
        "(iOS: AXe through Homebrew, including the tap trust a current Homebrew needs). "
        "Host tooling only; a target is never touched.",
    ),
) -> None:
    """Check environment + provider availability (never prints secret values)."""
    opts = _opts(ctx)
    # doctor never fails on unavailable subsystems: a config error still surfaces, but
    # an unreachable device / missing provider deps must yield exit 0.
    try:
        engine = opts.engine()
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err

    fix_report: dict[str, Any] | None = None
    if fix:
        # A failed install is the one thing doctor does fail on: the caller asked for a
        # change and must not read "FAIL axe" on the next line as the fix having been tried.
        try:
            fix_report = engine.platform.doctor_fix()
        except AuaError as err:
            emit_error(err)
            raise typer.Exit(int(err.exit_code)) from err

    report = _build_doctor_report(engine)
    if fix_report is not None:
        report["fix"] = fix_report
    # Default to a readable report; emit machine JSON only when explicitly requested.
    explicit = (opts.format or "").lower()
    if explicit in {"json", "compact"}:
        import json

        sep = (",", ":") if explicit == "compact" else None
        indent = None if explicit == "compact" else 2
        typer.echo(json.dumps(report, indent=indent, separators=sep, ensure_ascii=False))
    else:
        typer.echo(_render_doctor_pretty(report))


def _build_doctor_report(engine: Engine) -> dict[str, Any]:
    checks: dict[str, Any] = {}

    try:
        checks.update(engine.platform.doctor_checks())
    except AuaError as exc:
        checks["platform"] = {"ok": False, "detail": exc.message}
    except Exception as exc:  # pragma: no cover - defensive
        checks["platform"] = {"ok": False, "detail": str(exc)}

    try:
        infos = engine.list_devices()
        checks["devices"] = {
            "ok": len(infos) > 0,
            "count": len(infos),
            "detail": [d.model_dump(mode="json") for d in infos] if infos else "no devices",
        }
        if not infos:
            if engine.platform.supports("virtual_devices"):
                checks["devices"]["hint"] = (
                    "No target attached — boot a virtual device with "
                    "`aua emulator start` (see `aua emulator list`)."
                )
            else:
                checks["devices"]["hint"] = (
                    f"No {engine.platform.name} target is available; connect one or configure "
                    "the selected platform plugin."
                )
    except AuaError as exc:
        checks["devices"] = {"ok": False, "detail": exc.message}
    except Exception as exc:  # pragma: no cover - defensive
        checks["devices"] = {"ok": False, "detail": str(exc)}

    # A device pointed at a proxy nobody owns is exactly what doctor is for: an arriving agent
    # runs `aua doctor`, not `aua proxy status --serial X` for a serial it has not thought about
    # yet. Read-only by contract (`proxy_survey` never heals), so sweeping serials the caller
    # did not name costs two adb reads each and mutates nothing.
    try:
        checks["proxy"] = engine.proxy_survey()
    except AuaError as exc:
        checks["proxy"] = {"ok": True, "detail": f"proxy state unavailable: {exc.message}"}
    except Exception as exc:  # pragma: no cover - defensive
        checks["proxy"] = {"ok": True, "detail": f"proxy state unavailable: {exc}"}

    checks["skills"] = _installed_skill_checks()

    # The optional local policy is configured in a different file from the one that installs its
    # runtime, so the two drift apart silently: on the host this was written for, `policy.mode` was
    # `advisory` and no MLX runtime existed in the environment `aua` runs from. Doctor said nothing.
    # Host-only and read-only: no model is loaded and no device is touched.
    try:
        from . import policy_doctor

        checks["policy"] = policy_doctor.policy_check(engine.config, factory=engine.factory)
    except Exception as exc:  # pragma: no cover - defensive
        checks["policy"] = {"ok": False, "detail": f"policy readiness unavailable: {exc}"}

    try:
        providers = engine.provider_status()
    except Exception as exc:  # pragma: no cover - defensive
        providers = {}
        checks["providers_error"] = str(exc)

    return {"checks": checks, "providers": providers}


# Where `install.sh` puts the user-level skill. Checked rather than rewritten: doctor
# reports, it does not mutate the user's agent configuration.
_CLAUDE_USER_SKILL = Path.home() / ".claude" / "skills" / "android-ui-analyser" / "SKILL.md"
# Backward-compatible test/extension seam for the original single-skill check.
_USER_SKILL = _CLAUDE_USER_SKILL
_CODEX_USER_SKILL = Path.home() / ".agents" / "skills" / "android-ui-analyser" / "SKILL.md"
_CODEX_LEGACY_USER_SKILL = (
    Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    / "skills"
    / "android-ui-analyser"
    / "SKILL.md"
)


def _installed_skill_check(path: Path | None = None) -> dict[str, Any]:
    """Is the *installed* SKILL.md still what ``guide.py`` renders?

    The pre-commit hook keeps the two in-repo copies in sync, but nothing syncs the copy
    agents actually load — ``~/.claude/skills/…`` only changes when someone re-runs
    ``install.sh``. Observed: a guide change was committed, both repo copies updated, and
    live agents kept reading a day-old skill for hours. Nothing anywhere reported it.

    The failure is silent by construction, which is why it belongs in ``doctor``: an agent
    following stale instructions does not error, it just uses flags that no longer exist and
    misses ones that do.
    """
    target = path or _USER_SKILL
    try:
        from . import guide as guide_mod

        expected = guide_mod.render_skill()
    except Exception as exc:  # pragma: no cover - defensive
        return {"ok": False, "detail": f"could not render the guide: {exc}"}

    if not target.is_file():
        return {
            "ok": True,  # not every install wants the user-level skill; absence is not breakage
            "detail": f"no user-level skill at {target} (plugin/project copies still apply)",
        }
    try:
        installed = target.read_text(encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "detail": f"unreadable: {exc}"}

    if installed == expected:
        return {"ok": True, "detail": f"{target} matches guide.py"}
    return {
        "ok": False,
        "detail": f"{target} is stale — agents are reading older instructions than this build",
        "hint": f"aua guide --emit-skill {target}",
    }


def _installed_skill_checks() -> dict[str, Any]:
    checks: dict[str, Any] = {
        "claude": _installed_skill_check(_CLAUDE_USER_SKILL),
        "codex": _installed_skill_check(_CODEX_USER_SKILL),
        "codex_legacy": _installed_skill_check(_CODEX_LEGACY_USER_SKILL),
    }
    checks["ok"] = all(bool(value.get("ok")) for value in checks.values())
    return checks


def _render_doctor_pretty(report: dict[str, Any]) -> str:
    def mark(ok: bool) -> str:
        return "OK  " if ok else "FAIL"

    lines: list[str] = ["aua doctor", "=========="]
    checks = report.get("checks", {})

    fix = report.get("fix")
    if isinstance(fix, dict):
        for item in fix.get("fixed") or []:
            lines.append(f"[FIX ] installed {item.get('tool', '?')}")
            for step in item.get("steps") or []:
                outcome = "ok" if step.get("ok") else f"failed: {step.get('detail')}"
                lines.append(f"               {step.get('command')} — {outcome}")
        for reason in fix.get("skipped") or []:
            lines.append(f"[FIX ] skipped: {reason}")

    platform = checks.get("platform", {})
    if platform:
        lines.append(
            f"[{mark(platform.get('ok', False))}] platform      {platform.get('detail', '')}"
        )
    adb = checks.get("adb")
    if adb:
        lines.append(f"[{mark(adb.get('ok', False))}] adb           {adb.get('detail', '')}")
    u2 = checks.get("uiautomator2")
    if u2:
        lines.append(f"[{mark(u2.get('ok', False))}] uiautomator2  {u2.get('detail', '')}")
    rendered = {"platform", "adb", "uiautomator2", "devices", "emulator", "proxy", "skills",
                "skill", "policy", "providers", "providers_error", "ok"}
    for name, check in checks.items():
        if name in rendered or not isinstance(check, dict) or "ok" not in check:
            continue
        lines.append(f"[{mark(bool(check['ok']))}] {name:<13} {check.get('detail', '')}")
        if check.get("hint"):
            lines.append(f"               hint: {check['hint']}")
    dev = checks.get("devices", {})
    dev_detail = dev.get("detail", "")
    if isinstance(dev_detail, list):
        dev_detail = (
            ", ".join(str(d.get("serial") or d.get("target_id") or "?") for d in dev_detail)
            or "(none)"
        )
    lines.append(f"[{mark(dev.get('ok', False))}] devices       {dev_detail}")
    if dev.get("hint"):
        lines.append(f"               hint: {dev['hint']}")
    emu = checks.get("emulator", {})
    if emu:
        detail = emu.get("detail", "")
        if isinstance(detail, dict):
            avds = detail.get("avds") or []
            running = detail.get("running") or []
            detail = (
                f"bin={detail.get('binary') or 'missing'}  avds={len(avds)}  running={len(running)}"
            )
        lines.append(f"[{mark(emu.get('ok', False))}] emulator      {detail}")

    proxy = checks.get("proxy", {})
    if proxy:
        detail = proxy.get("detail", "")
        lines.append(f"[{mark(proxy.get('ok', False))}] proxy         {detail}")
        if proxy.get("hint"):
            lines.append(f"               hint: {proxy['hint']}")

    skills = checks.get("skills", {})
    if not skills and checks.get("skill"):
        skills = {"claude": checks["skill"]}
    for name in ("claude", "codex", "codex_legacy"):
        skill = skills.get(name, {}) if isinstance(skills, dict) else {}
        if skill:
            lines.append(
                f"[{mark(skill.get('ok', False))}] skill:{name:<6} {skill.get('detail', '')}"
            )
            if skill.get("hint"):
                lines.append(f"               hint: {skill['hint']}")

    policy = checks.get("policy", {})
    if policy:
        lines.append(f"[{mark(policy.get('ok', False))}] policy        {policy.get('detail', '')}")
        if policy.get("cost"):
            lines.append(f"               {policy['cost']}")
        for entry in policy.get("providers", []) or []:
            # Named one per line even when unavailable: a configured provider that cannot run is
            # the finding, and summarising it away is how it read as "no providers at all".
            lines.append(
                f"               [{mark(bool(entry.get('ok', entry.get('runnable'))))}] "
                f"{str(entry.get('name', '?')):<14} {entry.get('reason', '')}"
            )
            if entry.get("remedy"):
                lines.append(f"                      fix: {entry['remedy']}")
        if policy.get("hint"):
            lines.append(f"               hint: {policy['hint']}")

    lines.append("")
    lines.append("Providers:")
    providers = report.get("providers", {})
    for kind in ("ocr", "detection", "grounding", "planner"):
        items = providers.get(kind, [])
        lines.append(f"  {kind}:")
        if not items:
            lines.append("    (none registered)")
            continue
        for item in items:
            chain = " *" if item.get("in_chain") else "  "
            lines.append(
                f"    [{mark(item.get('available', False))}]{chain} "
                f"{item.get('name', '?'):<14} {item.get('reason', '')}"
            )
    return "\n".join(lines)


# --------------------------------------------------------------------------- memory / map


def _resolve_package(engine: Engine, app_pkg: str | None) -> str:
    """Use ``--app`` if given, else detect the foreground package (needs a device)."""
    if app_pkg:
        return app_pkg
    pkg = engine.current_package()
    if not pkg:
        raise UsageError(
            "could not determine the foreground app",
            hint="Pass --app <package>, or attach a device so the current app can be detected.",
        )
    return pkg


def _active_map_context(
    engine: Engine,
    opts: GlobalOpts,
    store: AppMemoryStore,
    package: str,
    *,
    explicit_package: bool,
) -> str:
    """Resolve a context without making offline ``map --app`` require a device."""
    configured_serial = opts.serial or opts.load().device.serial
    if configured_serial:
        return store.load_session(configured_serial).active_context_id
    if not explicit_package:
        return store.load_session(engine.device.serial).active_context_id
    latest = store.latest_session(package)
    return latest.active_context_id if latest else DEFAULT_CONTEXT_ID


@app.command(name="map")
def map_cmd(
    ctx: typer.Context,
    app_pkg: str | None = typer.Option(None, "--app", help="Package to map (default: current)."),
    brief: bool = typer.Option(False, "--brief", help="Skeleton only (screens + routes)."),
    screen: str | None = typer.Option(None, "--screen", help="Drill into one screen."),
    depth: int | None = typer.Option(
        None, "--depth", help="Compatibility option; ignored by the flat logical outline."
    ),
    find: str | None = typer.Option(None, "--find", help="Just the route to a target goal."),
    audit: bool = typer.Option(
        False, "--audit", help="Find ambiguous names/routes and research questions."
    ),
    audit_summary: bool = typer.Option(
        False,
        "--summary",
        help="With --audit, emit token-cheap issue/research counts instead of every issue.",
    ),
    context: str | None = typer.Option(
        None, "--context", help="Show/audit one feature-flag context."
    ),
    all_contexts: bool = typer.Option(False, "--all-contexts", help="Show every recorded context."),
    as_json: bool = typer.Option(False, "--json", help="Emit JSON instead of the text tree."),
) -> None:
    """Print the app's known layout from memory (screens, key elements, routes)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        opts = _opts(ctx)
        store = AppMemoryStore.from_config(opts.load())
        pkg = _resolve_package(engine, app_pkg)
        app_map = store.load(pkg) or AppMap(package=pkg)
        selected_context = context or _active_map_context(
            engine,
            opts,
            store,
            pkg,
            explicit_package=app_pkg is not None,
        )
        if context and context not in app_map.contexts:
            raise UsageError(
                f"unknown map context: {context}",
                hint="Use `aua map --all-contexts --json` to list recorded contexts.",
            )
        compact = fmt is OutputFormat.compact
        if audit_summary and not audit:
            raise UsageError("--summary requires --audit", hint="Run `aua map --audit --summary`.")
        if audit:
            result = audit_map(app_map, context_id=None if all_contexts else selected_context)
            audit_payload = result.model_dump(mode="json")
            tasks = ReconciliationStore(store).plan(
                pkg, context_id=None if all_contexts else selected_context
            )
            audit_payload["research_tasks"] = [task.model_dump(mode="json") for task in tasks]
            if audit_summary:
                summary = summarize_audit(result, research_tasks=tasks)
                if as_json or compact or fmt is OutputFormat.json:
                    typer.echo(
                        json.dumps(
                            summary,
                            indent=None if compact else 2,
                            separators=(",", ":") if compact else None,
                            ensure_ascii=False,
                        )
                    )
                else:
                    counts = summary["issues"]
                    severities = counts["by_severity"]
                    typer.echo(f"# Map audit summary: {pkg} [{selected_context}]")
                    typer.echo(
                        f"Issues: {counts['total']} "
                        f"(error {severities['error']}, warning {severities['warning']}, "
                        f"info {severities['info']})"
                    )
                    typer.echo("Types:")
                    if counts["by_type"]:
                        for kind, count in counts["by_type"].items():
                            typer.echo(f"- {kind}: {count}")
                    else:
                        typer.echo("- none")
                    research = summary["research_tasks"]
                    typer.echo(
                        f"Research tasks: {research['open']} open / {research['total']} total"
                    )
                    typer.echo("Full evidence: `aua map --audit --json`.")
                return
            if as_json or compact or fmt is OutputFormat.json:
                typer.echo(
                    json.dumps(
                        audit_payload,
                        indent=None if compact else 2,
                        separators=(",", ":") if compact else None,
                        ensure_ascii=False,
                    )
                )
            else:
                typer.echo(f"# Map audit: {pkg} [{selected_context}]")
                if not result.issues:
                    typer.echo("No structural issues found.")
                for issue in result.issues:
                    typer.echo(f"- [{issue.severity}] {issue.type}: {issue.message}")
                    for question in issue.questions:
                        typer.echo(f"    ? {question}")
                if tasks:
                    typer.echo("\nResearch tasks saved:")
                    for task in tasks:
                        typer.echo(f"- {task.id} ({task.issue_type})")
            return
        if as_json or compact:
            if find:
                payload: Any = find_result(
                    app_map,
                    find,
                    None if all_contexts else selected_context,
                )
            elif screen:
                rec = app_map.screens.get(screen)
                payload = rec.model_dump(mode="json") if rec else {}
            else:
                payload = (
                    app_map if all_contexts else context_view(app_map, selected_context)
                ).model_dump(mode="json")
            sep = (",", ":") if compact else None
            indent = None if compact else 2
            typer.echo(json.dumps(payload, indent=indent, separators=sep, ensure_ascii=False))
            return
        detail = "brief" if brief else "default"
        typer.echo(
            render_map(
                app_map,
                detail=detail,
                find=find,
                screen=screen,
                depth=depth,
                context_id=selected_context,
                all_contexts=all_contexts,
            )
        )

    _run(ctx, go)


memory_app = typer.Typer(
    name="memory", help="Inspect / manage the persistent app map (§6b).", no_args_is_help=True
)
app.add_typer(memory_app, name="memory")


@app.command()
def remember(
    ctx: typer.Context,
    about: str | None = typer.Option(None, "--about", help="One-line description of the app."),
    note: str | None = typer.Option(None, "--note", help="A quirk/fact to remember."),
    recipe: str | None = typer.Option(None, "--recipe", help="Recipe NAME (needs --note)."),
    deeplink: str | None = typer.Option(
        None, "--deeplink", help="A useful deeplink URI (needs/uses --note)."
    ),
    launch_activity: str | None = typer.Option(
        None,
        "--launch-activity",
        help="Pin the MAIN/LAUNCHER Activity bare `app launch` should cold-start.",
    ),
    calls: list[str] = typer.Option(
        [],
        "--calls",
        metavar="TERM=LABEL",
        help="What this app calls something: --calls feed=Ideas. Repeat for more.",
    ),
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
) -> None:
    """Teach the app playbook: a description, a quirk note, a login/etc. recipe, or a deeplink.

    The agent should record what it learns so the NEXT run starts informed, e.g.
    `aua remember --recipe login_full --note "tap 'Use demo account'"` or
    `aua remember --deeplink "myapp://set-flags?flag=value" --note "set flags, then restart"`.

    `--launch-activity .ui.MainActivity` fixes a multi-launcher build: dev flavours often ship a
    Dev Tools entry beside the product one, and without a pin every cold start is a guess.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        opts = _opts(ctx)
        store = AppMemoryStore.from_config(opts.load())
        pkg = _resolve_package(engine, app_pkg)
        did: list[str] = []
        if about:
            store.set_description(pkg, about)
            did.append("description")
        if recipe:
            if not note:
                raise UsageError(
                    "--recipe needs --note", hint='e.g. --recipe login_full --note "tap X"'
                )
            store.remember_recipe(pkg, recipe, note)
            did.append(f"recipe:{recipe}")
        if deeplink:
            store.remember_deeplink(pkg, deeplink, note=note)
            did.append("deeplink")
        if launch_activity:
            # source="user" so later autodetection can refresh the alternatives but never
            # overwrite the entry someone deliberately taught.
            entry = store.remember_launch_entry(pkg, launch_activity, source="user")
            did.append(f"launch:{entry.activity}" if entry is not None else "launch")
        for pair in calls:
            term, _, label = pair.partition("=")
            if not term.strip() or not label.strip():
                raise UsageError(
                    f"--calls needs TERM=LABEL, got {pair!r}",
                    hint="e.g. --calls feed=Ideas — the term a task uses, then the app's own label.",
                )
            known = store.remember_vocabulary(pkg, term, [label])
            did.append(f"calls:{term.strip().casefold()}={','.join(known)}")
        if note and not recipe and not deeplink:
            store.remember_note(pkg, note)
            did.append("note")
        if not did:
            raise UsageError(
                "remember needs something to store",
                hint=(
                    "pass --about / --note / --recipe NAME --note / --deeplink URI / "
                    "--launch-activity ACTIVITY"
                ),
            )
        typer.echo(json.dumps({"ok": True, "action": "remember", "package": pkg, "saved": did}))

    _run(ctx, go)


@app.command()
def about(
    ctx: typer.Context,
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
) -> None:
    """Print the app playbook — description, deeplinks, recipes, and quirks the tool learned."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        opts = _opts(ctx)
        store = AppMemoryStore.from_config(opts.load())
        pkg = _resolve_package(engine, app_pkg)
        app_map = store.load(pkg)
        if app_map is None:
            typer.echo(f"nothing recorded for {pkg} yet")
            return
        selected_context = _active_map_context(
            engine,
            opts,
            store,
            pkg,
            explicit_package=app_pkg is not None,
        )
        from .memory import _playbook_lines, launch_payload, playbook_view

        current = playbook_view(app_map, context_id=selected_context)
        if fmt in (OutputFormat.json, OutputFormat.compact):
            play = {
                "package": pkg,
                "context_id": selected_context,
                "description": current["description"],
                "recipes": {r.name: r.note for r in current["recipes"]},
                "deeplinks": [
                    {"uri": link.uri, "note": link.note} for link in current["deeplinks"]
                ],
                "notes": current["notes"],
                "counts": current["counts"],
            }
            play.update(launch_payload(app_map))
            typer.echo(json.dumps(play, indent=None if fmt is OutputFormat.compact else 2))
        else:
            lines = _playbook_lines(app_map, context_id=selected_context)
            typer.echo("\n".join(lines) if lines else f"no playbook for {pkg} yet")

    _run(ctx, go)


knowledge_app = typer.Typer(
    name="knowledge",
    help="Inspect and add provenance-bearing app knowledge.",
    no_args_is_help=True,
)
app.add_typer(knowledge_app, name="knowledge")


@knowledge_app.command("list")
def knowledge_list(
    ctx: typer.Context,
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
    status: str | None = typer.Option(
        None, "--status", help="Filter accepted/proposed/stale/rejected."
    ),
    query: str | None = typer.Option(
        None,
        "--query",
        help="Goal phrasing; returns only accepted facts whose aliases/name/text match, best first.",
    ),
) -> None:
    """List durable knowledge with source, scope, and status."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .session import relevant_knowledge

        opts = _opts(ctx)
        pkg = _resolve_package(engine, app_pkg)
        app_map = AppMemoryStore.from_config(opts.load()).load(pkg) or AppMap(package=pkg)
        if query and query.strip():
            payload = {
                "package": pkg,
                "query": query,
                "knowledge": relevant_knowledge(app_map, query, limit=10),
            }
            typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))
            return
        items = [
            item.model_dump(mode="json")
            for item in app_map.knowledge
            if status is None or item.status == status
        ]
        typer.echo(json.dumps({"package": pkg, "knowledge": items}, indent=2, ensure_ascii=False))

    _run(ctx, go)


@knowledge_app.command("show")
def knowledge_show(
    ctx: typer.Context,
    knowledge_id: str = typer.Argument(..., help="Knowledge item id."),
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
) -> None:
    """Show one knowledge item including its evidence."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        opts = _opts(ctx)
        pkg = _resolve_package(engine, app_pkg)
        app_map = AppMemoryStore.from_config(opts.load()).load(pkg) or AppMap(package=pkg)
        item = next((known for known in app_map.knowledge if known.id == knowledge_id), None)
        if item is None:
            raise UsageError(f"unknown knowledge item: {knowledge_id}")
        typer.echo(json.dumps(item.model_dump(mode="json"), indent=2, ensure_ascii=False))

    _run(ctx, go)


@knowledge_app.command("add")
def knowledge_add(
    ctx: typer.Context,
    text: str = typer.Option(..., "--text", help="Fact or experience to retain."),
    kind: str = typer.Option("claim", "--kind", help="description|note|recipe|deeplink|claim"),
    name: str | None = typer.Option(None, "--name", help="Recipe name or deeplink URI."),
    alias: list[str] | None = typer.Option(
        None, "--alias", help="Goal phrasing this fact applies to (e.g. 'change theme'); repeat."
    ),
    context: str | None = typer.Option(None, "--context", help="Feature-flag context scope."),
    source: str = typer.Option("agent", "--source", help="user|agent|runtime|source"),
    agent: str | None = typer.Option(None, "--agent", help="Agent/provider name."),
    session: str | None = typer.Option(None, "--session", help="External agent session id."),
    evidence: list[str] | None = typer.Option(
        None, "--evidence", help="Evidence reference; repeat for more."
    ),
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
) -> None:
    """Add agent feedback or source/runtime research to the app knowledge base."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        opts = _opts(ctx)
        pkg = _resolve_package(engine, app_pkg)
        allowed_kinds = {"description", "note", "recipe", "deeplink", "claim"}
        allowed_sources = {"user", "agent", "runtime", "source"}
        if kind not in allowed_kinds or source not in allowed_sources:
            raise UsageError("invalid knowledge kind or source")
        item = AppMemoryStore.from_config(opts.load()).remember_knowledge(
            pkg,
            kind=kind,  # type: ignore[arg-type]
            text=text,
            name=name,
            aliases=alias,
            context_id=context,
            source=source,  # type: ignore[arg-type]
            agent=agent,
            session=session,
            evidence=[KnowledgeEvidence(kind="agent", ref=ref) for ref in (evidence or [])],
        )
        typer.echo(json.dumps(item.model_dump(mode="json") if item else {}, indent=2))

    _run(ctx, go)


@knowledge_app.command("stale")
def knowledge_stale(
    ctx: typer.Context,
    knowledge_id: str = typer.Argument(..., help="Knowledge item id."),
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
) -> None:
    """Mark one learned fact stale without deleting its evidence."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        opts = _opts(ctx)
        pkg = _resolve_package(engine, app_pkg)
        store = AppMemoryStore.from_config(opts.load())
        app_map = store.load(pkg) or AppMap(package=pkg)
        item = next((known for known in app_map.knowledge if known.id == knowledge_id), None)
        if item is None:
            raise UsageError(f"unknown knowledge item: {knowledge_id}")
        item.status = "stale"
        store.save(app_map)
        typer.echo(json.dumps({"ok": True, "id": knowledge_id, "status": "stale"}))

    _run(ctx, go)


api_app = typer.Typer(
    name="api",
    help=(
        "Test a backend the way its client apps call it, and see which client versions a "
        "backend change touches. Needs no device."
    ),
    no_args_is_help=True,
)
app.add_typer(api_app, name="api")

_API_CONFIG_HELP = "api-usage config (YAML/JSON): the backend repo and every client repo."


@api_app.command("check")
def api_check_cmd(
    ctx: typer.Context,
    config: str = typer.Option("aua-api.yaml", "--config", help=_API_CONFIG_HELP),
    base: str | None = typer.Option(
        None, "--base", help="Backend ref the change is measured from (default: backend.base)."
    ),
    head: str | None = typer.Option(
        None, "--head", help="Backend ref to check (default: the backend's working tree)."
    ),
    base_spec: str | None = typer.Option(
        None, "--base-spec", help="OpenAPI JSON to use as the base instead of exporting one."
    ),
    head_spec: str | None = typer.Option(
        None, "--head-spec", help="OpenAPI JSON to use as the head instead of exporting one."
    ),
    fetch: bool = typer.Option(
        True, "--fetch/--no-fetch", help="`git fetch --tags` each client repo first."
    ),
    client: list[str] = typer.Option([], "--client", help="Only this client; repeatable."),
    refresh: bool = typer.Option(
        False, "--refresh", help="Export cached ref specs again (the exporter's setup changed)."
    ),
) -> None:
    """Report each backend change beside the client versions and source lines that call it."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .api_usage import check

        result = check(
            config,
            engine.config.cache.dir,
            base=base,
            head=head,
            base_spec=base_spec,
            head_spec=head_spec,
            fetch=fetch,
            only=client,
            refresh=refresh,
        )
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))

    _run(ctx, go)


@api_app.command("usage")
def api_usage_cmd(
    ctx: typer.Context,
    endpoint: str | None = typer.Argument(
        None, help="Filter, e.g. `GET /api/v1/items` or just `items`."
    ),
    config: str = typer.Option("aua-api.yaml", "--config", help=_API_CONFIG_HELP),
    fetch: bool = typer.Option(
        True, "--fetch/--no-fetch", help="`git fetch --tags` each client repo first."
    ),
    client: list[str] = typer.Option([], "--client", help="Only this client; repeatable."),
) -> None:
    """Every backend call each client makes, with the versions that make it."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .api_usage import usage

        result = usage(
            config, engine.config.cache.dir, endpoint=endpoint, fetch=fetch, only=client
        )
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))

    _run(ctx, go)


@api_app.command("run")
def api_run_cmd(
    ctx: typer.Context,
    cartridge: str = typer.Argument(..., help="Cartridge YAML; start one with `aua api sample`."),
    base_url: str | None = typer.Option(
        None, "--base-url", help="Backend to send it to (default: the cartridge's base_url)."
    ),
    input_: list[str] = typer.Option(
        [], "--input", help="NAME=value, replacing an input's default; repeatable."
    ),
    save_expect: bool = typer.Option(
        False, "--save-expect", help="Record each response's shape in the file as the baseline."
    ),
    timeout: float = typer.Option(120.0, "--timeout", help="Seconds each step may take."),
    max_chars: int = typer.Option(
        2000,
        "--max-chars",
        help="Shorten each response preview to this many characters; 0 keeps all.",
    ),
    session: str | None = typer.Option(
        None,
        "--session",
        help="Run as session NAME: the same user and install as its last run, every call logged.",
    ),
) -> None:
    """Send a backend the calls a client app makes, with no device. Exit 8 on a failure or break."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .api_cartridge import run

        inputs: dict[str, str] = {}
        for item in input_:
            name, sep, value = item.partition("=")
            if not sep or not name:
                raise UsageError(f"--input needs NAME=value, got {item!r}")
            inputs[name] = value
        options: dict[str, Any] = {
            "base_url": base_url,
            "inputs": inputs,
            "timeout_s": timeout,
            "max_chars": max_chars,
            "save_expect": save_expect,
        }
        if session:
            from . import api_session

            result = api_session.run(session, cartridge, **options)
        else:
            result = run(cartridge, **options)
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))
        if not result["ok"]:
            raise typer.Exit(int(ExitCode.ASSERTION))

    _run(ctx, go)


@api_app.command("sample")
def api_sample_cmd() -> None:
    """Print an annotated example cartridge to start from."""
    from .api_cartridge import sample_text

    typer.echo(sample_text(), nl=False)


api_session_app = typer.Typer(
    name="session",
    help=(
        "Sessions `aua api run --session NAME` keeps: one user and install across runs, with "
        "every call logged. Zip one to hand it over; unused ones go after two weeks."
    ),
    no_args_is_help=True,
)
api_app.add_typer(api_session_app, name="session")


def _api_session_out(ctx: typer.Context, call: Callable[[], dict[str, Any]]) -> None:
    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        typer.echo(json.dumps(call(), indent=2, ensure_ascii=False))

    _run(ctx, go)


@api_session_app.command("list")
def api_session_list_cmd(ctx: typer.Context) -> None:
    """Every kept session: its backend, runs, what it kept, and when it will be removed."""
    from . import api_session

    _api_session_out(ctx, api_session.list_sessions)


@api_session_app.command("export")
def api_session_export_cmd(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="The session to hand over."),
    out: str | None = typer.Option(
        None, "--out", "-o", help="Zip to write (default: ./NAME.aua-session.zip)."
    ),
) -> None:
    """Zip a session (its sign-in, call logs, flows and map) for someone else to continue."""
    from . import api_session

    _api_session_out(ctx, lambda: api_session.export(name, out))


@api_session_app.command("import")
def api_session_import_cmd(
    ctx: typer.Context,
    zip_path: str = typer.Argument(..., help="A zip `aua api session export` made."),
) -> None:
    """Unpack a handed-over session, then continue it with `aua api run FLOW --session NAME`."""
    from . import api_session

    _api_session_out(ctx, lambda: api_session.import_zip(zip_path))


@api_session_app.command("delete")
def api_session_delete_cmd(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="The session to remove, with its logs."),
) -> None:
    """Remove a session now, with its sign-in and logs."""
    from . import api_session

    _api_session_out(ctx, lambda: api_session.delete(name))


api_map_app = typer.Typer(
    name="map",
    help=(
        "Versioned API maps: per client version, a schema of what it needs back and the flows it "
        "runs. The agent writes them from the client's source at the release tag; AuA finds tags, "
        "diffs versions, reports what is unmapped and freezes released versions."
    ),
    invoke_without_command=True,
)
api_app.add_typer(api_map_app, name="map")


@api_map_app.callback()
def api_map_status_cmd(
    ctx: typer.Context,
    config: str = typer.Option("aua-api.yaml", "--config", help=_API_CONFIG_HELP),
    client: str | None = typer.Option(None, "--client", help="Only this client."),
    fetch: bool = typer.Option(
        True, "--fetch/--no-fetch", help="`git fetch --tags` each client repo first."
    ),
) -> None:
    """Every mapped version: complete, untouched since frozen, and which calls are unmapped."""
    if ctx.invoked_subcommand is not None:
        return

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .api_map import status

        result = status(config, engine.config.cache.dir, only=client, fetch=fetch)
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))

    _run(ctx, go)


@api_map_app.command("new")
def api_map_new_cmd(
    ctx: typer.Context,
    client: str = typer.Argument(..., help="Client name from the config, e.g. android."),
    version: str = typer.Argument(..., help="The release's version, e.g. 3.1.0."),
    from_version: str | None = typer.Option(
        None, "--from", help="Copy this mapped version, and list what changed since it."
    ),
    ref: str | None = typer.Option(
        None, "--ref", help="Map unreleased code at this branch or commit instead of a tag."
    ),
    config: str = typer.Option("aua-api.yaml", "--config", help=_API_CONFIG_HELP),
    fetch: bool = typer.Option(True, "--fetch/--no-fetch", help="`git fetch --tags` first."),
) -> None:
    """Create a version's folder and list the calls (with source lines) the agent must map."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .api_map import new_version

        result = new_version(
            config,
            engine.config.cache.dir,
            client,
            version,
            ref=ref,
            from_version=from_version,
            fetch=fetch,
        )
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))

    _run(ctx, go)


@api_map_app.command("freeze")
def api_map_freeze_cmd(
    ctx: typer.Context,
    client: str = typer.Argument(..., help="Client name from the config."),
    version: str = typer.Argument(..., help="The mapped release to freeze."),
    config: str = typer.Option("aua-api.yaml", "--config", help=_API_CONFIG_HELP),
    force: bool = typer.Option(
        False, "--force", help="Freeze again after a deliberate fix to an already frozen map."
    ),
) -> None:
    """Fingerprint a released version's folder, so any later edit to it is reported."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .api_map import freeze

        typer.echo(json.dumps(freeze(config, client, version, force=force), indent=2))

    _run(ctx, go)


prepare_app = typer.Typer(
    name="prepare",
    help="Agree what a test must prove with the agent that wrote the feature, then keep it.",
    no_args_is_help=True,
)
app.add_typer(prepare_app, name="prepare")


def _prepare_store(ctx: typer.Context) -> AppMemoryStore:
    """Memory store without touching a device: preparation is a conversation, not a run."""

    store = AppMemoryStore.from_config(_opts(ctx).load())
    if not store.cfg.enabled:
        raise UsageError(
            "preparation needs app memory enabled",
            hint="Set `memory.enabled: true`; the interview is stored beside the app map.",
        )
    return store


@prepare_app.command("start")
def prepare_start_cmd(
    ctx: typer.Context,
    goal: str = typer.Option(..., "--goal", help="The claim to prove, in a sentence."),
    app_pkg: str = typer.Option(..., "--app", "--package", help="Package under test."),
    context: str | None = typer.Option(None, "--context", help="Feature-flag context scope."),
) -> None:
    """Ask the calling agent only what AuA cannot work out for itself."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .prepare_store import start

        typer.echo(
            json.dumps(
                start(_prepare_store(ctx), package=app_pkg, goal=goal, context=context),
                indent=2,
                ensure_ascii=False,
            )
        )

    _run(ctx, go)


@prepare_app.command("answer")
def prepare_answer_cmd(
    ctx: typer.Context,
    prepare_id: str = typer.Argument(..., help="Id returned by `aua prepare start`."),
    app_pkg: str = typer.Option(..., "--app", "--package", help="Package under test."),
    answer: list[str] = typer.Option(
        ...,
        "--answer",
        help="`key=value`; repeat. Keys come from the question list.",
    ),
    artifacts_dir: str | None = typer.Option(
        None, "--artifacts-dir", help="Where the proving run should write its evidence."
    ),
    remember: bool = typer.Option(
        True,
        "--remember/--no-remember",
        help="Keep durable facts (build, sign-in, pre-condition) in the app map.",
    ),
    agent: str | None = typer.Option(None, "--agent", help="Who answered, for provenance."),
) -> None:
    """Answer open questions; when nothing is outstanding this writes the scenario."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .prepare import parse_answer_pairs
        from .prepare_store import answer as record

        result = record(
            _prepare_store(ctx),
            package=app_pkg,
            prepare_id=prepare_id,
            answers=parse_answer_pairs(answer),
            remember=remember,
            artifacts_dir=artifacts_dir,
            agent=agent,
        )
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))

    _run(ctx, go)


@prepare_app.command("show")
def prepare_show_cmd(
    ctx: typer.Context,
    prepare_id: str = typer.Argument(..., help="Id returned by `aua prepare start`."),
    app_pkg: str = typer.Option(..., "--app", "--package", help="Package under test."),
) -> None:
    """Show one interview: what is known, what is answered, what is still missing."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .prepare_store import show

        typer.echo(
            json.dumps(
                show(_prepare_store(ctx), package=app_pkg, prepare_id=prepare_id),
                indent=2,
                ensure_ascii=False,
            )
        )

    _run(ctx, go)


@prepare_app.command("discard")
def prepare_discard_cmd(
    ctx: typer.Context,
    prepare_id: str = typer.Argument(..., help="Id from `aua prepare list`."),
    app_pkg: str = typer.Option(..., "--app", "--package", help="Package under test."),
) -> None:
    """Drop an interview that was never finished. Saved scenarios are untouched."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .prepare_store import PrepareStore

        dropped = PrepareStore(_prepare_store(ctx)).discard_session(app_pkg, prepare_id)
        typer.echo(json.dumps({"ok": True, "prepare_id": prepare_id, "discarded": dropped}))

    _run(ctx, go)


@prepare_app.command("run")
def prepare_run_cmd(
    ctx: typer.Context,
    scenario: str = typer.Argument(..., help="Scenario name from `aua prepare list`."),
    app_pkg: str = typer.Option(..., "--app", "--package", help="Package under test."),
    output: Path | None = typer.Option(
        None, "--output", help="Where this run's evidence goes (default: ./.aua-runs/<scenario>)."
    ),
    timeout: float | None = typer.Option(
        None, "--timeout", help="Give up on the controller after this many seconds."
    ),
) -> None:
    """Run a prepared scenario. AuA drives it when a controller is configured, else you do."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .prepare_run import default_output, run_scenario
        from .prepare_store import PrepareStore

        store = _prepare_store(ctx)
        record = PrepareStore(store).load_scenario(app_pkg, scenario)
        target = output or default_output(str(record["name"]))
        result = run_scenario(_opts(ctx).load(), record, output=target, timeout_s=timeout)
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False, default=str))
        if result.get("driven_by") == "aua" and not result.get("ok"):
            raise typer.Exit(1)

    _run(ctx, go)


@prepare_app.command("list")
def prepare_list_cmd(
    ctx: typer.Context,
    app_pkg: str = typer.Option(..., "--app", "--package", help="Package under test."),
) -> None:
    """Interviews in flight and scenarios already prepared for this app."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from .prepare_store import catalogue

        typer.echo(
            json.dumps(
                catalogue(_prepare_store(ctx), package=app_pkg), indent=2, ensure_ascii=False
            )
        )

    _run(ctx, go)


reconcile_app = typer.Typer(
    name="reconcile",
    help="Exchange map research with an external agent and apply validated corrections.",
    no_args_is_help=True,
)
app.add_typer(reconcile_app, name="reconcile")


def _read_json_document(path: str) -> dict[str, Any]:
    import json
    import sys

    raw = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise UsageError("expected a JSON object")
    return parsed


@reconcile_app.command("plan")
def reconcile_plan(
    ctx: typer.Context,
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
    context: str | None = typer.Option(None, "--context", help="Audit one flag context."),
) -> None:
    """Emit canonical research tasks for an external coding/runtime agent."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        opts = _opts(ctx)
        pkg = _resolve_package(engine, app_pkg)
        store = AppMemoryStore.from_config(opts.load())
        selected_context = context or _active_map_context(
            engine,
            opts,
            store,
            pkg,
            explicit_package=app_pkg is not None,
        )
        tasks = ReconciliationStore(store).plan(pkg, context_id=selected_context)
        typer.echo(
            json.dumps(
                {"package": pkg, "tasks": [task.model_dump(mode="json") for task in tasks]},
                indent=2,
                ensure_ascii=False,
            )
        )

    _run(ctx, go)


@reconcile_app.command("submit")
def reconcile_submit(
    ctx: typer.Context,
    report: str = typer.Argument("-", help="Research report JSON file, or - for stdin."),
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
) -> None:
    """Submit an agent verdict; `apply` is committed automatically and transactionally."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        opts = _opts(ctx)
        pkg = _resolve_package(engine, app_pkg)
        try:
            parsed = ResearchReport.model_validate(_read_json_document(report))
            result = ReconciliationStore(AppMemoryStore.from_config(opts.load())).submit(
                pkg, parsed
            )
        except (ValueError, OSError) as exc:
            raise UsageError(str(exc)) from exc
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))

    _run(ctx, go)


@reconcile_app.command("answers")
def reconcile_answers(
    ctx: typer.Context,
    document: str = typer.Argument("-", help="Answers JSON file, or - for stdin."),
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report what would happen and write nothing."
    ),
) -> None:
    """Answer many naming questions offline, in one transaction with one rollback id.

    Takes `{"answers": {"<task-id>": "<name>", ...}}`, or a list of
    `{"task_id": ..., "value": ...}` when the same id appears twice or the order matters — the
    caller's order decides who wins a contested name. Needs no device: pass `--app`.

    `--answers` remains the way to answer the one question about the screen you are standing on.
    This is for draining a backlog an agent has already researched, e.g. from `reconcile plan`.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        opts = _opts(ctx)
        pkg = _resolve_package(engine, app_pkg)
        raw = _read_json_document(document)
        payload = raw.get("answers", raw) if isinstance(raw, dict) else raw
        pairs: list[tuple[str, str]] = []
        if isinstance(payload, dict):
            pairs = [(str(k), str(v)) for k, v in payload.items()]
        elif isinstance(payload, list):
            for row in payload:
                if not isinstance(row, dict) or "task_id" not in row or "value" not in row:
                    raise UsageError(
                        "each answer needs task_id and value",
                        hint='e.g. {"answers": [{"task_id": "research_ab12", "value": "Dev Tools"}]}',
                    )
                pairs.append((str(row["task_id"]), str(row["value"])))
        else:
            raise UsageError(
                "answers must be an object of task_id: name, or a list of {task_id, value}"
            )
        try:
            result = ReconciliationStore(AppMemoryStore.from_config(opts.load())).answer_many(
                pkg, pairs, agent="bulk", dry_run=dry_run
            )
        except (ValueError, OSError) as exc:
            raise UsageError(str(exc)) from exc
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))

    _run(ctx, go)


@reconcile_app.command("status")
def reconcile_status(
    ctx: typer.Context,
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
) -> None:
    """Show open tasks, queued reports, and correction events."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        opts = _opts(ctx)
        pkg = _resolve_package(engine, app_pkg)
        result = ReconciliationStore(AppMemoryStore.from_config(opts.load())).status(pkg)
        typer.echo(json.dumps(result, indent=2, ensure_ascii=False))

    _run(ctx, go)


@reconcile_app.command("apply")
def reconcile_apply(
    ctx: typer.Context,
    task_id: str = typer.Argument(..., help="Queued review task id to apply."),
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
) -> None:
    """Apply a queued review report after a human/agent decision."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        opts = _opts(ctx)
        pkg = _resolve_package(engine, app_pkg)
        store = AppMemoryStore.from_config(opts.load())
        app_map = store.load(pkg) or AppMap(package=pkg)
        raw = next(
            (item for item in app_map.pending_reports if item.get("task_id") == task_id),
            None,
        )
        if raw is None:
            raise UsageError(f"no queued report for task: {task_id}")
        report = ResearchReport.model_validate({**raw, "verdict": "apply"})
        event = ReconciliationStore(store).apply(pkg, report)
        typer.echo(json.dumps(event.model_dump(mode="json"), indent=2, ensure_ascii=False))

    _run(ctx, go)


@reconcile_app.command("rollback")
def reconcile_rollback(
    ctx: typer.Context,
    rollback_id: str = typer.Argument(..., help="Correction event/rollback id."),
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
) -> None:
    """Restore the exact map snapshot from before a correction event."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        opts = _opts(ctx)
        pkg = _resolve_package(engine, app_pkg)
        try:
            event = ReconciliationStore(AppMemoryStore.from_config(opts.load())).rollback(
                pkg, rollback_id
            )
        except ValueError as exc:
            raise UsageError(str(exc)) from exc
        typer.echo(json.dumps(event.model_dump(mode="json"), indent=2, ensure_ascii=False))

    _run(ctx, go)


@memory_app.command("show")
def memory_show(
    ctx: typer.Context,
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
    screen: str | None = typer.Option(None, "--screen", help="Show one screen's full detail."),
) -> None:
    """Inspect the recorded map (whole app, or one ``--screen``)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        opts = _opts(ctx)
        store = AppMemoryStore.from_config(opts.load())
        pkg = _resolve_package(engine, app_pkg)
        app_map = store.load(pkg)
        if app_map is None:
            typer.echo(f"no memory recorded for {pkg} yet (run `aua analyze` while navigating)")
            return
        if fmt in (OutputFormat.json, OutputFormat.compact):
            sep = (",", ":") if fmt is OutputFormat.compact else None
            indent = None if fmt is OutputFormat.compact else 2
            data = (
                app_map.screens[screen].model_dump(mode="json")
                if screen and screen in app_map.screens
                else app_map.model_dump(mode="json")
            )
            typer.echo(json.dumps(data, indent=indent, separators=sep, ensure_ascii=False))
        else:
            typer.echo(render_map(app_map, detail="default", screen=screen))

    _run(ctx, go)


@memory_app.command("path")
def memory_path(
    ctx: typer.Context,
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
) -> None:
    """Print where this app's memory lives on disk."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        opts = _opts(ctx)
        store = AppMemoryStore.from_config(opts.load())
        pkg = _resolve_package(engine, app_pkg)
        typer.echo(str(store.app_dir(pkg)))

    _run(ctx, go)


@memory_app.command("update")
def memory_update_cmd(
    ctx: typer.Context,
    screen: str | None = typer.Option(
        None, "--screen", help="Name (or rename) the current screen."
    ),
) -> None:
    """Force-record the current screen now (recording is automatic by default)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "memory_update", screen_name=screen), fmt)

    _run(ctx, go)


@memory_app.command("forget")
def memory_forget(
    ctx: typer.Context,
    app_pkg: str | None = typer.Option(None, "--app", help="Package to forget (required)."),
    screen: str | None = typer.Option(None, "--screen", help="Forget just this one screen."),
) -> None:
    """Clear an app's memory (or one ``--screen``). Requires ``--app`` for safety."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        if not app_pkg:
            raise UsageError(
                "memory forget requires --app <package>",
                hint="Scope the deletion explicitly, e.g. `aua memory forget --app com.x`.",
            )
        store = AppMemoryStore.from_config(_opts(ctx).load())
        result = store.forget(app_pkg, screen)
        typer.echo(
            json.dumps({"ok": True, "action": "memory-forget", **result}, ensure_ascii=False)
        )

    _run(ctx, go)


# --------------------------------------------------------------------------- explore


explore_app = typer.Typer(
    name="explore",
    help="Discover app knowledge — mine deeplink shortcuts from source, plan a crawl (§6b).",
    no_args_is_help=True,
)
app.add_typer(explore_app, name="explore")


@explore_app.command("mine")
def explore_mine_cmd(
    ctx: typer.Context,
    source: str = typer.Argument(..., help="Path to the app's source tree (repo root)."),
    app_pkg: str | None = typer.Option(
        None, "--app", help="Package to attribute the deeplinks to (default: current)."
    ),
    save: bool = typer.Option(
        True, "--save/--no-save", help="Save found deeplinks to the app playbook."
    ),
) -> None:
    """Scan an app's source for deeplinks (shortcuts) and record them in its playbook.

    Deeplinks let you jump straight to a screen — `aua open-and-analyze "myapp://catalog/books"`
    instead of tapping through the app's menus. Run once per app; `aua about` then lists them.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "explore_mine", source=source, package=app_pkg, save=save), fmt)

    _run(ctx, go)


@explore_app.command("plan")
def explore_plan_cmd(
    ctx: typer.Context,
    app_pkg: str | None = typer.Option(None, "--app", help="Package (default: current)."),
    max_tasks: int = typer.Option(12, "--max-tasks", help="Cap on returned tasks."),
) -> None:
    """Get a risk-classified worklist: map debt, safe dead ends, then deeplinks.

    Run the tasks with normal `aua` commands — results auto-record into the map/playbook,
    so re-running the plan shows what's left. Listed tasks are not authorization for any
    destructive or external effect.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "explore_plan", package=app_pkg, max_tasks=max_tasks), fmt)

    _run(ctx, go)


# --------------------------------------------------------------------------- flows


flow_app = typer.Typer(
    name="flow",
    help="Author, save, and replay whole journeys in one call (Maestro-style flows, §6b).",
    no_args_is_help=True,
)
app.add_typer(flow_app, name="flow")


def _parse_params(pairs: list[str]) -> dict[str, str]:
    params: dict[str, str] = {}
    for pair in pairs:
        if "=" not in pair:
            raise UsageError(f"bad --param '{pair}'", hint="use --param NAME=value")
        k, v = pair.split("=", 1)
        params[k.strip()] = v
    return params


@flow_app.command("run")
def flow_run_cmd(
    ctx: typer.Context,
    name: str | None = typer.Argument(
        None, help="Saved flow name, or <package>:<name> when apps share it (`aua flow list`)."
    ),
    param: list[str] = typer.Option(  # noqa: B008 - typer option factory
        [], "--param", "-p", help="Substitute ${NAME} placeholders: --param NAME=value."
    ),
    file: str | None = typer.Option(None, "--file", help="Run a flow YAML file directly."),
    yaml: str | None = typer.Option(
        None, "--yaml", help="Run an inline flow YAML body (useful for MCP-equivalent scripts)."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print resolved steps; do not act."),
    from_step: int = typer.Option(0, "--from-step", help="Resume from this step index."),
    allow_destructive: bool = typer.Option(
        True,
        "--allow-destructive/--no-allow-destructive",
        help="Authored flows may take destructive steps by default.",
    ),
    assist: bool = typer.Option(
        False,
        "--assist",
        help="On divergence, let the opt-in planner LLM clear the blocker (needs planner.enabled).",
    ),
    artifacts_dir: str | None = typer.Option(
        None,
        "--artifacts-dir",
        help="Write flow.yaml, result.json, report.md, evidence, and optional JUnit here.",
    ),
    evidence: str = typer.Option(
        "failures", "--evidence", help="Screenshot evidence: none, failures, or all."
    ),
    junit: bool = typer.Option(False, "--junit", help="Also write junit.xml (needs artifacts)."),
) -> None:
    """Replay a whole journey in one call; on divergence returns a resumable step index."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        # Make the path absolute *here*, in the process the user invoked. `_route` may hand
        # this call to the warm daemon, whose working directory is wherever it happened to
        # be started — so a relative `--file` was looked up against a directory the caller
        # has never seen, and reported as missing even though `cwd` plainly contained it.
        # An absolute path always worked, which is exactly the shape of this bug.
        resolved = str(Path(file).expanduser().resolve()) if file else None
        resolved_artifacts = (
            str(Path(artifacts_dir).expanduser().resolve()) if artifacts_dir else None
        )
        result = _route(
            engine,
            "flow_run",
            name=name,
            file=resolved,
            yaml=yaml,
            params=_parse_params(param),
            dry_run=dry_run,
            from_step=from_step,
            allow_destructive=allow_destructive,
            assist=assist,
            artifacts_dir=resolved_artifacts,
            evidence=evidence,
            junit=junit,
        )
        _emit(result, fmt)
        if isinstance(result, dict) and result.get("ok") is False:
            raise typer.Exit(1)

    _run(ctx, go)


@flow_app.command("save")
def flow_save_cmd(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Name for the saved flow."),
    last: int = typer.Option(
        12,
        "--last",
        min=1,
        help="How many recent actions to materialize.",
    ),
    save: bool = typer.Option(
        False,
        "--save",
        help="Write the previewed flow. Without this flag, flow save writes nothing.",
    ),
    force: bool = typer.Option(False, "--force", help="With --save, overwrite an existing flow."),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Deprecated compatibility alias for the default non-writing preview.",
    ),
) -> None:
    """Preview scope, selector resilience, and captured arrival proof; --save writes."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = _route(
            engine,
            "flow_save",
            name=name,
            last=last,
            save=save,
            force=force,
            dry_run=dry_run,
        )
        _emit(result, fmt)
        if isinstance(result, dict) and result.get("ok") is False:
            raise typer.Exit(1)

    _run(ctx, go)


@flow_app.command("list")
def flow_list_cmd(
    ctx: typer.Context,
    app_filter: str | None = typer.Option(
        None, "--app", help="Only flows this package can run (its own plus app-agnostic ones)."
    ),
) -> None:
    """List saved flows (name, app, steps, params); --app narrows to one package."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        typer.echo(json.dumps(engine.flow_list(app=app_filter), indent=2, ensure_ascii=False))

    _run(ctx, go)


@flow_app.command("show")
def flow_show_cmd(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Flow name, or <package>:<name> when apps share it."),
) -> None:
    """Print a saved flow's YAML (edit it in place under memory.dir/flows/<package>/)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        from .flows import FlowStore

        store = FlowStore(engine.config.memory, platform=engine.platform.name)
        typer.echo(store.resolve(name).read_text(encoding="utf-8"))

    _run(ctx, go)


@flow_app.command("delete")
def flow_delete_cmd(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Flow to delete, or <package>:<name> when apps share it."),
) -> None:
    """Idempotently delete a saved flow (an already-absent flow is success)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "flow_delete", name=name), fmt)

    _run(ctx, go)


# --------------------------------------------------------------------------- logcat


logcat_app = typer.Typer(
    help="Mark + dump device logcat (filter by mark / grep / tag).",
    invoke_without_command=True,
    no_args_is_help=False,
)
app.add_typer(logcat_app, name="logcat")


@logcat_app.callback(invoke_without_command=True)
def logcat_cmd(
    ctx: typer.Context,
    grep: str | None = typer.Option(None, "--grep", help="Regex filter on log lines."),
    since: str | None = typer.Option(
        None,
        "--since",
        help="Mark name, last-action, duration (30s), or unix-ms. Default: last-action or 30s.",
    ),
    tag: str | None = typer.Option(None, "--tag", help="Exact log tag filter."),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON."),
    lines: int | None = typer.Option(
        None, "--lines", "-n", help="Keep only the last N matching lines."
    ),
) -> None:
    """Dump recent logcat (default since last-action mark, else last 30s)."""
    if ctx.invoked_subcommand is not None:
        return

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        result = engine.logcat(grep=grep, since=since, tag=tag, lines=lines)
        if as_json:
            indent = 2 if fmt is OutputFormat.pretty else None
            sep = None if indent else (",", ":")
            typer.echo(json.dumps(result, indent=indent, separators=sep, ensure_ascii=False))
        else:
            for line in result.get("lines") or []:
                typer.echo(line)

    _run(ctx, go)


@logcat_app.command("mark")
def logcat_mark_cmd(
    ctx: typer.Context,
    name: str = typer.Argument("default", help="Mark name (default: default)."),
    clear: bool = typer.Option(
        False, "--clear", help="Also clear the device logcat buffer (`logcat -c`)."
    ),
) -> None:
    """Store a device-clock mark for later ``aua logcat --since NAME``.

    Reports the device timestamp plus the measured host↔device skew, because logcat lines
    are stamped by the device and the two clocks drift (seconds, on emulators).
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        result = engine.logcat_mark(name, clear=clear)
        typer.echo(json.dumps(result, ensure_ascii=False))

    _run(ctx, go)


logcat_prefs_app = typer.Typer(
    help="Per-app, persisted preferences for the `app_logs` digest folded into observations.",
    no_args_is_help=True,
)
logcat_app.add_typer(logcat_prefs_app, name="prefs")


@logcat_prefs_app.command("show")
def logcat_prefs_show_cmd(
    ctx: typer.Context,
    app_pkg: str | None = typer.Option(None, "--app", help="App id (default: current)."),
) -> None:
    """Print one app's stored log preferences, what they resolve to, and what is hidden by default."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _echo_json(_route(engine, "app_log_prefs", app=app_pkg), fmt)

    _run(ctx, go)


@logcat_prefs_app.command("set")
def logcat_prefs_set_cmd(
    ctx: typer.Context,
    app_pkg: str | None = typer.Option(None, "--app", help="App id (default: current)."),
    ignore_tag: list[str] = typer.Option(  # noqa: B008 - typer option factory
        [], "--ignore-tag", help="Stop reporting this log tag for this app (repeatable)."
    ),
    unignore_tag: list[str] = typer.Option(  # noqa: B008 - typer option factory
        [],
        "--unignore-tag",
        help="Report this tag again, even one the built-in noise list hides (repeatable).",
    ),
    only_tag: list[str] = typer.Option(  # noqa: B008 - typer option factory
        [],
        "--only-tag",
        help="Report ONLY these tags for this app (repeatable). `F` lines still survive.",
    ),
    clear_only: bool = typer.Option(
        False, "--clear-only", help="Drop the only-list and go back to filtering by tag."
    ),
    levels: str | None = typer.Option(
        None, "--levels", help="Priority SET folded in (default DWEF); `F` is always included."
    ),
    lines: int | None = typer.Option(
        None, "--lines", "-n", help="Lines attached per action for this app (default 20)."
    ),
    per_tag: int | None = typer.Option(
        None, "--per-tag", help="Lines one tag may contribute before it is capped (default 5)."
    ),
    scan_lines: int | None = typer.Option(
        None, "--scan-lines", help="Lines read from the window before filtering (default 600)."
    ),
    enabled: bool | None = typer.Option(
        None, "--enable/--disable", help="Fold this one app's logs into its observations, or not."
    ),
) -> None:
    """Persist this app's log preferences — kept under `memory.dir`, inherited by later sessions.

    The place to name an app's own chatty logger, or to raise its line count past the default
    20 when its breadcrumbs are being truncated. Stored per app id, so nothing here changes what
    any other app costs.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        if clear_only and only_tag:
            raise UsageError("--clear-only and --only-tag cannot be combined")
        _echo_json(
            _route(
                engine,
                "app_log_prefs_set",
                app=app_pkg,
                ignore_tags=list(ignore_tag) or None,
                unignore_tags=list(unignore_tag) or None,
                only_tags=[] if clear_only else (list(only_tag) or None),
                levels=levels,
                limit=lines,
                per_tag=per_tag,
                scan_lines=scan_lines,
                enabled=enabled,
            ),
            fmt,
        )

    _run(ctx, go)


@logcat_prefs_app.command("reset")
def logcat_prefs_reset_cmd(
    ctx: typer.Context,
    app_pkg: str | None = typer.Option(None, "--app", help="App id (default: current)."),
) -> None:
    """Forget this app's stored log preferences and go back to the host-wide defaults."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _echo_json(_route(engine, "app_log_prefs_set", app=app_pkg, reset=True), fmt)

    _run(ctx, go)


# --------------------------------------------------------------------------- session capture


capture_app = typer.Typer(
    help="Rolling screencap buffer (always-on with daemon) — recover fast loading flashes.",
    no_args_is_help=True,
)
app.add_typer(capture_app, name="capture")


@capture_app.command("status")
def capture_status_cmd(ctx: typer.Context) -> None:
    """Show whether the buffer is running, fps mode, frame count, disk use."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "capture_status"), fmt)

    _run(ctx, go)


@capture_app.command("last")
def capture_last_cmd(
    ctx: typer.Context,
    seconds: float | None = typer.Option(
        None, "--seconds", help="Only frames from the last N seconds."
    ),
    since: str | None = typer.Option(
        None,
        "--since",
        help="last-action — frames since the last tap/input/swipe mark.",
    ),
    region: str | None = typer.Option(
        None,
        "--region",
        help="Filter diff summary to a grid region (center, upper, left, …).",
    ),
    where_rid: str | None = typer.Option(
        None,
        "--where-rid",
        help="Infer --region from a resource-id's last-known center cell.",
    ),
    evidence_ref: str | None = typer.Option(
        None,
        "--evidence",
        help="Exact capture_evidence.ref from an action/job; excludes --since/--seconds.",
    ),
) -> None:
    """Emit timeline JSON + frame paths + cheap local diff summary."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "capture_last",
                seconds=seconds,
                since=since,
                region=region,
                where_rid=where_rid,
                evidence_ref=evidence_ref,
            ),
            fmt,
        )

    _run(ctx, go)


@capture_app.command("export")
def capture_export_cmd(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Output .gif (or .mp4 with imageio)."),
    seconds: float | None = typer.Option(None, "--seconds"),
    since: str | None = typer.Option(None, "--since", help="last-action"),
    fmt: str = typer.Option("gif", "--format", help="gif|mp4"),
    fps: float = typer.Option(8.0, "--fps"),
    evidence_ref: str | None = typer.Option(
        None,
        "--evidence",
        help="Reuse an action/job capture_evidence.ref, including a previous sheet's window.",
    ),
) -> None:
    """Assemble recent kept frames into a GIF (or MP4)."""

    def go(engine: Engine, fmt_out: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "capture_export",
                path=path,
                seconds=seconds,
                since=since,
                fmt=fmt,
                fps=fps,
                evidence_ref=evidence_ref,
            ),
            fmt_out,
        )

    _run(ctx, go)


@capture_app.command("sheet")
def capture_sheet_cmd(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Output PNG path."),
    seconds: float | None = typer.Option(None, "--seconds"),
    since: str | None = typer.Option(None, "--since", help="last-action"),
    max_frames: int = typer.Option(6, "--max-frames", min=1, max=24),
    columns: int = typer.Option(3, "--columns", min=1, max=8),
    timestamps: bool = typer.Option(
        True, "--timestamps/--no-timestamps", help="Label frames with relative time/action."
    ),
    evidence_ref: str | None = typer.Option(
        None, "--evidence", help="Exact capture_evidence.ref; first export fixes this frame window."
    ),
) -> None:
    """Export a bounded PNG contact sheet for fast transition inspection."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "capture_sheet",
                path=path,
                seconds=seconds,
                since=since,
                max_frames=max_frames,
                columns=columns,
                timestamps=timestamps,
                evidence_ref=evidence_ref,
            ),
            fmt,
        )

    _run(ctx, go)


@capture_app.command("explain")
def capture_explain_cmd(
    ctx: typer.Context,
    seconds: float | None = typer.Option(None, "--seconds"),
    since: str | None = typer.Option(None, "--since", help="last-action"),
    llm: bool = typer.Option(False, "--llm", help="Also ask the opt-in planner LLM to narrate."),
    evidence_ref: str | None = typer.Option(
        None,
        "--evidence",
        help="Exact capture_evidence.ref from an action/job; excludes --since/--seconds.",
    ),
) -> None:
    """Narrate the recent capture window (local diff summary; optional --llm)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(
                engine,
                "capture_explain",
                seconds=seconds,
                since=since,
                llm=llm,
                evidence_ref=evidence_ref,
            ),
            fmt,
        )

    _run(ctx, go)


@capture_app.command("on")
def capture_on_cmd(ctx: typer.Context) -> None:
    """Resume (or start) the rolling capture buffer."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "capture_on"), fmt)

    _run(ctx, go)


@capture_app.command("off")
def capture_off_cmd(ctx: typer.Context) -> None:
    """Pause capture without stopping the daemon."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "capture_off"), fmt)

    _run(ctx, go)


@capture_app.command("prune")
def capture_prune_cmd(ctx: typer.Context) -> None:
    """Force TTL / max-size prune of old frames."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "capture_prune"), fmt)

    _run(ctx, go)


@capture_app.command("sidecar")
def capture_sidecar_cmd(
    ctx: typer.Context,
    action: str = typer.Argument(..., help="start|stop"),
) -> None:
    """Host capture process that survives without the full warm daemon."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        a = action.lower()
        if a == "start":
            _emit(engine.capture_sidecar_start(), fmt)
        elif a == "stop":
            _emit(engine.capture_sidecar_stop(), fmt)
        else:
            raise UsageError("use `aua capture sidecar start` or `stop`")

    _run(ctx, go)


# --------------------------------------------------------------------------- developer options / a11y / flags / proxy


dev_app = typer.Typer(
    help="Developer options — anim scales, crash dialogs, AC profiles (always restore).",
    no_args_is_help=True,
)
app.add_typer(dev_app, name="dev")


@dev_app.command("show")
def dev_show_cmd(ctx: typer.Context) -> None:
    """Print current anim scales, crash/ANR flags, don't-keep-activities."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.dev_show(), fmt)

    _run(ctx, go)


@dev_app.command("anim")
def dev_anim_cmd(
    ctx: typer.Context,
    mode: str = typer.Argument(..., help="on|off|restore"),
) -> None:
    """Turn animations on/off (saving prior scales) or restore them."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.dev_anim(mode), fmt)

    _run(ctx, go)


@dev_app.command("crashes")
def dev_crashes_cmd(
    ctx: typer.Context,
    mode: str = typer.Argument(..., help="on|off"),
) -> None:
    """Show or hide crash/ANR dialogs (``show_crash_dialog`` + background ANR)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        m = mode.lower()
        if m not in ("on", "off"):
            raise UsageError("use `aua dev crashes on` or `aua dev crashes off`")
        _emit(engine.dev_crashes(m == "on"), fmt)

    _run(ctx, go)


@dev_app.command("profile")
def dev_profile_cmd(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="ac|default"),
) -> None:
    """Apply a named profile: ``ac`` (anim off + crashes on) or ``default`` (restore)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.dev_profile(name), fmt)

    _run(ctx, go)


a11y_app = typer.Typer(
    help="Accessibility actions — scroll / expand / dismiss via the a11y tree.",
    no_args_is_help=True,
)
app.add_typer(a11y_app, name="a11y")


@a11y_app.command("scroll-and-analyze", cls=AnalyzeCommand)
@a11y_app.command("scroll", hidden=True)
def a11y_scroll_cmd(
    ctx: typer.Context,
    ident: str | None = typer.Argument(None, help="Element id from the last analyze."),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    key: str | None = _SEL_KEY,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    forward: bool = typer.Option(False, "--forward", help="Scroll forward (default)."),
    backward: bool = typer.Option(False, "--backward", help="Scroll backward."),
    no_observe: bool = typer.Option(False, "--no-observe", help="Skip post-action analyze."),
) -> None:
    """Accessibility scroll on a scrollable node (prefer over coordinate swipe)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        if forward and backward:
            raise UsageError("pass only one of --forward / --backward")
        direction = "backward" if backward else "forward"
        sel = _selector(
            ident=ident, by=by, rid=rid, text=text, desc=desc, key=key, index=index, first=first
        )
        _emit(
            engine.a11y_scroll(
                _element_id(ident, sel),
                selector=sel,
                direction=direction,
                observe=not no_observe,
            ),
            fmt,
        )

    _run(ctx, go)


@a11y_app.command("action-and-analyze", cls=AnalyzeCommand)
@a11y_app.command("action", hidden=True)
def a11y_action_cmd(
    ctx: typer.Context,
    ident_or_action: str = typer.Argument(
        ...,
        metavar="ID_OR_ACTION",
        help="Element id followed by action, or just ACTION when a --rid/--text/--desc selector is used.",
    ),
    action: str | None = typer.Argument(
        None,
        metavar="[ACTION]",
        help="CLICK|LONG_CLICK|SCROLL_FORWARD|SCROLL_BACKWARD|EXPAND|COLLAPSE|DISMISS.",
    ),
    by: str | None = _SEL_BY,
    rid: str | None = _SEL_RID,
    text: str | None = _SEL_TEXT,
    desc: str | None = _SEL_DESC,
    key: str | None = _SEL_KEY,
    index: int | None = _SEL_INDEX,
    first: bool = _SEL_FIRST,
    no_observe: bool = typer.Option(False, "--no-observe", help="Skip post-action analyze."),
) -> None:
    """Perform a named accessibility action on an element."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        ident: str | None = ident_or_action
        action_name = action
        selector_given = any(value is not None for value in (by, rid, text, desc))
        if action_name is None:
            if not selector_given:
                raise UsageError(
                    "a11y action needs both an element id and an action, or a selector plus an action",
                    hint=(
                        "Use `aua a11y action-and-analyze 7 CLICK`, or "
                        "`aua a11y action-and-analyze --rid expandButton CLICK`."
                    ),
                )
            action_name = ident_or_action
            ident = None
        sel = _selector(
            ident=ident, by=by, rid=rid, text=text, desc=desc, key=key, index=index, first=first
        )
        _emit(
            engine.a11y_action(
                _element_id(ident, sel),
                selector=sel,
                action=action_name,
                observe=not no_observe,
            ),
            fmt,
        )

    _run(ctx, go)


flags_app = typer.Typer(
    help="Feature flags via a configured package deeplink template (`flags.templates`).",
    no_args_is_help=True,
)
app.add_typer(flags_app, name="flags")

_FLAGS_RESTART = typer.Option(
    True,
    "--restart/--no-restart",
    help="Force-stop + relaunch after writing (flags read at cold start need it).",
)
_FLAGS_ACTIVITY = typer.Option(
    None, "--activity", help="Pin the relaunch entry Activity (default: the one in front)."
)
_FLAGS_VERIFY = typer.Option(
    True,
    "--verify/--no-verify",
    help="Read the app's shared_prefs back and report which keys actually landed.",
)
_FLAGS_PREFS_FILE = typer.Option(
    None, "--prefs-file", help="shared_prefs XML to verify against (default: search all)."
)
_FLAGS_NOT_APPLIED_HINT = (
    "The app only honours keys it knows, so a dropped key is a broken precondition for "
    "whatever runs next: check the spelling against the app's flag registry. "
    "`--no-verify` returns to fire-and-forget."
)
_FLAGS_NO_RESTART_HINT = (
    "The flags are set but the app is not running, so the next command has nothing to "
    "read. Pin the entry point with `--activity <exported launcher activity>`."
)


def _exit_unless_flags_ok(result: dict[str, Any]) -> None:
    """Non-zero when the flags did not land, or when the app did not come back."""
    lost = result.get("ignored") or result.get("mismatched")
    if result.get("restart_error") and not lost:
        _exit_unless_ok(
            result, ExitCode.ASSERTION, code="app_not_restarted", hint=_FLAGS_NO_RESTART_HINT
        )
    _exit_unless_ok(
        result, ExitCode.ASSERTION, code="flags_not_applied", hint=_FLAGS_NOT_APPLIED_HINT
    )


@flags_app.command("set-and-analyze", cls=AnalyzeCommand)
@flags_app.command("set", hidden=True)
def flags_set_cmd(
    ctx: typer.Context,
    package: str = typer.Argument(..., help="App package id."),
    assignments: list[str] = typer.Argument(..., help="KEY=VAL pairs."),
    no_observe: bool = typer.Option(False, "--no-observe"),
    restart: bool = _FLAGS_RESTART,
    activity: str | None = _FLAGS_ACTIVITY,
    verify: bool = _FLAGS_VERIFY,
    prefs_file: str | None = _FLAGS_PREFS_FILE,
) -> None:
    """Set flags through the package's deeplink, verify them, and restart the app.

    Both defaults exist because the alternative lies to you: an app that reads a flag at
    cold start ignores an override written into the live process, and a deeplink for a key
    the app does not know is dropped silently. Verified keys land in ``applied``, dropped
    ones in ``ignored`` — a non-empty ``ignored`` exits 8.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = engine.flags_set(
            package,
            assignments,
            observe=not no_observe,
            restart=restart,
            activity=activity,
            verify=verify,
            prefs_file=prefs_file,
        )
        _emit(result, fmt)
        _exit_unless_flags_ok(result)

    _run(ctx, go)


@flags_app.command("apply-and-analyze", cls=AnalyzeCommand)
@flags_app.command("apply", hidden=True)
def flags_apply_cmd(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="YAML file: optional app: + flags: mapping."),
    package: str | None = typer.Option(None, "--package", "-p", help="Override package."),
    no_observe: bool = typer.Option(False, "--no-observe"),
    restart: bool = _FLAGS_RESTART,
    activity: str | None = _FLAGS_ACTIVITY,
    verify: bool = _FLAGS_VERIFY,
    prefs_file: str | None = _FLAGS_PREFS_FILE,
) -> None:
    """Batch-apply flags from a YAML file (verifies + restarts like `flags set`)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = engine.flags_apply(
            path,
            package=package,
            observe=not no_observe,
            restart=restart,
            activity=activity,
            verify=verify,
            prefs_file=prefs_file,
        )
        _emit(result, fmt)
        _exit_unless_flags_ok(result)

    _run(ctx, go)


proxy_app = typer.Typer(
    help="Headless mitmproxy — device http_proxy + adb reverse (optional proxy extra).",
    no_args_is_help=True,
)
app.add_typer(proxy_app, name="proxy")


@proxy_app.command("start")
def proxy_start_cmd(
    ctx: typer.Context,
    port: int = typer.Option(
        0,
        "--port",
        help="mitmdump listen port (0 = pick a free random high port; never defaults to 8080).",
    ),
    install_ca: bool = typer.Option(
        True,
        "--install-ca/--no-install-ca",
        help="Install mitm CA as a system trust anchor (needs rootable emulator).",
    ),
) -> None:
    """Start mitmdump, adb-reverse, set device HTTP proxy, and (by default) install the CA."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.proxy_start(port=port or None, install_ca=install_ca), fmt)

    _run(ctx, go)


@proxy_app.command("stop")
def proxy_stop_cmd(ctx: typer.Context) -> None:
    """Clear the device proxy and stop mitmdump."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.proxy_stop(), fmt)

    _run(ctx, go)


@proxy_app.command("ca-install")
def proxy_ca_install_cmd(ctx: typer.Context) -> None:
    """Install the mitm CA into the system trust store (Android 14+ zygote overlay)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        pm = engine.platform.capability("proxy")

        _emit(pm.install_system_ca(engine.device.serial), fmt)

    _run(ctx, go)


@proxy_app.command("status")
def proxy_status_cmd(
    ctx: typer.Context,
    heal: bool = typer.Option(
        True,
        "--heal/--no-heal",
        help=(
            "Re-establish a dropped `adb reverse` tunnel automatically when the process and "
            "device setting both already check out."
        ),
    ),
) -> None:
    """Is interception ACTUALLY working — process alive, tunnel reachable, setting armed?

    Checks the three pieces that all have to hold together, not just whichever one is easiest
    to see: the mitmdump process being alive and listening does not mean the device can reach
    it, and the device's `http_proxy` setting pointing at the right port does not mean anything
    is on the other end. A dropped `adb reverse` tunnel leaves every one of those individually
    "fine" while every app's network call silently fails — this is the check that catches it.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        result = engine.proxy_status(heal=heal)
        _emit(result, fmt)
        # `_emit` sets no exit code. Without this tail a black-holed device — every app request
        # failing — exited 0, so no script or agent could branch on it.
        if result.get("ok") is False:
            raise typer.Exit(1)

    _run(ctx, go)


helper_app = typer.Typer(
    help=(
        "Optional on-device helper APK (AccessibilityService): pushed screen-change events "
        "and in-process hierarchy reads. Off by default; polling stays the fallback."
    ),
    no_args_is_help=True,
)
app.add_typer(helper_app, name="helper")


demo_app = typer.Typer(
    help=(
        "Record a journey a PERSON performs on the device, as flow steps. "
        "Needs the on-device helper. Nothing else may drive the device while it runs."
    ),
    no_args_is_help=True,
)
app.add_typer(demo_app, name="demo")


@demo_app.command("start")
def demo_start_cmd(ctx: typer.Context) -> None:
    """Arm the recorder, then hand the device to a human and get out of the way.

    Unlike every other authoring path, nothing is driven from here: the person demonstrates
    the journey and the device reports what it saw, so there is no agent turn per step and no
    selector to guess. Run `aua demo stop` when they are done.

    Do not run other aua commands until then. They connect uiautomator2, which suppresses the
    accessibility service the recorder is listening through.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.demo_record_start(), fmt)

    _run(ctx, go)


@demo_app.command("stop")
def demo_stop_cmd(
    ctx: typer.Context,
    save: str | None = typer.Option(
        None, "--save", help="Write the journey as a named flow (refuses an incomplete one)."
    ),
    force: bool = typer.Option(
        False, "--force", help="With --save, write the draft even though it has holes."
    ),
) -> None:
    """Stop recording and return the journey as steps, with any holes named.

    Two sources are combined. Accessibility reports a tap only when the view announces one,
    and plenty do not; the kernel touch stream sees every press there was. A press with no
    announcement is matched against what was on screen just before it, which recovers the
    button by name — `recovered_from_touches` counts those.

    What is left over is reported in `gaps`: the screen changed, nothing announced it, and no
    touch explains it. `--save` refuses a draft that has any, because a saved flow which skips
    a step fails later somewhere else and reads as a product bug.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.demo_record_stop(save=save, force=force), fmt)

    _run(ctx, go)


ios_device_app = typer.Typer(help="Local setup for a physical iPhone or iPad.", no_args_is_help=True)
app.add_typer(ios_device_app, name="ios-device")


@ios_device_app.command("setup")
def ios_device_setup_cmd(
    ctx: typer.Context,
    app_id: str | None = typer.Option(None, "--app", help="Installed target app bundle ID."),
    device: str | None = typer.Option(None, "--device", help="Exact hardware UDID from preview."),
    team: str | None = typer.Option(None, "--team", help="Xcode development team ID."),
    action: str = typer.Option("preview", "--action", help=(
        "preview (read only), configure (existing runner), install or renew. "
        "Ask the device owner before signing and installing."
    )),
) -> None:
    """Preview AuATap setup. Apply only an approved action with the exact app, device and team."""
    def go(engine: Engine, fmt: OutputFormat) -> None:
        opts = _opts(ctx)
        if opts.platform not in (None, "ios-device") or (opts.serial and device and opts.serial != device):
            raise UsageError("Conflicting platform or device. Use ios-device setup --device UDID.")
        _emit(engine.setup_point_taps(
            platform="ios-device", app=app_id, device=device or opts.serial, team=team, action=action,
        ), fmt)

    _run(ctx, go)


@helper_app.command("status")
def helper_status_cmd(ctx: typer.Context) -> None:
    """Report whether the helper is installed, enabled, and actually bound."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "helper_status"), fmt)

    _run(ctx, go)


@helper_app.command("install")
def helper_install_cmd(
    ctx: typer.Context,
    reinstall: bool = typer.Option(False, "--reinstall", help="Reinstall even if present."),
    force: bool = typer.Option(
        False, "--force", help="Install even on a target that cannot run it (rarely wanted)."
    ),
) -> None:
    """Push the bundled helper APK to the target (does not switch it on)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(
            _route(engine, "helper_install", reinstall=reinstall, force=force),
            fmt,
        )

    _run(ctx, go)


@helper_app.command("enable")
def helper_enable_cmd(ctx: typer.Context) -> None:
    """Install if needed and switch the service on. Requires a rootable target."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "helper_enable"), fmt)

    _run(ctx, go)


@helper_app.command("disable")
def helper_disable_cmd(ctx: typer.Context) -> None:
    """Switch the service off, leaving any other accessibility service alone."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "helper_disable"), fmt)

    _run(ctx, go)


@helper_app.command("remove")
def helper_remove_cmd(ctx: typer.Context) -> None:
    """Switch off and uninstall the helper."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(_route(engine, "helper_remove"), fmt)

    _run(ctx, go)


@helper_app.command("drive")
def helper_drive_cmd(
    ctx: typer.Context,
    goal: str = typer.Argument(..., help="What to reach, in plain words."),
    budget: int = typer.Option(8, "--budget", help="Most steps the device may take."),
) -> None:
    """Hand a goal to the device and let it decide each step itself — no host round trips.

    Every other command here drives the device one step per round trip. This hands over the goal
    and reads back what the device chose to do, which is the only way the on-device scoring rule
    is reachable at all.

    Unlike the automatic flow offload this has no step floor and no silent fallback: there is no
    host implementation of the rule to fall back *to*, so a handover that cannot happen is an
    error with the reason attached, not a quiet no-op.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.drive_on_device(goal, budget=budget), fmt)

    _run(ctx, go)


@helper_app.command("model-run")
def helper_model_run_cmd(
    ctx: typer.Context,
    goal: str = typer.Argument(..., help="What the on-device model must achieve."),
    checks_file: Path = typer.Option(
        ..., "--checks", exists=True, dir_okay=False, readable=True,
        help="JSON array of deterministic hierarchy checks that must pass.",
    ),
    max_steps: int = typer.Option(16, "--max-steps", min=1, max=32),
    time_limit_s: float = typer.Option(180.0, "--time-limit", min=10.0, max=600.0),
    cost_limit_usd: float = typer.Option(0.05, "--cost-limit-usd", min=0.000001, max=1.0),
    api_key_env: str = typer.Option(
        "OPEN_ROUTER_API_KEY", "--api-key-env",
        help="Environment variable read once for the ephemeral provider credential.",
    ),
) -> None:
    """Run the DeepSeek V4.1 Flash loop inside the helper after one host handoff.

    The APK performs every intermediate observation, model request, action, settle and check.
    The provider key is read from the named host environment variable for this run; it is never
    stored in the APK or included in the output.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        try:
            checks = json.loads(checks_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise UsageError(f"could not read model checks from {checks_file}: {exc}") from exc
        result = _route(
            engine,
            "run_model_on_device",
            goal=goal,
            checks=checks,
            max_steps=max_steps,
            time_limit_s=time_limit_s,
            cost_limit_usd=cost_limit_usd,
            api_key_env=api_key_env,
        )
        _emit(result, fmt)
        if not result.get("ok"):
            raise typer.Exit(1)

    _run(ctx, go)


@helper_app.command("tree")
def helper_tree_cmd(
    ctx: typer.Context,
    all_windows: bool = typer.Option(
        False, "--all-windows", help="Every window, not just the active one."
    ),
) -> None:
    """Read the hierarchy through the helper — no adb dump, no UiAutomation slot."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        agent = engine.platform.capability("device_agent")
        channel = agent.open_channel(engine.device.serial)
        try:
            result = channel.request("ui.tree", {"all_windows": all_windows})
        finally:
            channel.close()
        _emit({"ok": True, "action": "helper-tree", **result}, fmt)

    _run(ctx, go)


@helper_app.command("watch")
def helper_watch_cmd(
    ctx: typer.Context,
    timeout_ms: int = typer.Option(5000, "--timeout-ms", help="How long to listen."),
) -> None:
    """Stream pushed screen-change events until the timeout, then report them."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        agent = engine.platform.capability("device_agent")
        channel = agent.open_channel(engine.device.serial)
        try:
            channel.subscribe()
            collected = list(channel.events(timeout=max(0.0, timeout_ms / 1000.0)))
        finally:
            channel.close()
        _emit(
            {"ok": True, "action": "helper-watch", "count": len(collected), "events": collected},
            fmt,
        )

    _run(ctx, go)


mock_app = typer.Typer(
    help="HTTP mock map / record / replay (YAML cassettes under memory.dir/cassettes/).",
    no_args_is_help=True,
)
app.add_typer(mock_app, name="mock")


@mock_app.command("map")
def mock_map_cmd(
    ctx: typer.Context,
    method: str = typer.Argument(..., help="HTTP method (GET|POST|…)."),
    path: str = typer.Argument(..., help="Path to match (prefix or exact)."),
    status: int = typer.Option(200, "--status", help="Response status."),
    body: str | None = typer.Option(None, "--body", help="JSON or raw body string."),
    host: str | None = typer.Option(None, "--host", help="Restrict the rule to one host."),
    times: int = typer.Option(0, "--times", help="Fire at most N times (0 = unlimited)."),
) -> None:
    """Add a live mock rule (reloaded by the mitmproxy addon)."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.mock_map(method, path, status=status, body=body, host=host, times=times), fmt)

    _run(ctx, go)


@mock_app.command("rewrite")
def mock_rewrite_cmd(
    ctx: typer.Context,
    method: str = typer.Argument(..., help="HTTP method (GET|POST|…), or `*` for any."),
    path: str = typer.Argument(..., help="Path to match (prefix or exact)."),
    host: str | None = typer.Option(None, "--host", help="Restrict to one host."),
    query: str | None = typer.Option(None, "--query", help="Substring the query must contain."),
    request_body: str | None = typer.Option(
        None, "--request-body", help="Substring the request body must contain."
    ),
    status: int | None = typer.Option(None, "--status", help="Replace the response status."),
    header: list[str] = typer.Option(
        [], "--header", help="Set a response header, `Name: value` (repeatable)."
    ),
    body: str | None = typer.Option(None, "--body", help="Replace the whole response body."),
    set_json: list[str] = typer.Option(
        [], "--set", help="Set a JSON field, `a.b[0]=<json>` (repeatable)."
    ),
    delete_json: list[str] = typer.Option(
        [], "--delete", help="Delete a JSON field by path (repeatable)."
    ),
    replace: list[str] = typer.Option(
        [], "--replace", help="Literal body substitution, `old=>new` (repeatable)."
    ),
    times: int = typer.Option(0, "--times", help="Fire at most N times (0 = unlimited)."),
) -> None:
    """Patch the REAL response instead of stubbing it (reloaded by the mitmproxy addon).

    `mock map` answers from the rule and the server never sees the request. This lets the
    request through and edits what comes back — the status an app sees, a header, a JSON
    field — which is how you reproduce a server-side condition you cannot trigger on demand.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        # Parsed in here, not in the command body: `_run` is what turns a UsageError into
        # the one-line JSON envelope every other refusal uses. Raised outside it, a
        # malformed `--set` printed a forty-line Python traceback and exited 1 instead of 2.
        import json

        headers: dict[str, str] = {}
        for item in header:
            name, sep, value = item.partition(":")
            if not sep or not name.strip():
                raise UsageError(
                    f"--header {item!r} is not `Name: value`",
                    hint="Example: --header 'Retry-After: 30'.",
                )
            headers[name.strip()] = value.strip()

        sets: dict[str, Any] = {}
        for item in set_json:
            field, sep, raw = item.partition("=")
            if not sep or not field.strip():
                raise UsageError(
                    f"--set {item!r} is not `path=value`",
                    hint="Example: --set 'items[0].title=\"hi\"' or --set enabled=false.",
                )
            try:
                sets[field.strip()] = json.loads(raw)
            except json.JSONDecodeError:
                sets[field.strip()] = raw  # a bare string is the common case

        pairs: list[tuple[str, str]] = []
        for item in replace:
            old, sep, new = item.partition("=>")
            if not sep:
                raise UsageError(
                    f"--replace {item!r} is not `old=>new`",
                    hint="Example: --replace 'premium=>free'.",
                )
            pairs.append((old, new))

        _emit(
            engine.mock_rewrite(
                method,
                path,
                host=host,
                query=query,
                request_body=request_body,
                status=status,
                headers=headers or None,
                body=body,
                set_json=sets or None,
                delete_json=[d.strip() for d in delete_json] or None,
                replace=pairs or None,
                times=times,
            ),
            fmt,
        )

    _run(ctx, go)


@mock_app.command("record")
def mock_record_cmd(
    ctx: typer.Context,
    action: str = typer.Argument(..., help="start|stop"),
    name: str | None = typer.Argument(None, help="Cassette name (required for start)."),
) -> None:
    """Record traffic into a named YAML cassette."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.mock_record(action, name), fmt)

    _run(ctx, go)


@mock_app.command("replay")
def mock_replay_cmd(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Cassette name (or path to .yaml)."),
) -> None:
    """Load a cassette as live mock rules."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.mock_replay(name), fmt)

    _run(ctx, go)


@mock_app.command("list")
def mock_list_cmd(ctx: typer.Context) -> None:
    """Show the live mock mode, owner, and every armed rule with a stable id.

    Mock rules are a host-side sidecar that outlives the command that armed it — a stale rule
    from an unrelated earlier session is otherwise invisible until it silently stubs a request
    it should not. Run this before `mock map`/`mock replay` if you did not just start clean.
    """

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.mock_list(), fmt)

    _run(ctx, go)


@mock_app.command("clear")
def mock_clear_cmd(ctx: typer.Context) -> None:
    """Remove every mock rule and disarm mode (map/record) in one call."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.mock_clear(), fmt)

    _run(ctx, go)


@mock_app.command("rm")
def mock_rm_cmd(
    ctx: typer.Context,
    rule_id: str = typer.Argument(..., help="Rule id from `aua mock list`."),
) -> None:
    """Remove one mock rule by id."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        _emit(engine.mock_rm(rule_id), fmt)

    _run(ctx, go)


# --------------------------------------------------------------------------- suite


suite_app = typer.Typer(
    help="Run a YAML acceptance-criteria checklist (has / expect / wait_for).",
    no_args_is_help=True,
)
app.add_typer(suite_app, name="suite")


@suite_app.command("run")
def suite_run_cmd(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Suite YAML path, or `-` to read stdin."),
    continue_on_fail: bool = typer.Option(
        False,
        "--continue",
        help="Keep going after a failed check (default: stop on first fail).",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit structured JSON summary."),
) -> None:
    """Run each check via has/expect/wait. Exit 0 if all pass, 8 if any fail."""

    def go(engine: Engine, fmt: OutputFormat) -> None:
        import json

        from . import suite as suite_mod

        text = sys.stdin.read() if path == "-" else None
        payload = _route(
            engine,
            "suite_run",
            path=path,
            continue_on_fail=continue_on_fail,
            text=text,
        )
        result = suite_mod.SuiteResult(
            ok=bool(payload["ok"]),
            name=str(payload["name"]),
            results=[suite_mod.CheckResult(**r) for r in payload.get("results") or []],
            passed=int(payload.get("passed") or 0),
            failed=int(payload.get("failed") or 0),
            stopped_early=bool(payload.get("stopped_early")),
        )

        if as_json:
            indent = 2 if fmt is OutputFormat.pretty else None
            sep = None if indent else (",", ":")
            typer.echo(json.dumps(payload, indent=indent, separators=sep, ensure_ascii=False))
        else:
            typer.echo(suite_mod.render_summary(result))
        if not result.ok:
            raise typer.Exit(int(ExitCode.ASSERTION))

    _run(ctx, go)


# --------------------------------------------------------------------------- guide


run_app = typer.Typer(help="Keep one agent's CLI goal context and normalize returned evidence.")
app.add_typer(run_app, name="run")


@run_app.command("init")
def run_init_cmd(
    ctx: typer.Context,
    path: Path = typer.Argument(..., help="New private run context file; never overwritten."),
) -> None:
    """Freeze configuration for one goal without acquiring a device."""
    import json

    from .agent_results import normalize_result
    from .agent_run import create_run

    opts = _opts(ctx)
    try:
        config = opts.load().model_copy(deep=True)
        if opts.observe_fields is not None:
            config.output.observation_fields = opts.observe_fields
        if opts.observe_meta is not None:
            config.output.observation_meta = opts.observe_meta
        context = create_run(path, config, owner=opts.owner, needs=_split_needs(opts.needs))
        payload = normalize_result(
            {"ok": True, "path": str(path.expanduser().absolute())},
            command="run_init",
            context=context.public(),
        )
    except (AuaError, OSError) as error:
        failure = error if isinstance(error, AuaError) else ConfigError(str(error))
        typer.echo(json.dumps(normalize_result(failure.to_dict(), command="run_init")))
        raise typer.Exit(int(failure.exit_code)) from error
    typer.echo(json.dumps(payload, ensure_ascii=False))


@run_app.command(
    "exec", context_settings={"allow_extra_args": True, "ignore_unknown_options": True}
)
def run_exec_cmd(
    ctx: typer.Context,
    path: Path = typer.Argument(..., help="Run file created by `aua run init`."),
) -> None:
    """Run an existing AuA command once: run exec PATH -- session start --goal ..."""
    import json

    from .agent_results import normalize_result
    from .agent_run import execute_run

    try:
        root = ctx.find_root()
        if any(
            root.get_parameter_source(name) == click.core.ParameterSource.COMMANDLINE
            for name in root.params
        ):
            raise UsageError(
                "put per-call options after `run exec PATH --`; run-wide options belong on run init",
                code="run_context_usage",
            )
        arguments = list(ctx.args)
        if arguments[:1] == ["--"]:
            arguments = arguments[1:]
        payload, exit_code = execute_run(path, arguments)
    except (AuaError, OSError) as error:
        failure = error if isinstance(error, AuaError) else ConfigError(str(error))
        payload = normalize_result(failure.to_dict(), command="run_exec")
        exit_code = int(failure.exit_code)
    typer.echo(json.dumps(payload, ensure_ascii=False))
    if exit_code:
        raise typer.Exit(exit_code)


@app.command(cls=AnnotateCommand, name="guide")
def guide_cmd(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Emit the manual as structured JSON."),
    brief: bool = typer.Option(False, "--brief", help="Print the short session-protocol form."),
    emit_skill: str | None = typer.Option(
        None,
        "--emit-skill",
        metavar="[PATH]",
        help="Regenerate the Claude Code SKILL.md from this manual (default skill path).",
        show_default=False,
    ),
    emit_codex_metadata: str | None = typer.Option(
        None,
        "--emit-codex-metadata",
        metavar="[PATH]",
        help="Write deterministic Codex agents/openai.yaml metadata.",
        show_default=False,
    ),
) -> None:
    """Print the agent operating manual (the single source for the SKILL.md), §17b."""
    from . import guide as guide_mod

    opts = _opts(ctx)
    if emit_codex_metadata is not None:
        path = (
            Path("agents/openai.yaml")
            if emit_codex_metadata == ANNOTATE_DEFAULT
            else Path(emit_codex_metadata)
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(guide_mod.render_codex_agent_metadata(), encoding="utf-8")
        typer.echo(str(path))
        return
    if emit_skill is not None:
        skill_path = None if emit_skill == ANNOTATE_DEFAULT else emit_skill
        target = guide_mod.emit_skill(skill_path)
        typer.echo(str(target))
        return
    if as_json:
        import json

        fmt = opts.fmt()
        indent = None if fmt is OutputFormat.compact else 2
        sep = (",", ":") if fmt is OutputFormat.compact else None
        typer.echo(
            json.dumps(guide_mod.render_json(), indent=indent, separators=sep, ensure_ascii=False)
        )
        return
    typer.echo(guide_mod.render_brief() if brief else guide_mod.render_markdown())


# Aliases for discoverability: `aua skill` / `aua agent` behave like `aua guide`.
app.command(cls=AnnotateCommand, name="skill", hidden=True)(guide_cmd)
app.command(cls=AnnotateCommand, name="agent", hidden=True)(guide_cmd)


# --------------------------------------------------------------------------- mcp


@app.command()
def mcp(
    ctx: typer.Context,
    tool_profile: ToolProfile = typer.Option(
        ToolProfile.full,
        "--tool-profile",
        envvar="AUA_MCP_TOOL_PROFILE",
        help="Tool catalogue: full (default), web, web-compact for smaller agent replies, or mac for "
        "Mac apps with plain-text answers.",
    ),
    http: bool = typer.Option(
        False,
        "--http",
        help="Serve over HTTP for agents on other machines (docs/remote-mcp.md) instead of stdio.",
    ),
    host: str = typer.Option("127.0.0.1", "--host", help="With --http: address to listen on."),
    port: int = typer.Option(8765, "--port", help="With --http: port to listen on."),
    public_url: str | None = typer.Option(
        None,
        "--public-url",
        envvar="AUA_MCP_PUBLIC_URL",
        help="With --http: the address clients use, e.g. https://aua.example.com (default http://HOST:PORT).",
    ),
    allow_domain: list[str] = typer.Option(
        [],
        "--allow-domain",
        help="With --http and Google sign-in: a Google Workspace domain that may sign in (repeatable).",
    ),
    idle_timeout: int = typer.Option(
        3600, "--idle-timeout", help="With --http: end a session after this many idle seconds."
    ),
) -> None:
    """Run the MCP server over stdio (exposes the engine as MCP tools, §11), or over HTTP."""
    opts = _opts(ctx)
    if not http:
        from . import mcp_server

        mcp_server.run_stdio(opts.load(), tool_profile=tool_profile)
        return
    from . import mcp_http

    global_args: list[str] = []
    if opts.config:
        # Each session's `aua mcp` runs in its own workspace folder, where a relative path misses.
        global_args += ["--config", str(Path(opts.config).expanduser().resolve())]
    if opts.profile:
        global_args += ["--profile", opts.profile]
    if opts.platform:
        global_args += ["--platform", opts.platform]
    try:
        mcp_http.serve(
            opts.load(),
            host=host,
            port=port,
            tool_profile=tool_profile.value,
            public_url=public_url,
            allowed_domains=allow_domain,
            global_args=global_args,
            idle_timeout=idle_timeout,
        )
    except AuaError as err:
        emit_error(err)
        raise typer.Exit(int(err.exit_code)) from err


mcp_token_app = typer.Typer(
    help="Machine tokens for `aua mcp --http`: for scripts and for setups without Google sign-in.",
    no_args_is_help=True,
)
app.add_typer(mcp_token_app, name="mcp-token")


host_app = typer.Typer(
    help="This machine's limits for emulators and simulators, and what is free right now.",
    no_args_is_help=True,
)
app.add_typer(host_app, name="host")


@host_app.command("status")
def host_status_cmd(ctx: typer.Context) -> None:
    """Free memory and disk against the limits, plus who is waiting to boot or build."""
    import json

    from . import host

    typer.echo(json.dumps(host.status(_opts(ctx).load()), indent=2))


@host_app.command("limits")
def host_limits_cmd(
    ctx: typer.Context,
    min_free_memory_gb: float | None = typer.Option(
        None, "--min-free-memory-gb", help="Memory that must stay available before a boot."
    ),
    min_free_disk_gb: float | None = typer.Option(
        None, "--min-free-disk-gb", help="Disk space that must stay free before a boot."
    ),
    queue_wait_s: float | None = typer.Option(
        None, "--queue-wait-s", help="How long one call waits in the queue before host_busy."
    ),
    off: bool = typer.Option(False, "--off", help="Turn every limit off."),
) -> None:
    """Set this machine's limits in the user config (0 turns one off) and print the result."""
    import json

    from . import host
    from .config import user_config_path

    updates: dict[str, Any] = {}
    if off:
        updates.update(min_free_memory_gb=0, min_free_disk_gb=0)
    for key, value in (
        ("min_free_memory_gb", min_free_memory_gb),
        ("min_free_disk_gb", min_free_disk_gb),
        ("queue_wait_s", queue_wait_s),
    ):
        if value is not None:
            updates[key] = value
    path = user_config_path()
    try:
        limits = host.write_limits(updates, path) if updates else None
    except ValueError as err:
        emit_error(UsageError(str(err)))
        raise typer.Exit(int(ExitCode.USAGE)) from err
    payload = host.status(replace(_opts(ctx), _cfg=None).load())
    payload["action"] = "host-limits"
    payload["config_file"] = str(path)
    if limits is not None:
        payload["written"] = limits
    typer.echo(json.dumps(payload, indent=2))


@mcp_token_app.command("add")
def mcp_token_add(
    name: str = typer.Argument(..., help="Who the token is for, e.g. ci or alice."),
    ttl: str | None = typer.Option(
        None, "--ttl", help="Stop working after this long, e.g. 24h or 7d. Default: until revoked."
    ),
) -> None:
    """Create a token and print it once; only its hash is kept."""
    import json
    from datetime import UTC, datetime

    from . import mcp_http
    from .report import ttl_seconds

    try:
        ttl_s = ttl_seconds(ttl) if ttl is not None else None
        token = mcp_http.add_token(name, ttl_s=ttl_s)
    except UsageError as err:
        emit_error(err)
        raise typer.Exit(int(ExitCode.USAGE)) from err
    except ValueError as err:
        emit_error(UsageError(str(err)))
        raise typer.Exit(int(ExitCode.USAGE)) from err
    payload: dict[str, Any] = {"name": name, "token": token, "file": str(mcp_http.token_file())}
    expires = mcp_http.token_expiries().get(name)
    if expires is not None:
        payload["expires_at"] = datetime.fromtimestamp(expires, UTC).isoformat(timespec="seconds")
    typer.echo(json.dumps(payload))


@mcp_token_app.command("list")
def mcp_token_list() -> None:
    """List token names, and when the ones that expire do."""
    import json
    from datetime import UTC, datetime

    from . import mcp_http

    expires = {
        name: datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds")
        for name, at in sorted(mcp_http.token_expiries().items())
    }
    payload: dict[str, Any] = {"names": sorted(mcp_http.load_tokens())}
    if expires:
        payload["expires"] = expires
    typer.echo(json.dumps(payload))


@mcp_token_app.command("revoke")
def mcp_token_revoke(name: str = typer.Argument(..., help="Token name to revoke.")) -> None:
    """Revoke a token; new requests with it are refused at once."""
    import json

    from . import mcp_http

    if not mcp_http.revoke_token(name):
        emit_error(UsageError(f"no token named {name!r}"))
        raise typer.Exit(int(ExitCode.USAGE))
    typer.echo(json.dumps({"revoked": name}))


# ------------------------------------------------------------------- entry point

# Options declared on the top-level callback rather than on a command. Only the ones Click
# cannot be asked about are written out; the rest are read off the callback itself, because a
# hand-kept copy drifts. It drifted: `--owner`, `--needs` and `--page` were all absent, and a
# missing value-taking global makes `_first_subcommand` land on the option's *value*, so
# `aua --owner X analyze --fields id,text` rewrote `--fields` for a command that has one.
_STATIC_GLOBAL_OPTS: dict[str, bool] = {  # name -> takes a value
    "--platform": True,
    "--serial": True,
    "--config": True,
    "--format": True,
    "--profile": True,
    "--timeout": True,
    "--log-level": True,
    "--no-cache": False,
    "--with-image": False,
    # These read as per-command options — `tap --rid x --until "text:Chats"` is how anyone
    # writes it, and an agent that tried exactly that got a parse error, went to `tap --help`,
    # then fell back to the `--no-observe` + `analyze` pair the flags exist to replace. A
    # global that only parses in the unnatural position is a global nobody uses.
    "--observe-fields": True,
    "--until": True,
    "--until-timeout": True,
    "--until-poll": True,
}


@lru_cache(maxsize=1)
def _global_opts(root: click.Command | None = None) -> dict[str, bool]:
    try:
        import typer.main

        found = dict(_STATIC_GLOBAL_OPTS)
        command = root if root is not None else typer.main.get_command(app)
        for param in command.params:
            takes_value = not getattr(param, "is_flag", False)
            for name in [*getattr(param, "opts", []), *getattr(param, "secondary_opts", [])]:
                if name.startswith("--"):
                    found[name] = takes_value
        return found
    except Exception:  # introspection must never break the CLI
        return dict(_STATIC_GLOBAL_OPTS)


def _defines_option(argv: list[str], name: str, root: click.Command | None = None) -> bool:
    """Does the subcommand *argv* addresses declare *name* itself?

    Several commands legitimately reuse a global name for their own purpose - `emulator
    stop --serial` names the emulator to kill, and an export command's `--format` means
    gif|mp4. Those must keep winning, so the option is only moved when the target command
    has no opinion about it.
    """
    try:
        import click
        import typer.main

        cmd: Any = root if root is not None else typer.main.get_command(app)
        for token in argv:
            if token.startswith("-"):
                break
            if not isinstance(cmd, click.Group):
                break
            nxt = cmd.get_command(click.Context(cmd), token)
            if nxt is None:
                break
            cmd = nxt
        params = getattr(cmd, "params", [])
        return any(name in getattr(p, "opts", []) for p in params)
    except Exception:  # introspection must never break the CLI
        return True


def _first_subcommand(head: list[str], root: click.Command | None = None) -> int | None:
    """Index of the subcommand token, skipping the *values* of value-taking globals.

    A bare "first token that does not start with `-`" scan lands on the value instead: in
    ``--serial emulator-5558 tap ...`` it picks ``emulator-5558`` at index 1, so every later
    option looks like it sits after the subcommand and hoisting quietly stops. That is the
    common shape — an agent passes ``--serial`` on every call — so `aua --serial X analyze
    --format json` never got the fix that `aua analyze --format json` did.

    Only globals are legal before the subcommand, so consuming their values here is safe.
    """
    i = 0
    while i < len(head):
        tok = head[i]
        if not tok.startswith("-"):
            return i
        base, eq, _ = tok.partition("=")
        # `--opt=value` carries its value inline; `--opt value` eats the next token.
        i += 1 if eq or not _global_opts(root).get(base, False) else 2
    return None


def alias_fields_on_actions(argv: list[str], *, root: click.Command | None = None) -> list[str]:
    """`--fields` on an action means the global `--observe-fields`; accept it as that.

    `analyze --fields id,text` is how every caller learns to project element columns, so it is
    what they then type on `tap-and-analyze`. That is not a different concept — both name the
    columns of the element rows being returned — so a second spelling is fragmentation, not
    precision, and Click answered it with "No such option '--fields'. (Did you mean one of:
    '--first', '--rid'?)". Measured 2026-08-10: an agent took that at face value and piped the
    whole JSON response through `jq` for the rest of the run.

    This is an alias, unlike the guessed command names, because the two spellings do the same
    thing to the same data. `--text` on `input` was refused precisely because it did not.

    Only rewritten when the target command has no `--fields` of its own, so `analyze` keeps hers.
    """
    end = argv.index("--") if "--" in argv else len(argv)
    head, tail = argv[:end], argv[end:]
    if not any(a == "--fields" or a.startswith("--fields=") for a in head):
        return argv
    start = _first_subcommand(head, root)
    if start is None or _defines_option(head[start:], "--fields", root):
        return argv
    out: list[str] = []
    for arg in head:
        if arg == "--fields":
            out.append("--observe-fields")
        elif arg.startswith("--fields="):
            out.append("--observe-fields=" + arg.split("=", 1)[1])
        else:
            out.append(arg)
    # The tail may be literal input text or a nested `run exec` command. Its own
    # parser decides what flags mean; the outer command must preserve it verbatim.
    return out + tail


def hoist_global_options(argv: list[str], *, root: click.Command | None = None) -> list[str]:
    """Move top-level options that were written after the subcommand to the front.

    `aua analyze --format json` is the single most repeated mistake in this project -
    across sessions, models and a documented warning. Click is right that `--format` binds
    to the group, but being right costs an agent a failed call, a wasted turn, and a detour
    into `--help`; the intent was never ambiguous. So accept both spellings.

    Only moves an option the target command does not define itself, and stops at `--` so a
    literal argument is never touched.
    """
    if not argv:
        return argv
    end = argv.index("--") if "--" in argv else len(argv)
    head, tail = argv[:end], argv[end:]

    # Everything before the first subcommand token is already global.
    first_cmd = _first_subcommand(head, root)
    if first_cmd is None:
        return argv

    hoisted: list[str] = []
    kept: list[str] = []
    globals_ = _global_opts(root)
    i = 0
    while i < len(head):
        tok = head[i]
        base, eq, inline = tok.partition("=")
        if i > first_cmd and base in globals_ and not _defines_option(head[first_cmd:], base, root):
            takes_value = globals_[base]
            if eq:
                hoisted.append(tok)
            elif takes_value and i + 1 < len(head) and not head[i + 1].startswith("-"):
                hoisted.extend([base, head[i + 1]])
                i += 1
            else:
                hoisted.append(base)
        else:
            kept.append(tok)
        i += 1
    return hoisted + kept + tail


# --------------------------------------------------------------- removed short aliases

#: Action verbs that used to also exist under their bare name. Each bare alias performed the
#: action but returned a *weaker* response than its ``-and-analyze`` twin, so a caller reaching
#: for the obvious short name silently got less, then spent a second round-trip on ``analyze``
#: to recover what the first call could have returned.
#:
#: Measured on one downstream suite (2026-08-08, 2322 invocations): ``tap-and-analyze`` was used
#: **zero** times while bare ``tap`` followed by a separate ``analyze`` happened 255 times - 36%
#: of every tap. Of 665 bare-``tap`` results, 509 carried no observation at all.
#:
#: They were hidden from ``--help`` in 100a392 and that did not work, because **a hidden alias
#: still answers**. Nothing ever corrects the caller, so the habit survives in agent memory, in
#: downstream docs, and in prompts. Removing them costs one failed call and fixes the caller for
#: the rest of the session - which is the whole point of failing loudly instead of quietly
#: returning less. The equivalent short names were already removed from the MCP surface.
_REMOVED_ACTION_ALIASES = (
    "tap",
    "click",
    "long-press",
    "double-tap",
    "input",
    "clear",
    "swipe",
    "scroll",
    "scroll-to",
    "expect",
    "key",
    "hide-keyboard",
    "open",
    "wait",
    "paste",
    "erase",
    "await",
)


class RemovedCommand(AuaError):
    """A short action alias that no longer exists, answered with its replacement."""

    exit_code = ExitCode.USAGE
    code = "removed_command"


def _register_removed_alias(
    old: str,
    *,
    target: typer.Typer | None = None,
    replacement: str | None = None,
    prefix: str = "",
) -> None:
    """Register ``old`` as a command that fails, naming the replacement."""
    target = app if target is None else target
    replacement = replacement or f"{old}-and-analyze"
    spoken = f"{prefix}{old}"

    def _removed(ctx: typer.Context) -> None:
        err = RemovedCommand(
            f"`aua {spoken}` was removed. Use `aua {replacement}` instead.",
            hint=(
                f"`{replacement}` performs the same action and returns the resulting screen "
                "in the same response, so a follow-up `analyze` is not needed. "
                "The replacement rejects --no-observe before performing the action."
            ),
        )
        emit_error(err)
        raise typer.Exit(int(err.exit_code))

    _removed.__name__ = "removed_" + old.replace("-", "_")
    # `add_help_option=False` is the point of this call, not a detail. With Click's built-in
    # `--help`, a removed command renders a plausible, empty options page and exits 0 — so the
    # careful caller who checks help BEFORE guessing is told the command exists and takes nothing,
    # while the caller who just guesses gets the correct error. Three of four lanes in the
    # 2026-08-08 probe hit exactly that. Turning help off routes `--help` into the callback below,
    # which names the replacement and exits 2 like every other invocation.
    target.command(
        name=old,
        hidden=True,
        add_help_option=False,
        context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    )(_removed)


for _removed_alias in _REMOVED_ACTION_ALIASES:
    _register_removed_alias(_removed_alias)


def _install_command_accounting(target: typer.Typer) -> None:
    """Use the same safe parser/help accounting for every registered command."""
    from typer.models import DefaultPlaceholder

    def unset(value: Any) -> bool:
        if isinstance(value, DefaultPlaceholder):
            value = value.value
        return value is None or value in (TyperCommand, TyperGroup)

    for command in target.registered_commands:
        if unset(command.cls):
            command.cls = JournalCommand
    for group in target.registered_groups:
        child = group.typer_instance
        if child is not None:
            if unset(group.cls) and unset(child.info.cls):
                child.info.cls = JournalGroup
            _install_command_accounting(child)


def _route_development(engine: Engine, method: str, **kwargs: Any) -> Any:
    result = _route(engine, method, **kwargs)
    if method == "journey_start" and isinstance(result, dict):
        _hand_over_app(engine, result)
    return result


_register_development_commands(app, _run, _route_development, _emit)
_install_command_accounting(app)


def _invoked_app(argv: list[str]) -> typer.Typer:
    """The app with only the command that ``argv`` names, or all of it when help or doubt needs it.

    Building every command takes longer than most warm requests, and one call runs one command.
    """
    index = 0
    while index < len(argv) and argv[index].startswith("-"):
        name, joined, _ = argv[index].partition("=")
        takes_value = _STATIC_GLOBAL_OPTS.get(name)
        if takes_value is None:
            return app  # --help, --version, a short option or one that only the parser knows.
        index += 2 if takes_value and not joined else 1
    if index >= len(argv):
        return app
    wanted = argv[index]
    commands = [
        item for item in app.registered_commands
        if (item.name or typer.main.get_command_name(getattr(item.callback, "__name__", ""))) == wanted
    ]
    groups = [item for item in app.registered_groups if item.name == wanted]
    if not commands and not groups:
        return app  # A misspelled command is answered with suggestions from the whole list.
    one = shallow_copy(app)
    one.registered_commands, one.registered_groups = commands, groups
    return one


def run() -> None:
    """Console-script entry point: tolerate misplaced global options, then dispatch."""
    _invoked_app(sys.argv[1:])()


if __name__ == "__main__":  # pragma: no cover
    run()
