"""Named flows — Maestro-style journeys the CLI replays in one call (PRD §6b).

A flow is a YAML file of :class:`~.memory.RouteStep`-shaped steps, either **authored by
an agent directly** (it may never have walked the UI) or **materialized** from the
session's recent actions with ``aua flow save``. ``aua flow run <name>`` executes the
whole journey — taps, waits, asserts, cross-app auth legs — through the same step
executor ``goto`` uses, handing back a resumable step index on divergence. The point is
fewer agent iterations: the boring path to the screen under test becomes one call.

Design notes
------------
- **Filed per app.** A flow lives at ``<memory.dir>/flows/<package>/<name>.yaml``, the
  package being the one it *starts* in (``app:``). Its steps still cross packages by
  design — an auth leg runs in a browser — so the directory records the owner rather than
  a boundary the journey may not leave. A flow declaring no app stays in ``flows/``
  itself, which is also where every flow written before this layout still lives and still
  loads. A name is therefore no longer a unique address: :meth:`FlowStore.resolve`
  documents how one is resolved and when it is refused.
- **Privacy.** ``flow save`` never sees typed values (recording redacts them); inputs
  and redacted labels are materialized as ``${PARAM_n}`` placeholders for the agent to
  fill. Authored flows MAY carry literal text — that is their purpose (e.g. a test
  account label); they are local files under the user's memory dir.
- **Params.** ``${NAME}`` placeholders substitute from declared ``params:`` defaults
  overridden by ``--param NAME=value``; an empty default means required.
"""

from __future__ import annotations

import builtins
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .assertions import normalize_selector
from .atomic import atomic_create_text, atomic_write_text
from .errors import UsageError
from .memory import _LIFECYCLE_STEP_KINDS, REDACT_TOKENS, RouteStep, _safe

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .config import MemoryCfg

FLOW_SCHEMA_VERSION = 1

_PARAM_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_ARRIVAL_FIELDS = frozenset({"text", "rid", "id", "desc", "net", "log"})

# YAML step key (snake_case) → RouteStep.kind (kebab-case).
_KINDS = {
    "tap": "tap",
    "tap_point": "tap-point",
    "long_press": "long-press",
    "input": "input",
    "clear": "clear",
    "key": "key",
    "swipe": "swipe",
    "scroll": "scroll",
    "scroll_to": "scroll-to",
    "wait_for": "wait-for",
    "wait_stable": "wait-stable",
    "wait_ms": "wait-ms",
    "assert_visible": "assert-visible",
    "assert_not_visible": "assert-not-visible",
    "assert": "assert",
    "assert_order": "assert-order",
    "screenshot": "screenshot",
    "hide_keyboard": "hide-keyboard",
    "paste": "paste",
    "launch_app": "launch-app",
    "stop_app": "stop-app",
    "open_link": "open-link",
    "menu": "menu",
    "window": "app-window",
    "goto": "goto",
    "run_flow": "flow",  # alias; canonical render key is `flow` (listed last → wins _KEYS)
    "flow": "flow",
    "dev_profile": "dev-profile",
    "a11y_scroll": "a11y-scroll",
    "flags_apply": "flags-apply",
    "proxy_start": "proxy-start",
    "proxy_stop": "proxy-stop",
    "mock_replay": "mock-replay",
    "network_offline": "network-offline",
    "network_restore": "network-restore",
    "network_profile": "network-profile",
    "network_profile_restore": "network-profile-restore",
    # Cold-start setup: the things a flow could not do for itself.
    "clear_data": "clear-data",
    "db_execute": "db-execute",
    "prefs_write": "prefs-write",
}
_KEYS = {kind: key for key, kind in _KINDS.items()}
_ELEMENT_KINDS = ("tap", "long-press", "clear")
# For arg-carrying kinds, the natural mapping-form key name.
_ARG_ALIAS = {
    "tap-point": "point",
    "key": "name",
    "swipe": "direction",
    "scroll": "direction",
    "scroll-to": "text",
    "wait-for": "text",
    "assert-visible": "text",
    "assert-not-visible": "text",
    "screenshot": "name",
    "launch-app": "package",
    "stop-app": "package",
    "open-link": "uri",
    "menu": "path",
    "app-window": "title",
    "goto": "screen",
    "flow": "name",
    "dev-profile": "name",
    "flags-apply": "path",
    "mock-replay": "name",
    "network-profile": "name",
    "clear-data": "package",
    "prefs-write": "file",
}
# Accepted by `scroll_to: {direction: ...}` — the same vocabulary `_swipe_path` takes, so the
# flow surface and the CLI's `--direction` mean exactly one thing between them.
_SCROLL_DIRECTIONS = frozenset({"up", "down", "left", "right"})
_A11Y_SCROLL_DIRECTIONS = frozenset({"forward", "fwd", "down", "backward", "back", "up"})
_DEV_PROFILES = frozenset({"ac", "default"})
_NETWORK_PROFILES = frozenset({"wifi-only", "cellular-only", "slow", "lossy"})
# A prefs file is addressed by the basename Android stores it under, never by path: the step
# replaces the file it names, so a traversal would replace a different one. Kept here as well as
# in the device-side writer because a flow must be refused at load time, before it acts.
_PREFS_FILE_RE = re.compile(r"^[A-Za-z0-9_.\-]+\.(?:xml|plist)$")
# Saved flows use a finite semantic vocabulary so misspellings fail while the flow is parsed.
# The selected adapter still owns the native mapping and may explicitly reject a semantic key
# during whole-graph preflight. KEYCODE_* and numeric values remain accepted only for backwards
# compatibility with existing Android-authored flows.
_PORTABLE_FLOW_KEY_NAMES = frozenset(
    {
        "home",
        "back",
        "left",
        "right",
        "up",
        "down",
        "center",
        "menu",
        "search",
        "enter",
        "delete",
        "del",
        "recent",
        "recents",
        "volume_up",
        "volume_down",
        "volume_mute",
        "camera",
        "power",
    }
)
# Commands that desktop adapters find in the app's own menus, and chords such as cmd+shift+n.
_DESKTOP_FLOW_KEY_NAMES = frozenset(
    {
        "copy", "cut", "paste", "select-all", "undo", "redo", "find", "find-next", "new-tab",
        "close-tab", "next-tab", "previous-tab", "reopen-tab", "new-window", "close-window",
        "minimize", "full-screen", "open", "save", "print", "settings", "go-back", "go-forward",
        "reload", "zoom-in", "zoom-out",
    }
)
_CHORD_RE = re.compile(r"^(?:(?:cmd|command|ctrl|control|opt|option|alt|shift|fn)\+)+\S+$", re.IGNORECASE)
_LEGACY_KEYCODE_RE = re.compile(r"^KEYCODE_[A-Z0-9_]+$", re.IGNORECASE)
_BARE_KINDS = frozenset(
    {
        "wait-stable",
        "launch-app",
        "stop-app",
        "hide-keyboard",
        "paste",
        "proxy-start",
        "proxy-stop",
        "network-offline",
        "network-restore",
        "network-profile-restore",
        "clear-data",
    }
)


ArrivalStatus = Literal["mapped", "predicate_verified", "unverified"]


class Flow(BaseModel):
    model_config = ConfigDict(extra="ignore")
    schema_version: int = FLOW_SCHEMA_VERSION
    name: str
    app: str | None = None  # primary package: origin for package-relative steps / goto
    context_id: str | None = None  # recorded deterministic memory/feature context
    description: str | None = None
    aliases: list[str] = Field(default_factory=list)
    arrival: str | None = None
    arrival_screen: str | None = None  # mapped-screen proof, recognized during replay
    arrival_status: ArrivalStatus | None = None
    params: dict[str, str] = Field(default_factory=dict)  # "" = required, else default
    steps: list[RouteStep]

    @model_validator(mode="after")
    def _arrival_contract(self) -> Flow:
        if self.arrival_status == "mapped" and not self.arrival_screen:
            raise ValueError("arrival_status `mapped` requires `arrival_screen`")
        if self.arrival_status == "predicate_verified" and not self.arrival:
            raise ValueError("arrival_status `predicate_verified` requires `arrival`")
        if self.arrival_status == "unverified" and self.arrival_screen:
            raise ValueError("arrival_status `unverified` cannot claim `arrival_screen`")
        if self.arrival_screen and self.arrival_status != "mapped":
            raise ValueError("arrival_screen requires arrival_status `mapped`")
        return self


class SelectorResilience(BaseModel):
    """Value-free disclosure of how well one selector survives a later replay."""

    model_config = ConfigDict(extra="forbid")
    step: str | None = None
    selector: Literal["rid", "desc", "text", "id", "composite", "none"]
    strength: Literal["strong", "medium", "weak", "frame_only", "unknown", "missing"]
    localization_risk: bool
    cross_frame: bool
    index_sensitive: bool = False
    reason: str


def describe_selector_resilience(
    *,
    rid: str | None = None,
    desc: str | None = None,
    text: str | None = None,
    element_id: int | None = None,
    index: int | None = None,
    step: str | None = None,
    legacy_composite: bool = False,
) -> SelectorResilience:
    """Classify a selector without echoing its potentially private value.

    Resource ids normally survive both frame churn and localization. Content descriptions are
    semantic but may be translated; visible text is the most translation/copy-sensitive replay
    selector. AUA's integer element id is intentionally valid only for the current observation,
    so it must never be presented as a saved-flow selector.
    """
    positional = index is not None
    selector: Literal["rid", "desc", "text", "id", "composite", "none"]
    strength: Literal["strong", "medium", "weak", "frame_only", "unknown", "missing"]
    if legacy_composite and any((rid, desc, text)):
        selector = "composite"
        strength = "unknown"
        localization_risk = bool(desc or text)
        cross_frame = False
        reason = (
            "legacy selector may fall back across resource id, description, and visible text; "
            "no single replay tier or cross-frame guarantee was recorded"
        )
    elif rid:
        selector = "rid"
        strength = "strong"
        localization_risk = False
        cross_frame = True
        reason = "resource id is stable across observations and independent of translated copy"
    elif desc:
        selector = "desc"
        strength = "medium"
        localization_risk = True
        cross_frame = True
        reason = "content description is semantic but may change with localization or copy"
    elif text:
        selector = "text"
        strength = "weak"
        localization_risk = True
        cross_frame = True
        reason = "visible text is replayable but sensitive to localization and copy changes"
    elif element_id is not None:
        selector = "id"
        strength = "frame_only"
        localization_risk = False
        cross_frame = False
        reason = "integer element id belongs only to the observation that produced it"
    else:
        selector = "none"
        strength = "missing"
        localization_risk = False
        cross_frame = False
        reason = "no semantic selector was captured"
    if positional:
        reason += "; positional index also depends on match ordering"
    return SelectorResilience(
        step=step,
        selector=selector,
        strength=strength,
        localization_risk=localization_risk,
        cross_frame=cross_frame,
        index_sensitive=positional,
        reason=reason,
    )


def recorded_selector_resilience(
    steps: Sequence[RouteStep], where: str = ""
) -> list[SelectorResilience]:
    """Describe every recorded element selector, including nested flow blocks."""
    out: list[SelectorResilience] = []
    selector_kinds = {"tap", "long-press", "input", "clear", "a11y-scroll"}
    for index, route_step in enumerate(steps, start=1):
        at = f"{where}step {index}" if where else f"step {index}"
        if route_step.kind in selector_kinds:
            selected = route_step.by
            out.append(
                describe_selector_resilience(
                    rid=(route_step.resource_id if selected in {None, "id", "rid"} else None),
                    desc=(route_step.content_desc if selected in {None, "desc"} else None),
                    text=(route_step.label if selected in {None, "text"} else None),
                    index=route_step.index,
                    step=at,
                    legacy_composite=selected is None,
                )
            )
        if route_step.substeps:
            out.extend(recorded_selector_resilience(route_step.substeps, f"{at} > "))
    return out


# --------------------------------------------------------------------------- parsing


def _step_error(index: int, msg: str, hint: str | None = None) -> UsageError:
    return UsageError(f"flow step {index + 1}: {msg}", hint=hint)


#: What `analyze` puts in front of a published element id, and whether a saved flow can use it.
#: Only `rid:` names something a *later* frame can resolve. The rest are fingerprints of the frame
#: they were published in — `tx:` hashes the visible text, `cd:` the description, `geo:`/`px:`
#: encode position — so they identify an element this run and nothing at all next run.
_PUBLISHED_ID_PREFIXES: dict[str, str | None] = {
    "rid": None,  # the resource id itself, once the prefix is removed
    "tx": "text",
    "cd": "desc",
    "geo": None,
    "px": None,
    "el": None,  # Runtime handles are not reusable selectors for saved flows.
}


def _resource_id(value: Any, *, field: str, index: int) -> str | None:
    """A resource id, accepting the ``rid:``-prefixed form ``analyze`` publishes.

    ``aua analyze`` reports a node as ``"id": "rid:navBarPrimary"`` while a flow's ``id:`` wants the
    resource id bare, and pasting the published value across produced ``element_not_found`` — the
    worst shape of failure available, because the flow reads correctly and the control really is on
    screen. The two spellings now mean the same thing.

    The other published prefixes are refused by name rather than passed through. ``tx:9db2c18ecb``
    sits in the same output right beside ``rid:``, looks equally like a selector, and is a hash of
    this frame's text: it cannot resolve in a saved flow and would fail later, somewhere else, with
    no clue as to why. Better to say so here, and say which field to use instead.

    Android's fully-qualified ``com.example.app:id/navBarPrimary`` carries a colon of its own and is
    left alone — its head is a package name, not one of these prefixes.
    """

    text = _string(value, field=field, index=index)
    if text is None:
        return None
    head, separator, tail = text.partition(":")
    if not separator or head not in _PUBLISHED_ID_PREFIXES:
        return text
    if head == "rid":
        if not tail.strip():
            raise _step_error(index, f"{field} is just the `rid:` prefix with no resource id")
        return tail
    instead = _PUBLISHED_ID_PREFIXES[head]
    raise _step_error(
        index,
        f"{field} is `{head}:` — a published id for one frame, not a selector a saved flow can use",
        hint=(
            f"`{head}:` fingerprints the element as it appeared in that observation. "
            + (
                f"Use `{instead}:` with the element's actual {'visible text' if instead == 'text' else 'content description'} instead."
                if instead
                else "It encodes position, which moves. Use `id:` with the resource id, or "
                "`text:`/`desc:` with what the element says."
            )
        ),
    )


def _strict_int(value: Any, *, field: str, index: int, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _step_error(index, f"{field} must be an integer, got {value!r}")
    if value < minimum:
        qualifier = "positive" if minimum == 1 else f"at least {minimum}"
        raise _step_error(index, f"{field} must be {qualifier}, got {value!r}")
    return value


def _strict_bool(value: Any, *, field: str, index: int) -> bool:
    if not isinstance(value, bool):
        raise _step_error(index, f"{field} must be true or false, got {value!r}")
    return value


def _string(value: Any, *, field: str, index: int, optional: bool = True) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str):
        raise _step_error(index, f"{field} must be a string, got {type(value).__name__}")
    if not value.strip():
        raise _step_error(index, f"{field} must not be empty")
    return value


def _key_string(value: Any, *, field: str, index: int) -> str:
    """Return a key in the finite saved-flow vocabulary.

    YAML decodes an unquoted legacy Android numeric keycode as an integer. Accept that one
    lossless scalar conversion for compatibility. The selected adapter gets the final say during
    execution preflight, so it can map or explicitly reject any otherwise valid saved-flow key.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        if value < 0:
            raise _step_error(index, f"{field} numeric value must not be negative")
        value = str(value)
    parsed = _string(value, field=field, index=index, optional=False)
    assert parsed is not None  # optional=False
    candidate = parsed.strip()
    # Preserve the legacy numeric-keycode shorthand without turning a negative YAML integer into
    # an apparently valid platform key after the scalar-to-string compatibility conversion.
    if candidate.startswith("-") and candidate[1:].isdigit():
        raise _step_error(index, f"{field} numeric value must not be negative")
    if not (
        candidate.casefold() in _PORTABLE_FLOW_KEY_NAMES | _DESKTOP_FLOW_KEY_NAMES
        or _CHORD_RE.fullmatch(candidate)
        or _LEGACY_KEYCODE_RE.fullmatch(candidate)
        or candidate.isdigit()
    ):
        raise _step_error(
            index,
            f"{field} is not a supported saved-flow key: {value!r}",
            hint=(
                "Use one of "
                + ", ".join(sorted(_PORTABLE_FLOW_KEY_NAMES))
                + ", or a legacy KEYCODE_* or numeric keycode."
            ),
        )
    return candidate


def _tap_point(value: str, *, field: str, index: int) -> str:
    """Validate and canonicalize the coordinate grammar consumed by Engine._parse_point."""
    parts = value.replace(" ", "").split(",")
    if len(parts) == 2:
        try:
            x, y = (int(round(float(part))) for part in parts)
        except (OverflowError, ValueError):
            pass
        else:
            if x >= 0 and y >= 0:
                return f"{x},{y}"
    raise _step_error(
        index,
        f"{field} must be two non-negative coordinates written as `x,y`, got {value!r}",
    )


def _prefs_file(name: str, *, index: int) -> str:
    """A preference basename; preserve explicit platform suffixes, default to Android XML."""
    value = name.strip()
    if value and not value.endswith((".xml", ".plist")):
        value = f"{value}.xml"
    if not _PREFS_FILE_RE.fullmatch(value) or value.startswith("."):
        raise _step_error(
            index,
            f"prefs_write `file:` must be a preference basename, got {name!r}",
            hint="Use an Android .xml or an iOS .plist basename — not a path.",
        )
    return value


def _prefs_values(raw: dict[Any, Any], *, index: int) -> dict[str, Any]:
    """Accept only the scalars a SharedPreferences entry can hold, keeping their YAML types.

    The type is the payload here: it decides whether the entry is written as ``<boolean>`` or
    ``<string>``, and the app's getter throws on the wrong one. So a container is refused
    rather than stringified, and ``null`` is refused rather than read as a deletion — nothing
    in this step removes a key, and guessing would remove app state the flow never named.
    """
    values: dict[str, Any] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise _step_error(index, f"prefs_write key must be a non-empty string, got {key!r}")
        if isinstance(value, float) and not math.isfinite(value):
            raise _step_error(index, f"prefs_write value for {key!r} must be finite")
        if isinstance(value, bool | int | float | str):
            values[key] = value
            continue
        raise _step_error(
            index,
            f"prefs_write value for {key!r} must be a string, number, or boolean, "
            f"got {type(value).__name__}",
            hint="String sets and key deletion are not part of this step.",
        )
    return values


def _normalize_arg(kind: str, value: str, *, field: str, index: int) -> str:
    """Fail at YAML load time when Engine would reject a known finite-vocabulary argument."""
    # A flow template is not executable yet.  Preserve placeholder-bearing arguments until
    # ``resolve_params`` supplies their values, then validate the fully materialized graph with
    # ``validate_resolved_steps`` before any caller can execute it.
    if _PARAM_RE.search(value):
        return value
    if kind == "key":
        return _key_string(value, field=field, index=index)
    if kind == "tap-point":
        return _tap_point(value, field=field, index=index)
    if kind in {"swipe", "scroll"}:
        normalized = value.strip().lower()
        if normalized not in _SCROLL_DIRECTIONS:
            raise _step_error(
                index,
                f"{field} must be one of {', '.join(sorted(_SCROLL_DIRECTIONS))}, got {value!r}",
            )
        return normalized
    if kind == "a11y-scroll":
        normalized = value.strip().lower()
        if normalized not in _A11Y_SCROLL_DIRECTIONS:
            raise _step_error(
                index,
                f"{field} must be one of "
                f"{', '.join(sorted(_A11Y_SCROLL_DIRECTIONS))}, got {value!r}",
            )
        return normalized
    if kind == "dev-profile":
        normalized = value.strip().lower()
        if normalized not in _DEV_PROFILES:
            raise _step_error(
                index,
                f"{field} must be `ac` or `default`, got {value!r}",
            )
        return normalized
    if kind == "network-profile":
        normalized = value.strip().lower().replace("_", "-")
        if normalized not in _NETWORK_PROFILES:
            raise _step_error(
                index,
                f"{field} must be one of {', '.join(sorted(_NETWORK_PROFILES))}, got {value!r}",
            )
        return normalized
    return value


def _top_string(data: dict[str, Any], field: str) -> str | None:
    value = data.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise UsageError(f"flow `{field}:` must be a string, got {type(value).__name__}")
    if not value.strip():
        raise UsageError(f"flow `{field}:` must not be empty")
    return value


def _arrival_status(data: dict[str, Any]) -> ArrivalStatus | None:
    value = _top_string(data, "arrival_status")
    if value is None:
        return None
    if value == "mapped":
        return "mapped"
    if value == "predicate_verified":
        return "predicate_verified"
    if value == "unverified":
        return "unverified"
    raise UsageError(
        "flow `arrival_status:` must be `mapped`, `predicate_verified`, or `unverified`"
    )


def validate_arrival_predicate(predicate: str) -> None:
    """Validate the action-bound arrival grammar without importing :mod:`engine`.

    This is the save-time half of the same deliberately small comma-separated grammar used by
    runtime awaits. A reusable flow must contain positive evidence that something arrived;
    absence-only conditions such as ``!text:Loading`` are useful waits but cannot prove arrival.
    """
    raw = (predicate or "").strip()
    if not raw:
        raise UsageError("flow arrival needs a predicate")

    chunks: list[str] = []
    current: list[str] = []
    escaped = False
    for char in raw:
        if escaped:
            if char in {",", "\\"}:
                current.append(char)
            else:
                current.extend(("\\", char))
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ",":
            chunks.append("".join(current))
            current = []
        else:
            current.append(char)
    if escaped:
        raise UsageError("flow arrival predicate ends with an incomplete escape")
    chunks.append("".join(current))

    terms = 0
    positive = False
    for chunk in chunks:
        piece = chunk.strip()
        if not piece:
            continue
        negated = piece.startswith("!")
        body = piece[1:].strip() if negated else piece
        prefix, separator, value = body.partition(":")
        if not separator or not value.strip():
            raise UsageError(f"flow arrival term {piece!r} needs a <field>:<value> form")
        field = prefix.strip().lower()
        if field not in _ARRIVAL_FIELDS:
            raise UsageError(f"flow arrival term {piece!r} names an unknown field {field!r}")
        terms += 1
        positive = positive or not negated
    if not terms:
        raise UsageError("flow arrival needs at least one term")
    if not positive:
        raise UsageError(
            "flow arrival needs at least one positive arrival term",
            hint="Add text:, rid:, desc:, net:, or log: evidence that proves arrival.",
        )


def _parse_step(item: Any, index: int) -> RouteStep:
    if isinstance(item, dict) and len(item) == 1:
        ((key, value),) = item.items()
        if key in ("repeat", "retry"):
            if not isinstance(value, dict):
                raise _step_error(index, f"{key} needs a mapping with `steps:`")
            composite = dict(value)
            raw_sub = composite.pop("steps", None)
            commands = composite.pop("commands", None)
            if raw_sub is not None and commands is not None:
                raise _step_error(index, f"{key} accepts `steps:` or `commands:`, not both")
            raw_sub = raw_sub if raw_sub is not None else commands
            if not isinstance(raw_sub, list) or not raw_sub:
                raise _step_error(index, f"{key} needs a non-empty `steps:` list")
            substeps = [_parse_step(sub, index * 100 + j) for j, sub in enumerate(raw_sub)]
            if key == "repeat":
                raw_times = composite.pop("times", None)
                raw_count = composite.pop("count", None)
                if raw_times is not None and raw_count is not None:
                    raise _step_error(index, "repeat accepts `times:` or `count:`, not both")
                count = raw_times if raw_times is not None else raw_count
                times = (
                    1
                    if count is None
                    else _strict_int(count, field="repeat count", index=index, minimum=1)
                )
                if composite:
                    raise _step_error(
                        index,
                        "unknown keys for repeat: " + ", ".join(sorted(map(str, composite))),
                    )
                return RouteStep(kind="repeat", repeat=times, substeps=substeps)
            retry_values = [
                (field, composite.pop(field))
                for field in ("max_retries", "maxRetries", "times")
                if field in composite
            ]
            if len(retry_values) > 1:
                raise _step_error(
                    index, "retry accepts only one of `max_retries:`, `maxRetries:`, or `times:`"
                )
            max_retries = (
                3
                if not retry_values
                else _strict_int(
                    retry_values[0][1], field="retry max_retries", index=index, minimum=1
                )
            )
            if composite:
                raise _step_error(
                    index,
                    "unknown keys for retry: " + ", ".join(sorted(map(str, composite))),
                )
            return RouteStep(kind="retry", max_retries=max_retries, substeps=substeps)
    if isinstance(item, str):
        # Bare-string steps that need no argument (like Maestro's `- stopApp`).
        if _KINDS.get(item) in _BARE_KINDS:
            return RouteStep(kind=_KINDS[item])
        raise _step_error(
            index,
            f"a bare string step must be one of {', '.join(sorted(_BARE_KINDS))}, got {item!r}",
        )
    if not isinstance(item, dict) or len(item) != 1:
        raise _step_error(index, 'expected a single-key mapping like `tap: "Send"`')
    ((key, value),) = item.items()
    if not isinstance(key, str):
        raise _step_error(index, f"step kind must be a string, got {type(key).__name__}")
    kind = _KINDS.get(key)
    if kind is None:
        raise _step_error(
            index,
            f"unknown step kind {key!r}",
            hint="known kinds: " + ", ".join(sorted(_KINDS)),
        )

    if value is None:
        value = {}
    if kind == "key" and isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if kind == "wait-ms" and isinstance(value, int) and not isinstance(value, bool):
        # `wait_ms: 500` is the natural shorthand for a fixed delay; fold it into the same
        # mapping shape the dedicated branch below accepts (`{timeout_ms: 500}`) so there is
        # exactly one place that validates the duration.
        value = {"timeout_ms": value}
    if isinstance(value, str):
        if kind == "prefs-write":
            # Reached before the generic `_ARG_ALIAS` shortcut, which would otherwise accept
            # `prefs_write: settings.xml` and build a step that writes nothing.
            raise _step_error(
                index,
                "prefs_write needs a mapping: "
                "`prefs_write: {file: settings.xml, values: {key: value}}`",
            )
        if kind in _ELEMENT_KINDS:
            selector = _string(value, field=f"{key} selector", index=index, optional=False)
            assert selector is not None  # optional=False
            return RouteStep(kind=kind, label=selector)
        if kind in _ARG_ALIAS:
            arg = _string(value, field=f"{key} {_ARG_ALIAS[kind]}", index=index, optional=False)
            assert arg is not None  # optional=False
            return RouteStep(
                kind=kind,
                arg=_normalize_arg(
                    kind,
                    arg,
                    field=f"{key} {_ARG_ALIAS[kind]}",
                    index=index,
                ),
            )
        if kind == "wait-stable":
            return RouteStep(kind=kind)
        raise _step_error(index, "input needs a mapping: `input: {id: ..., text: ...}`")
    if not isinstance(value, dict):
        raise _step_error(
            index, f"step value must be a string or mapping, got {type(value).__name__}"
        )

    v = dict(value)
    kw: dict[str, Any] = {"kind": kind}
    if kind == "assert":
        explicit_by = v.pop("by", None)
        if explicit_by not in (None, "id", "desc", "text"):
            raise _step_error(index, "assert `by:` must be id, desc, or text")
        raw_id = v.pop("id", None)
        raw_rid = v.pop("rid", None)
        if raw_id is not None and raw_rid is not None:
            raise _step_error(index, "assert accepts `id:` or `rid:`, not both")
        kw["resource_id"] = _resource_id(
            raw_id if raw_id is not None else raw_rid, field="assert id", index=index
        )
        kw["content_desc"] = _string(v.pop("desc", None), field="assert desc", index=index)
        kw["label"] = _string(v.pop("text", None), field="assert text", index=index)
        kw["by"] = explicit_by
        if sum(bool(value) for value in (kw["resource_id"], kw["content_desc"], kw["label"])) != 1:
            raise _step_error(
                index, "assert needs exactly one of `id:`/`rid:`, `desc:`, or `text:`"
            )
        if explicit_by == "id" and not kw["resource_id"]:
            raise _step_error(index, "assert `by: id` needs an `id:` selector")
        if explicit_by == "desc" and not kw["content_desc"]:
            raise _step_error(index, "assert `by: desc` needs a `desc:` selector")
        if explicit_by == "text" and not kw["label"]:
            raise _step_error(index, "assert `by: text` needs a `text:` selector")
        predicates: dict[str, Any] = {}
        for field in ("text_is", "text_contains"):
            if field in v:
                predicates[field] = _string(
                    v.pop(field), field=f"assert {field}", index=index, optional=False
                )
        for field in ("exists", "absent", "checked", "enabled", "selected", "focused", "first"):
            if field in v:
                predicates[field] = _strict_bool(v.pop(field), field=f"assert {field}", index=index)
        for field in ("within", "same_parent_as"):
            if field in v:
                try:
                    predicates[field] = normalize_selector(v.pop(field), field=f"assert {field}")
                except UsageError as exc:
                    raise _step_error(index, str(exc)) from exc
        if "contains_all" in v:
            raw_contains = v.pop("contains_all")
            if not isinstance(raw_contains, list) or not raw_contains:
                raise _step_error(index, "assert contains_all must be a non-empty selector list")
            try:
                predicates["contains_all"] = [
                    normalize_selector(
                        selector,
                        field=f"assert contains_all[{selector_index}]",
                    )
                    for selector_index, selector in enumerate(raw_contains)
                ]
            except UsageError as exc:
                raise _step_error(index, str(exc)) from exc
        if "count" in v:
            predicates["count"] = _strict_int(
                v.pop("count"), field="assert count", index=index, minimum=0
            )
        if predicates.get("exists") and predicates.get("absent"):
            raise _step_error(index, "assert `exists:` and `absent:` are mutually exclusive")
        for presence in ("exists", "absent"):
            if presence in predicates and predicates[presence] is False:
                raise _step_error(
                    index,
                    f"assert `{presence}: false` is ambiguous; omit it or use the opposite predicate",
                )
        count = predicates.get("count")
        state_predicates = {
            "text_is",
            "text_contains",
            "checked",
            "enabled",
            "selected",
            "focused",
            "within",
            "same_parent_as",
            "contains_all",
        }
        if count == 0 and state_predicates.intersection(predicates):
            raise _step_error(index, "assert `count: 0` cannot check state on a missing element")
        if count == 0 and predicates.get("exists"):
            raise _step_error(index, "assert `count: 0` conflicts with `exists: true`")
        if isinstance(count, int) and count > 0 and predicates.get("absent"):
            raise _step_error(index, "assert positive `count:` conflicts with `absent: true`")
        if predicates.get("absent") and {
            "within",
            "same_parent_as",
            "contains_all",
        }.intersection(predicates):
            raise _step_error(index, "assert `absent:` conflicts with structural predicates")
        kw["assertion"] = predicates or {"exists": True}
        if (nth := v.pop("index", None)) is not None:
            kw["index"] = _strict_int(nth, field="assert index", index=index, minimum=0)
    elif kind == "assert-order":
        axis = v.pop("axis", None)
        if axis not in ("horizontal", "vertical", "reading"):
            raise _step_error(
                index, "assert_order `axis:` must be horizontal, vertical, or reading"
            )
        raw_selectors = v.pop("selectors", None)
        if not isinstance(raw_selectors, list) or len(raw_selectors) < 2:
            raise _step_error(index, "assert_order needs at least two `selectors:`")
        selectors: list[dict[str, Any]] = []
        for selector_index, raw_selector in enumerate(raw_selectors):
            if not isinstance(raw_selector, dict):
                raise _step_error(
                    index, f"assert_order selector[{selector_index}] must be a mapping"
                )
            selector_body = dict(raw_selector)
            normalized: dict[str, Any] = {}
            for field in ("id", "rid", "text", "desc"):
                if field in selector_body:
                    normalized["rid" if field == "id" else field] = _string(
                        selector_body.pop(field),
                        field=f"assert_order selector[{selector_index}] {field}",
                        index=index,
                        optional=False,
                    )
            if len([key for key in ("rid", "text", "desc") if normalized.get(key)]) != 1:
                raise _step_error(
                    index,
                    f"assert_order selector[{selector_index}] needs exactly one of id/rid/text/desc",
                )
            if "index" in selector_body:
                normalized["index"] = _strict_int(
                    selector_body.pop("index"),
                    field=f"assert_order selector[{selector_index}] index",
                    index=index,
                    minimum=0,
                )
            if selector_body:
                raise _step_error(
                    index,
                    f"unknown keys for assert_order selector[{selector_index}]: "
                    + ", ".join(sorted(map(str, selector_body))),
                )
            selectors.append(normalized)
        kw["assertion"] = {"axis": axis, "selectors": selectors}
    elif kind in _ELEMENT_KINDS:
        explicit_by = v.pop("by", None)
        if explicit_by not in (None, "id", "desc", "text"):
            raise _step_error(index, f"{key} `by:` must be id, desc, or text")
        kw["resource_id"] = _resource_id(v.pop("id", None), field=f"{key} id", index=index)
        kw["content_desc"] = _string(v.pop("desc", None), field=f"{key} desc", index=index)
        raw_text = v.pop("text", None)
        raw_label = v.pop("label", None)
        if raw_text is not None and raw_label is not None:
            raise _step_error(index, f"{key} accepts `text:` or `label:`, not both")
        kw["label"] = _string(
            raw_text if raw_text is not None else raw_label,
            field=f"{key} text",
            index=index,
        )
        kw["by"] = explicit_by
        if not (kw["resource_id"] or kw["content_desc"] or kw["label"]):
            raise _step_error(index, f"{key} needs an `id:`, `desc:`, or `text:` selector")
        if explicit_by == "id" and not kw["resource_id"]:
            raise _step_error(index, f"{key} `by: id` needs an `id:` selector")
        if explicit_by == "desc" and not kw["content_desc"]:
            raise _step_error(index, f"{key} `by: desc` needs a `desc:` selector")
        if explicit_by == "text" and not kw["label"]:
            raise _step_error(index, f"{key} `by: text` needs a `text:` selector")
        if (nth := v.pop("index", None)) is not None:
            # Coercion is refused rather than applied: silently reading 1.5 as "the second
            # match" is the class of quiet guess `index:` was added to remove.
            if isinstance(nth, bool) or not isinstance(nth, int):
                raise _step_error(
                    index, f"{key} `index:` must be a whole number (0-based), got {nth!r}"
                )
            if nth < 0:
                raise _step_error(index, f"{key} `index:` must not be negative, got {nth!r}")
            kw["index"] = nth
    elif kind == "input":
        explicit_by = v.pop("by", None)
        if explicit_by not in (None, "id", "desc", "text"):
            raise _step_error(index, "input `by:` must be id, desc, or text")
        kw["resource_id"] = _resource_id(v.pop("id", None), field="input id", index=index)
        kw["content_desc"] = _string(v.pop("desc", None), field="input desc", index=index)
        kw["label"] = _string(v.pop("label", None), field="input label", index=index)
        raw_input = v.pop("text", None)
        if raw_input is not None and not isinstance(raw_input, str):
            raise _step_error(index, f"input text must be a string, got {type(raw_input).__name__}")
        kw["text"] = raw_input
        kw["submit"] = _strict_bool(v.pop("submit", False), field="input submit", index=index)
        if kw["text"] is None:
            raise _step_error(index, "input needs `text:` (a literal or ${PARAM})")
        kw["by"] = explicit_by
        if not (kw["resource_id"] or kw["content_desc"] or kw["label"]):
            raise _step_error(index, "input needs an `id:`, `desc:`, or `label:` field selector")
        if explicit_by == "id" and not kw["resource_id"]:
            raise _step_error(index, "input `by: id` needs an `id:` selector")
        if explicit_by == "desc" and not kw["content_desc"]:
            raise _step_error(index, "input `by: desc` needs a `desc:` selector")
        if explicit_by == "text" and not kw["label"]:
            raise _step_error(index, "input `by: text` needs a `label:` selector")
    elif kind in (
        "wait-stable",
        "hide-keyboard",
        "paste",
        "proxy-start",
        "proxy-stop",
        "network-offline",
        "network-restore",
        "network-profile-restore",
    ):
        pass
    elif kind == "wait-ms":
        # Not `_ARG_ALIAS` (that machinery is string-typed): the argument here is a duration.
        # Reuses `timeout_ms` — the field every wait-ish kind already carries — rather than
        # adding a new one; popped from `v` here so the generic `timeout_ms:` trailer below
        # sees nothing left to (harmlessly) re-apply.
        raw_ms = v.pop("timeout_ms", None)
        if raw_ms is None:
            raise _step_error(index, "wait_ms needs a `timeout_ms:` duration (or a bare integer)")
        kw["timeout_ms"] = _strict_int(raw_ms, field="wait_ms timeout_ms", index=index, minimum=1)
    elif kind == "a11y-scroll":
        explicit_by = v.pop("by", None)
        if explicit_by not in (None, "id", "desc", "text"):
            raise _step_error(index, "a11y_scroll `by:` must be id, desc, or text")
        raw_id = v.pop("id", None)
        raw_rid = v.pop("rid", None)
        if raw_id is not None and raw_rid is not None:
            raise _step_error(index, "a11y_scroll accepts `id:` or `rid:`, not both")
        kw["resource_id"] = _resource_id(
            raw_id if raw_id is not None else raw_rid,
            field="a11y_scroll id",
            index=index,
        )
        kw["content_desc"] = _string(v.pop("desc", None), field="a11y_scroll desc", index=index)
        raw_text = v.pop("text", None)
        raw_label = v.pop("label", None)
        if raw_text is not None and raw_label is not None:
            raise _step_error(index, "a11y_scroll accepts `text:` or `label:`, not both")
        kw["label"] = _string(
            raw_text if raw_text is not None else raw_label,
            field="a11y_scroll text",
            index=index,
        )
        kw["by"] = explicit_by
        if explicit_by == "id" and not kw["resource_id"]:
            raise _step_error(index, "a11y_scroll `by: id` needs an `id:` selector")
        if explicit_by == "desc" and not kw["content_desc"]:
            raise _step_error(index, "a11y_scroll `by: desc` needs a `desc:` selector")
        if explicit_by == "text" and not kw["label"]:
            raise _step_error(index, "a11y_scroll `by: text` needs a `text:` selector")
        direction = _string(
            v.pop("direction", "forward"),
            field="a11y_scroll direction",
            index=index,
            optional=False,
        )
        assert direction is not None  # optional=False
        kw["arg"] = _normalize_arg(
            kind,
            direction,
            field="a11y_scroll direction",
            index=index,
        )
        if not (kw["resource_id"] or kw["content_desc"] or kw["label"]):
            raise _step_error(
                index, "a11y_scroll needs an `id:`/`rid:`, `desc:`, or `text:` selector"
            )
    elif kind == "db-execute":
        # Structured because there is no single string that could carry it: the database and the
        # statement are both required and neither is a sensible default. Kept in `data` so the
        # assertion vocabulary that `goto` inspects is not widened by a write step.
        database = _string(v.pop("database", None), field="db_execute database", index=index)
        sql = _string(v.pop("sql", None), field="db_execute sql", index=index)
        if not database:
            raise _step_error(index, "db_execute needs a `database:` file name")
        if not sql:
            raise _step_error(index, "db_execute needs a `sql:` statement")
        payload: dict[str, Any] = {"database": database, "sql": sql}
        parameters = v.pop("parameters", None)
        if parameters is not None:
            if not isinstance(parameters, (dict, list)):
                raise _step_error(index, "db_execute `parameters:` must be a mapping or a list")
            payload["parameters"] = parameters
        restart = v.pop("restart", None)
        if restart is not None:
            if not isinstance(restart, bool):
                raise _step_error(index, "db_execute `restart:` must be true or false")
            payload["restart"] = restart
        kw["data"] = payload
        kw["arg"] = _string(v.pop("package", None), field="db_execute package", index=index)
    elif kind == "prefs-write":
        # `arg` is the prefs file, so the package rides on the generic `package:` extra below
        # and defaults to the flow's own app — the same shape `db_execute` would have if its
        # own argument were not already the package.
        raw_alias = v.pop("file", None)
        raw_arg = v.pop("arg", None)
        if raw_alias is not None and raw_arg is not None:
            raise _step_error(index, "prefs_write accepts `file:` or `arg:`, not both")
        name = _string(
            raw_alias if raw_alias is not None else raw_arg,
            field="prefs_write file",
            index=index,
            optional=False,
        )
        assert name is not None  # optional=False
        kw["arg"] = _prefs_file(name, index=index)
        raw_values = v.pop("values", None)
        if not isinstance(raw_values, dict) or not raw_values:
            raise _step_error(
                index,
                "prefs_write needs a non-empty `values:` mapping",
                hint="`values: {backend_env: staging, onboarding_seen: true}` — the YAML type "
                "picks the Android type (string / boolean / int / long / float).",
            )
        prefs_payload: dict[str, Any] = {"values": _prefs_values(raw_values, index=index)}
        if (relaunch := v.pop("relaunch", None)) is not None:
            prefs_payload["relaunch"] = _strict_bool(
                relaunch, field="prefs_write relaunch", index=index
            )
        kw["data"] = prefs_payload
    elif kind in ("launch-app", "stop-app", "clear-data"):
        # Optional arg: a bare `stop_app`/`launch_app`/`clear_data` targets the flow's own app.
        raw_alias = v.pop(_ARG_ALIAS[kind], None)
        raw_arg = v.pop("arg", None)
        if raw_alias is not None and raw_arg is not None:
            raise _step_error(index, f"{key} accepts `{_ARG_ALIAS[kind]}:` or `arg:`, not both")
        kw["arg"] = _string(
            raw_alias if raw_alias is not None else raw_arg,
            field=f"{key} {_ARG_ALIAS[kind]}",
            index=index,
        )
        # `launch_app: {activity: ...}` pins the entry Activity. Needed on builds that
        # declare more than one MAIN/LAUNCHER component (a dev flavour shipping a
        # developer-tools launcher alongside the product one), where letting the system
        # resolve the launcher is a coin toss and the following wait then times out on a
        # screen the flow never meant to be on.
        if kind == "launch-app":
            kw["activity"] = _string(
                v.pop("activity", None), field="launch_app activity", index=index
            )
    else:
        alias = _ARG_ALIAS[kind]
        raw_alias = v.pop(alias, None)
        raw_arg = v.pop("arg", None)
        if raw_alias is not None and raw_arg is not None:
            raise _step_error(index, f"{key} accepts `{alias}:` or `arg:`, not both")
        raw_value = raw_alias if raw_alias is not None else raw_arg
        if kind == "key" and isinstance(raw_value, int) and not isinstance(raw_value, bool):
            raw_value = str(raw_value)
        parsed_arg = _string(raw_value, field=f"{key} {alias}", index=index)
        kw["arg"] = (
            _normalize_arg(kind, parsed_arg, field=f"{key} {alias}", index=index)
            if parsed_arg is not None
            else None
        )
        # scroll_to/wait_for/assert_visible/assert_not_visible may target a resource-id:
        # `{id: containerX}`. assert_not_visible needs it as much as its positive twin —
        # "this id is gone" is how you check a selected tab (which drops its rid) or an
        # entry point that must not be offered on a given screen.
        if kw["arg"] is None and kind in (
            "scroll-to",
            "wait-for",
            "assert-visible",
            "assert-not-visible",
        ):
            rid = _resource_id(v.pop("id", None), field=f"{key} id", index=index)
            if rid is not None:
                kw["arg"] = rid
                kw["by"] = "id"
        if not kw["arg"]:
            raise _step_error(index, f"{key} needs `{alias}:` (or `id:` for a resource-id)")
        # `scroll_to` searches ONE way (default: swipe up, i.e. look further down the list), and
        # the step could not say which. A tool grid that opens already scrolled past its target
        # therefore had the search go away from it, and the flow failed live validation as though
        # the card were absent — a search that went the wrong way looks exactly like a missing
        # element, so it invites "the card is gone" instead of "I searched away from it". The
        # workaround was an explicit `swipe: down` first, which only works by luck of distance.
        if kind == "scroll-to" and (way := v.pop("direction", None)) is not None:
            if not isinstance(way, str) or (
                not _PARAM_RE.search(way) and way.lower() not in _SCROLL_DIRECTIONS
            ):
                raise _step_error(
                    index,
                    f"{key} `direction:` must be one of "
                    f"{', '.join(sorted(_SCROLL_DIRECTIONS))}, got {way!r}",
                    hint="`up` looks further down the list (the default); `down` looks back up.",
                )
            kw["direction"] = way if _PARAM_RE.search(way) else way.lower()
    kw["package"] = _string(v.pop("package", None), field=f"{key} package", index=index)
    timeout = v.pop("timeout_ms", None)
    if timeout is not None:
        kw["timeout_ms"] = _strict_int(timeout, field=f"{key} timeout_ms", index=index, minimum=0)
    if v:
        raise _step_error(index, f"unknown keys for {key}: {', '.join(sorted(map(str, v)))}")
    try:
        return RouteStep(**kw)
    except ValidationError as exc:
        raise _step_error(index, f"invalid {key}: {exc.errors()[0]['msg']}") from exc


def parse_flow_yaml(text: str, *, name: str | None = None) -> Flow:
    """Parse the agent-facing YAML into a :class:`Flow` (UsageError on any bad step)."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise UsageError(f"flow YAML does not parse: {exc}") from exc
    if not isinstance(data, dict):
        raise UsageError("flow YAML must be a mapping with a `steps:` list")
    if any(not isinstance(key, str) for key in data):
        raise UsageError("every top-level flow key must be a string")
    known_top = {
        "schema_version",
        "name",
        "app",
        "context_id",
        "description",
        "aliases",
        "arrival",
        "arrival_screen",
        "arrival_status",
        "params",
        "steps",
    }
    if unknown := sorted(key for key in data if key not in known_top):
        raise UsageError("unknown top-level flow keys: " + ", ".join(map(str, unknown)))
    schema_version = data.get("schema_version", FLOW_SCHEMA_VERSION)
    if isinstance(schema_version, bool) or not isinstance(schema_version, int):
        raise UsageError("flow `schema_version:` must be an integer")
    if schema_version != FLOW_SCHEMA_VERSION:
        raise UsageError(
            f"unsupported flow schema_version {schema_version}; expected {FLOW_SCHEMA_VERSION}"
        )
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise UsageError("flow needs a non-empty `steps:` list")
    steps = [_parse_step(item, i) for i, item in enumerate(raw_steps)]
    params = data.get("params", {})
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise UsageError("`params:` must be a mapping of NAME: default (empty = required)")
    normalized_params: dict[str, str] = {}
    for param_name, default in params.items():
        if not isinstance(param_name, str) or not param_name.strip():
            raise UsageError("every `params:` name must be a non-empty string")
        if default is not None and not isinstance(default, str):
            raise UsageError(f"flow param `{param_name}` default must be a string or null")
        normalized_params[param_name] = "" if default is None else default
    aliases = data.get("aliases", [])
    if aliases is None:
        aliases = []
    if not isinstance(aliases, list):
        raise UsageError("`aliases:` must be a list of goal phrases")
    if any(not isinstance(value, str) or not value.strip() for value in aliases):
        raise UsageError("every `aliases:` value must be a non-empty string")
    declared_name = _top_string(data, "name")
    if declared_name is None:
        if name is not None and (not isinstance(name, str) or not name.strip()):
            raise UsageError("flow name must be a non-empty string")
        declared_name = name or "flow"
    try:
        return Flow(
            schema_version=schema_version,
            name=declared_name,
            app=_top_string(data, "app"),
            context_id=_top_string(data, "context_id"),
            description=_top_string(data, "description"),
            aliases=aliases,
            arrival=_top_string(data, "arrival"),
            arrival_screen=_top_string(data, "arrival_screen"),
            arrival_status=_arrival_status(data),
            params=normalized_params,
            steps=steps,
        )
    except ValidationError as exc:
        detail = "; ".join(error["msg"] for error in exc.errors())
        raise UsageError(f"invalid flow: {detail}") from exc


# --------------------------------------------------------------------------- rendering


def _render_step(s: RouteStep) -> dict[str, Any] | str:
    if s.kind == "repeat":
        if not s.substeps or not s.repeat or s.repeat < 1:
            raise UsageError("repeat step needs a positive count and non-empty substeps")
        return {
            "repeat": {
                "times": s.repeat,
                "steps": [_render_step(substep) for substep in s.substeps],
            }
        }
    if s.kind == "retry":
        if not s.substeps or not s.max_retries or s.max_retries < 1:
            raise UsageError("retry step needs positive max_retries and non-empty substeps")
        return {
            "retry": {
                "max_retries": s.max_retries,
                "steps": [_render_step(substep) for substep in s.substeps],
            }
        }
    if s.kind == "db-execute":
        # Round-trips through `data`, so `flow show` prints something the parser accepts back.
        db_body: dict[str, Any] = {
            "database": s.data.get("database"),
            "sql": s.data.get("sql"),
        }
        if s.arg:
            db_body["package"] = s.arg
        for optional in ("parameters", "restart"):
            if optional in s.data:
                db_body[optional] = s.data[optional]
        return {"db_execute": db_body}
    if s.kind == "wait-ms":
        if s.timeout_ms is None:
            raise UsageError("wait_ms step needs a timeout_ms")
        if s.package:
            return {"wait_ms": {"timeout_ms": s.timeout_ms, "package": s.package}}
        return {"wait_ms": s.timeout_ms}
    if s.kind == "assert":
        assert_body: dict[str, Any] = {}
        if s.resource_id:
            assert_body["id"] = s.resource_id
        elif s.content_desc:
            assert_body["desc"] = s.content_desc
        elif s.label:
            assert_body["text"] = s.label
        if s.by:
            assert_body["by"] = s.by
        if s.index is not None:
            assert_body["index"] = s.index
        assert_body.update(s.assertion)
        if s.timeout_ms is not None:
            assert_body["timeout_ms"] = s.timeout_ms
        return {"assert": assert_body}
    if s.kind == "assert-order":
        return {"assert_order": dict(s.assertion)}
    try:
        key = _KEYS[s.kind]
    except KeyError as exc:
        raise UsageError(f"flow step kind {s.kind!r} cannot be rendered or replayed") from exc
    extras: dict[str, Any] = {}
    if s.package:
        extras["package"] = s.package
    if s.timeout_ms is not None:
        extras["timeout_ms"] = s.timeout_ms
    if s.kind == "launch-app" and s.activity:
        extras["activity"] = s.activity
    if s.kind == "scroll-to" and s.direction:
        # Must round-trip: `check_saveable` re-parses its own rendering, so a direction that
        # rendered away would be silently dropped by the very check that proves a flow loads.
        extras["direction"] = s.direction
    if s.kind == "prefs-write":
        prefs_body: dict[str, Any] = {"file": s.arg, "values": dict(s.data.get("values") or {})}
        # Only when the author stated it: an omitted `relaunch:` and an explicit `relaunch: true`
        # behave alike, but rendering one as the other stops the step round-tripping.
        if "relaunch" in s.data:
            prefs_body["relaunch"] = bool(s.data["relaunch"])
        prefs_body.update(extras)
        return {key: prefs_body}
    if s.kind in _ELEMENT_KINDS:
        body: dict[str, Any] = {}
        if s.resource_id:
            body["id"] = s.resource_id
        if s.content_desc:
            body["desc"] = s.content_desc
        if s.label:
            body["text"] = s.label
        if s.by:
            body["by"] = s.by
        if s.index is not None:
            body["index"] = s.index
        body.update(extras)
        if list(body) == ["text"] and s.by is None:
            return {key: s.label}
        return {key: body}
    if s.kind == "input":
        body = {}
        if s.resource_id:
            body["id"] = s.resource_id
        if s.content_desc:
            body["desc"] = s.content_desc
        if s.label:
            body["label"] = s.label
        if s.by:
            body["by"] = s.by
        body["text"] = s.text or ""
        if s.submit:
            body["submit"] = True
        body.update(extras)
        return {key: body}
    if s.kind == "a11y-scroll":
        body = {"direction": s.arg or "forward"}
        if s.resource_id:
            body["rid"] = s.resource_id
        if s.content_desc:
            body["desc"] = s.content_desc
        if s.label:
            body["text"] = s.label
        if s.by:
            body["by"] = s.by
        body.update(extras)
        return {key: body}
    if s.kind in (
        "wait-stable",
        "proxy-start",
        "proxy-stop",
        "network-offline",
        "network-restore",
        "network-profile-restore",
        "hide-keyboard",
        "paste",
    ):
        return {key: extras} if extras else key
    if extras:
        return {key: {_ARG_ALIAS[s.kind]: s.arg, **extras}}
    return {key: s.arg}


def render_flow_yaml(flow: Flow) -> str:
    doc: dict[str, Any] = {"schema_version": flow.schema_version, "name": flow.name}
    if flow.app:
        doc["app"] = flow.app
    if flow.context_id:
        doc["context_id"] = flow.context_id
    if flow.description:
        doc["description"] = flow.description
    if flow.aliases:
        doc["aliases"] = flow.aliases
    if flow.arrival:
        doc["arrival"] = flow.arrival
    if flow.arrival_screen:
        doc["arrival_screen"] = flow.arrival_screen
    if flow.arrival_status:
        doc["arrival_status"] = flow.arrival_status
    if flow.params:
        doc["params"] = dict(flow.params)
    doc["steps"] = [_render_step(s) for s in flow.steps]
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=100)


# Steps whose whole effect belongs to ANOTHER process and that report done the instant the
# request is accepted. ``open_link`` is a VIEW intent: ``am start`` returns when Android has
# *delivered* it, and there is no general signal for "the receiving app finished its side
# effects" — so the step can never be made to wait for its own outcome.
_HANDOFF_KINDS = frozenset({"open-link"})
# Steps that cannot run until the device answered: they match an element in a fresh hierarchy,
# wait for one, verify one, or (goto/flow/repeat/retry) run arbitrary steps that do. Composite
# and nested kinds count deliberately — treating them as opaque barriers keeps this check from
# refusing a flow whose observation lives one level down.
_OBSERVING_KINDS = frozenset(
    {
        "menu",
        "app-window",
        "tap",
        "long-press",
        "clear",
        "input",
        "a11y-scroll",
        "scroll-to",
        "wait-for",
        "wait-stable",
        "assert-visible",
        "assert-not-visible",
        "assert",
        "assert-order",
        "goto",
        "flow",
        "repeat",
        "retry",
    }
)


def _check_handoff_order(steps: list[RouteStep], *, base: int = 0) -> None:
    """Refuse a step order in which a hand-off's effect must be thrown away.

    Reproduced 2026-08-19: a reset flow ran ``open_link "<scheme>://set-flags?a=1&b=2"`` and
    then relaunched and force-stopped the app that received it. ``flow run`` answered
    ``ok=True`` — the open-link step "passed" in 1887ms — yet the shared-prefs file the handler
    writes was absent afterwards, twice, on clean runs; the same URI opened standalone wrote
    both values. The handler commits through ``SharedPreferences.edit {}``, i.e. ``apply()``,
    which flushes asynchronously, and a force-stop is a SIGKILL. Every step reported success,
    so nothing in the run pointed at the deeplink.

    aua cannot fix that by making ``open_link`` wait: it does not know which process claimed
    the URI, what that process decided to do, or when it finished — no such signal exists.
    What it *can* see, before the first device mutation, is the shape: a hand-off with nothing
    between it and the restart of the process it was given to. That flow cannot work, so it is
    refused here rather than discovered as a missing side effect three steps later.

    An intervening :data:`_OBSERVING_KINDS` step is accepted as sufficient. It is a settle, not
    a durability proof — the flow saw the receiver respond and Android ran the lifecycle
    transitions that flush pending ``apply()`` work, but arbitrary background work still cannot
    be proven done. ``flags_apply`` is the one path that does prove it: it reads the written
    values back off the device before restarting the app (see ``Engine.flags_set``).
    """
    for index, step in enumerate(steps):
        if step.kind not in _HANDOFF_KINDS:
            continue
        for offset, follower in enumerate(steps[index + 1 :], start=index + 1):
            if follower.kind in _OBSERVING_KINDS:
                break
            if follower.kind in _LIFECYCLE_STEP_KINDS:
                raise _step_error(
                    base + index,
                    f"`{_KEYS[step.kind]}` returns as soon as the intent is delivered, but step "
                    f"{base + offset + 1} (`{_KEYS[follower.kind]}`) restarts that process "
                    "before any step observed what the link did — whatever the receiver had not "
                    "finished is discarded, and both steps still report success",
                    hint=(
                        "Put a step that waits on the result between them (`wait_for`, "
                        "`assert_visible`, `assert`, or a bare `wait_stable`). For a set-flags "
                        "deeplink use `flags_apply`, which reads the written values back off "
                        "the device before it restarts the app."
                    ),
                )


# --------------------------------------------------------------------------- params


def validate_resolved_steps(
    steps: list[RouteStep], *, allow_unresolved_params: bool = False
) -> list[RouteStep]:
    """Validate and canonicalize a fully materialized step graph without side effects.

    Parse-time validation covers literal YAML. Parameterized finite-vocabulary arguments cannot
    be judged until substitution, so every caller that resolves a flow receives this recursive
    gate before execution. The public helper also gives nested-flow loaders the same pure boundary
    when they already hold materialized :class:`RouteStep` objects. Save validation alone may set
    ``allow_unresolved_params`` after proving every remaining placeholder is a declared required
    parameter with an intentionally empty default. Step *order* is judged here too, by
    :func:`_check_handoff_order` — a defect can belong to the sequence rather than to any one
    step, and the sequence is only fully known once params are materialized.
    """

    def validate(step: RouteStep, index: int) -> RouteStep:
        update: dict[str, Any] = {}
        if step.kind in {
            "key",
            "tap-point",
            "swipe",
            "scroll",
            "dev-profile",
            "network-profile",
        }:
            if not step.arg:
                raise _step_error(index, f"{step.kind} needs a non-empty argument")
            if _PARAM_RE.search(step.arg):
                if not allow_unresolved_params:
                    raise _step_error(
                        index, f"{step.kind} argument contains an unresolved parameter"
                    )
            else:
                update["arg"] = _normalize_arg(
                    step.kind,
                    step.arg,
                    field=f"{_KEYS[step.kind]} {_ARG_ALIAS[step.kind]}",
                    index=index,
                )
        elif step.kind == "a11y-scroll":
            direction = step.arg or "forward"
            if _PARAM_RE.search(direction):
                if not allow_unresolved_params:
                    raise _step_error(
                        index, "a11y_scroll direction contains an unresolved parameter"
                    )
            else:
                update["arg"] = _normalize_arg(
                    step.kind,
                    direction,
                    field="a11y_scroll direction",
                    index=index,
                )

        if step.kind == "scroll-to" and step.direction is not None:
            direction = step.direction
            if _PARAM_RE.search(direction):
                if not allow_unresolved_params:
                    raise _step_error(index, "scroll_to direction contains an unresolved parameter")
            else:
                normalized = direction.strip().lower()
                if normalized not in _SCROLL_DIRECTIONS:
                    raise _step_error(
                        index,
                        "scroll_to direction must be one of "
                        f"{', '.join(sorted(_SCROLL_DIRECTIONS))}, got {direction!r}",
                    )
                update["direction"] = normalized

        if step.substeps:
            _check_handoff_order(step.substeps, base=index * 100)
            update["substeps"] = [
                validate(substep, index * 100 + child_index)
                for child_index, substep in enumerate(step.substeps)
            ]
        return step.model_copy(update=update) if update else step

    _check_handoff_order(steps)
    return [validate(step, index) for index, step in enumerate(steps)]


def _substitute_step_params(
    steps: list[RouteStep], values: dict[str, str]
) -> tuple[list[RouteStep], set[str]]:
    """Materialize known values recursively, retaining and reporting unknown placeholders."""
    unresolved: set[str] = set()

    def sub(text: str | None) -> str | None:
        if not text:
            return text

        def repl(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in values or values[name] == "":
                unresolved.add(name)
                return match.group(0)
            return values[name]

        return _PARAM_RE.sub(repl, text)

    def fix(step: RouteStep) -> RouteStep:
        def sub_value(value: Any) -> Any:
            if isinstance(value, str):
                return sub(value)
            if isinstance(value, list):
                return [sub_value(item) for item in value]
            if isinstance(value, dict):
                return {key: sub_value(item) for key, item in value.items()}
            return value

        return step.model_copy(
            update={
                "label": sub(step.label),
                "content_desc": sub(step.content_desc),
                "resource_id": sub(step.resource_id),
                "text": sub(step.text),
                "arg": sub(step.arg),
                "package": sub(step.package),
                "activity": sub(step.activity),
                "direction": sub(step.direction),
                "assertion": sub_value(step.assertion),
                # `data` carries authored payloads (a prefs value, a SQL statement), so it takes
                # parameters like every other authored field; without this a `${ENV}` in one
                # reached the device verbatim.
                "data": sub_value(step.data),
                "substeps": [fix(substep) for substep in step.substeps],
            }
        )

    return [fix(step) for step in steps], unresolved


def resolve_params(flow: Flow, given: dict[str, str]) -> list[RouteStep]:
    """Substitute ``${NAME}`` in label/text/arg; UsageError names anything unresolved."""
    values = {k: given.get(k, v) for k, v in flow.params.items()}
    values.update(given)
    missing = sorted(k for k, v in values.items() if v == "" and k in flow.params)
    steps, unresolved = _substitute_step_params(flow.steps, values)
    problems = sorted(set(missing) | unresolved)
    if problems:
        raise UsageError(
            "missing flow param(s): " + ", ".join(problems),
            hint="pass --param NAME=value (declare defaults under `params:`)",
        )
    return validate_resolved_steps(steps)


# Step kinds whose `arg` is a host filesystem path rather than a name or a label.
# `mock-replay` and `dev-profile` take *names*, so they must not be touched. A nested `flow:`
# takes either — see :func:`looks_like_path` — and is resolved at execution time rather than
# here, because the candidate list includes directories `anchor_paths` cannot know about.
_PATH_KINDS = frozenset({"flags-apply"})


def looks_like_path(ref: str) -> bool:
    """Is this nested-``flow:`` reference a path rather than a name?

    Nested flows resolved by name from AUA's own memory directory only, so promoting shared
    preconditions into `flows/common/` and referencing them from `flows/derived/*` was
    impossible: a promoted flow that referenced a sibling broke for anyone whose memory
    directory did not happen to contain a flow of that name. Nine shared routes therefore had
    to be *inlined* into ~35 derived flows, so the same steps exist in many copies and a fix to
    one does not propagate. `grep` keeps them in step, which is a convention, not a guarantee.

    The test has to be conservative in one specific direction: a name that is mistaken for a
    path merely fails to resolve and says so, while a *path* mistaken for a name is looked up
    in the memory directory under a sanitised spelling — where it could match some unrelated
    flow and silently run the wrong journey. So this asks for positive evidence of a path
    (a separator, a YAML suffix, a `~`, or an explicit `./`), and a bare word stays a name.
    """
    text = str(ref or "").strip()
    if not text:
        return False
    if text.startswith("~") or Path(text).is_absolute():
        return True
    if "/" in text or "\\" in text:
        return True
    return text.lower().endswith((".yaml", ".yml"))


def nested_flow_candidates(
    ref: str, referring_dir: Path | None, memory_flows_dir: Path | None
) -> list[Path]:
    """Where a path-looking nested ``flow:`` reference may live, in precedence order.

    ``flows/derived/x.yaml`` saying ``flow: common/auth.yaml`` means "next to me" first — that
    is the reading that makes a flow directory portable, which is the whole point of keeping
    flows in a repository. A reference relative to the *collection* root is the second reading,
    so the nearest enclosing directory named ``flows`` is tried next (that is how
    ``derived/a.yaml`` reaches ``common/auth.yaml`` without spelling `../`). The memory
    directory comes last, so nothing that resolves inside the repository can be shadowed by
    whatever happens to be installed on one machine.
    """
    text = str(ref).strip()
    path = Path(text).expanduser()
    if path.is_absolute():
        return [path]
    out: list[Path] = []
    if referring_dir is not None:
        base = Path(referring_dir).expanduser().resolve()
        out.append(base / path)
        # Walk up to the nearest `flows` collection root, including `base` itself.
        for parent in [base, *base.parents]:
            if parent.name == "flows":
                out.append(parent / path)
                break
    if memory_flows_dir is not None:
        out.append(Path(memory_flows_dir).expanduser() / path)
    # Preserve order, drop repeats (a flow directly inside `flows/` yields the same candidate).
    seen: set[Path] = set()
    unique: list[Path] = []
    for cand in out:
        if cand not in seen:
            seen.add(cand)
            unique.append(cand)
    return unique


def anchor_paths(steps: list[RouteStep], base_dir: Path) -> list[RouteStep]:
    """Resolve a step's relative host path against *base_dir* — the flow file's directory.

    A flow that says ``flags_apply: flags/guest.yaml`` means "next to me". It cannot mean
    "relative to whatever directory the caller happened to be in", and it certainly cannot
    mean "relative to the daemon's cwd", which is what it got: the reporting lane had to
    rewrite the reference to an absolute path to make the flow run at all.

    Anchoring here also makes a flow directory portable — it can be checked in, moved, and
    run from anywhere, which is the whole point of keeping flows in a repository.

    Call this *after* param substitution, so `${DIR}/flags.yaml` anchors the value the
    caller supplied rather than the placeholder.
    """

    def fix(step: RouteStep) -> RouteStep:
        update: dict[str, Any] = {}
        if step.kind in _PATH_KINDS and step.arg:
            path = Path(step.arg).expanduser()
            if not path.is_absolute():
                update["arg"] = str((base_dir / path).resolve())
        if step.substeps:
            update["substeps"] = [fix(sub) for sub in step.substeps]
        return step.model_copy(update=update) if update else step

    return [fix(s) for s in steps]


def steps_from_recent(recent: list[RouteStep]) -> tuple[list[RouteStep], dict[str, str]]:
    """Materialize recorded steps for ``flow save``: redacted values → ``${PARAM_n}``.

    Typed values were never recorded, so every input becomes a required parameter; a
    redacted tap label (PII) becomes one too — the agent fills them in the saved file.
    """
    params: dict[str, str] = {}
    n = 0

    def fix(s: RouteStep) -> RouteStep:
        nonlocal n
        update: dict[str, Any] = {}
        if s.kind == "input":
            n += 1
            params[f"PARAM_{n}"] = ""
            update["text"] = f"${{PARAM_{n}}}"
        elif s.label in REDACT_TOKENS or s.content_desc in REDACT_TOKENS:
            n += 1
            params[f"PARAM_{n}"] = ""
            if s.content_desc in REDACT_TOKENS:
                update["content_desc"] = f"${{PARAM_{n}}}"
            else:
                update["label"] = f"${{PARAM_{n}}}"
        if s.substeps:
            update["substeps"] = [fix(substep) for substep in s.substeps]
        return s.model_copy(update=update) if update else s

    return [fix(step) for step in recent], params


def recorded_step_blockers(steps: list[RouteStep], where: str = "") -> list[str]:
    """Explain why recorded actions cannot be replayed losslessly.

    This validator is intentionally capture-specific. Agent-authored YAML may use the
    corresponding flow steps because it supplies their complete arguments. The action
    journal currently records only the reduced :class:`RouteStep` shape, so gestures whose
    container, percentage, repetition, coordinates, matching mode, or action name was lost
    must never be advertised as an exact reusable capture.
    """
    out: list[str] = []
    # Each message says what was lost AND what to write instead, because the docstring above is the
    # only place the way forward was ever stated and no caller reads it. Almost every real journey
    # scrolls, so "scroll capture omits container/pages/end-condition/percentage" was the first wall
    # anyone met when saving a recording — accurate, and it read like a dead end.
    lossy = {
        "long-press": (
            "long-press capture omits the requested hold duration; author "
            "`long_press: {id: <resourceId>, ms: <hold>}` by hand"
        ),
        "double-tap": (
            "double-tap has no flow replay step; author the two taps by hand, or use a "
            "`long_press` if that is what the control actually needs"
        ),
        "a11y-action": (
            "accessibility action name cannot be replayed by a flow; author the equivalent "
            "`tap`/`scroll`/`input` step by hand"
        ),
        "swipe": (
            "swipe capture omits coordinates/container/percentage; author `scroll: up` by hand "
            "instead — a scroll names its container and replays, where a raw swipe is positional"
        ),
        "scroll": (
            "scroll capture omits container/pages/end-condition/percentage; author "
            "`scroll: up` (or `scroll: {dir: up, pages: N}`) by hand"
        ),
        "scroll-to": (
            "scroll-to capture omits match/case/direction/limit/percentage; author "
            "`scroll_to: <text>` by hand"
        ),
        "paste": (
            "paste capture omits the clipboard value it depends on; author the value into an "
            "`input` step by hand so the flow carries it"
        ),
        "open-link": (
            "open-link capture omits package-pinning and chooser policy; author "
            "`open_link: {uri: <deeplink>, package: <pkg>}` by hand"
        ),
    }
    replayable = {
        "tap",
        "tap-point",
        "input",
        "clear",
        "key",
        "hide-keyboard",
        "a11y-scroll",
        "dev-profile",
        "flags-apply",
        "mock-replay",
        "network-offline",
        "network-restore",
        "network-profile",
        "network-profile-restore",
    }
    selector_kinds = {"tap", "long-press", "input", "clear", "a11y-scroll"}
    for index, step in enumerate(steps, start=1):
        at = f"{where}step {index}" if where else f"step {index}"
        if reason := lossy.get(step.kind):
            out.append(f"{at} ({step.kind}): {reason}")
        elif step.kind not in replayable and step.kind not in {"repeat", "retry"}:
            out.append(f"{at} ({step.kind}): recorded action kind is not exactly replayable")
        elif step.kind in selector_kinds and not (
            step.resource_id or step.content_desc or step.label
        ):
            out.append(
                f"{at} ({step.kind}) has no unique stable id, safe description, "
                "or safe visible text selector"
            )
        elif step.kind == "tap-point" and not re.fullmatch(r"\d+,\d+", step.arg or ""):
            out.append(f"{at} (tap-point): exact coordinates were not captured")
        elif step.kind == "key" and not step.arg:
            out.append(f"{at} (key): key name was not captured")
        elif step.kind == "a11y-scroll" and (step.arg or "").lower() not in {
            "forward",
            "fwd",
            "down",
            "backward",
            "back",
            "up",
        }:
            out.append(f"{at} (a11y-scroll): direction was not captured exactly")
        if step.kind in {"repeat", "retry"}:
            if not step.substeps:
                out.append(f"{at} ({step.kind}): composite capture has no substeps")
            else:
                out.extend(recorded_step_blockers(step.substeps, f"{at} > "))
    return out


# ------------------------------------------------------------------- save validation

# A selector built from any of these will match on the visit that recorded it and never
# again: a clock reading, a rendered file size, or a backend-generated identifier. They
# come from list rows that put volatile detail in the content-desc — a document picker
# publishing "report.pdf, 1.4 MB, 09:42" is one selector that is really three facts, two
# of which change.
_VOLATILE_SELECTOR = (
    (re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b"), "a wall-clock time"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}\b"), "a date"),
    (re.compile(r"\b\d+(?:[.,]\d+)?\s?[KMGT]?B\b"), "a file size"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), "a uuid"),
    (re.compile(r"\b(?=[0-9a-z]*\d)[0-9a-f]{16,}\b"), "a backend-looking id"),
)


def _selector_warnings(steps: list[RouteStep], where: str = "") -> list[str]:
    out: list[str] = []
    for i, s in enumerate(steps, start=1):
        at = f"{where}step {i}" if where else f"step {i}"
        for value in (s.label, s.content_desc, s.resource_id):
            if not value:
                continue
            for pattern, what in _VOLATILE_SELECTOR:
                if pattern.search(value):
                    out.append(f"{at}: selector contains {what} and will not match on a later run")
                    break
        if s.substeps:
            out.extend(_selector_warnings(s.substeps, f"{at} > "))
    return out


def check_saveable(flow: Flow) -> list[str]:
    """Reject a flow that cannot execute; return warnings for one that merely might not.

    ``flow save`` used to write whatever it had recorded, so a capture could produce a file
    that read plausibly and died on first use — which is worse than no file, because the
    capture step reports success either way.
    """
    try:
        reparsed = parse_flow_yaml(render_flow_yaml(flow), name=flow.name)
    except UsageError as exc:
        raise UsageError(
            f"refusing to save a flow that cannot be loaded back: {exc}",
            hint="the recorded step is missing a selector `flow run` needs — drive it again",
        ) from exc

    declared = set(reparsed.params)

    def referenced_params(steps: list[RouteStep]) -> set[str]:
        found: set[str] = set()
        for s in steps:
            for value in (
                s.label,
                s.content_desc,
                s.resource_id,
                s.text,
                s.arg,
                s.package,
                s.activity,
                s.direction,
            ):
                if value:
                    found.update(_PARAM_RE.findall(value))
            if s.substeps:
                found.update(referenced_params(s.substeps))
        return found

    referenced = referenced_params(reparsed.steps)
    if undeclared := sorted(referenced - declared):
        raise UsageError(
            "refusing to save a flow with unbound parameter(s): " + ", ".join(undeclared),
            hint="nothing can supply them, so `flow run` would fail before touching the device",
        )

    if reparsed.arrival:
        validate_arrival_predicate(reparsed.arrival)

    default_values = {name: value for name, value in reparsed.params.items() if value != ""}
    default_steps = reparsed.steps
    # Defaults may themselves refer to another declared default. Materialize to a fixed point;
    # one pass per declared value is sufficient for an acyclic chain. A cycle remains visible as
    # a non-required placeholder and is refused below rather than being saved for a late failure.
    for _ in range(len(default_values) + 1):
        materialized, _unresolved = _substitute_step_params(default_steps, default_values)
        if materialized == default_steps:
            break
        default_steps = materialized
    required = {name for name, value in reparsed.params.items() if value == ""}
    if unresolved_defaults := sorted(referenced_params(default_steps) - required):
        raise UsageError(
            "refusing to save a flow with unresolved default parameter(s): "
            + ", ".join(unresolved_defaults),
            hint="use literal defaults, or leave a directly referenced parameter empty and required",
        )
    validate_resolved_steps(
        default_steps,
        allow_unresolved_params=bool(referenced_params(default_steps)),
    )

    warnings = _selector_warnings(default_steps)
    if empty := sorted(k for k in declared if reparsed.params[k] == ""):
        warnings.append(
            "declared with no value, so `flow run` fails until each is filled in or passed "
            "with --param: " + ", ".join(empty)
        )
    return warnings


# --------------------------------------------------------------------------- store


FLOW_SCOPE_SEP = ":"


def split_flow_ref(ref: str) -> tuple[str | None, str]:
    """Split an app-qualified flow reference — ``com.example.app:cold_start`` — into its parts.

    Two apps may each own a ``cold_start``, so a bare name is no longer a unique address and
    something has to be able to spell out which one is meant. The separator is a colon rather
    than the directory's own ``/`` because a nested ``flow:`` reference containing a slash is
    *by contract* a filesystem path (see :func:`looks_like_path`), and a package name can never
    contain a colon — so ``<package>:<name>`` stays unambiguous in every place a name is
    accepted: ``flow run``, ``flow show``, ``flow delete``, and a nested ``flow:`` step.
    """
    text = str(ref or "").strip()
    scope, sep, name = text.partition(FLOW_SCOPE_SEP)
    if not sep or not scope.strip() or not name.strip():
        return None, text
    return scope.strip(), name.strip()


class FlowStore:
    """Read/write named flows under a platform-scoped library, one directory per app.

    Android retains ``flows/<package>/<name>.yaml`` exactly. Other adapters use
    ``flows/platforms/<platform>/<app>/<name>.yaml`` so identical app ids cannot make one
    platform replay another's learned journey. A caller-authored file passed by explicit path
    remains portable by that deliberate reference; the indexed library never guesses portability.

    The app is taken from the flow's own ``app:`` field; a flow that declares no app runs against
    anything, so it stays at its platform library root — which is also where every Android flow
    written before this layout existed still lives.
    Both layers are read and only the new one is written: a flow directory may be a checked-in
    repository, and relocating a user's files behind their back would break their references
    and their history for no gain the reader asked for.

    Only one level of subdirectory is indexed. Deeper collections (``flows/team/common/…``)
    stay reachable exactly as they already were — by path reference from a nested ``flow:``
    step, which :func:`nested_flow_candidates` resolves.
    """

    def __init__(self, cfg: MemoryCfg, *, platform: str = "android") -> None:
        self.cfg = cfg
        from .platforms.identity import TargetRef

        self.platform = TargetRef(platform, "validation-only").platform

    def flows_dir(self) -> Path:
        root = Path(self.cfg.dir).expanduser() / "flows"
        if self.platform == "android":
            return root
        from .platforms.identity import safe_component

        return root / "platforms" / safe_component(self.platform)

    def app_dir(self, app: str | None) -> Path:
        """The directory owning *app*'s flows — the library root for an app-agnostic one."""
        root = self.flows_dir()
        return root / _safe(app) if app else root

    def files(self) -> list[Path]:
        """Every indexed flow file: the legacy flat layer first, then the per-app directories."""
        root = self.flows_dir()
        if not root.is_dir():
            return []
        return sorted(root.glob("*.yaml")) + sorted(root.glob("*/*.yaml"))

    def path(self, name: str, *, app: str | None = None) -> Path:
        """The one file that holds *(app, name)* — where :meth:`save` writes it.

        A flat ``flows/<name>.yaml`` that already declares this same app keeps its place:
        re-saving must update the file the user has rather than write a second copy under the
        package and leave the first one answering to the same name.
        """
        leaf = f"{_safe(name)}.yaml"
        if app:
            flat = self.flows_dir() / leaf
            if self._declared_app(flat) == app:
                return flat
        return self.app_dir(app) / leaf

    def find(self, ref: str) -> list[Path]:
        """Every stored file *ref* could mean. Empty means no such flow — never an error."""
        app, name = split_flow_ref(ref)
        leaf = f"{_safe(name)}.yaml"
        if app:
            namespaced = self.app_dir(app) / leaf
            flat = self.flows_dir() / leaf
            out = [namespaced]
            # A qualified reference has to keep working for a flow still in the flat layer.
            if flat != namespaced and self._declared_app(flat) == app:
                out.append(flat)
            return [path for path in out if path.is_file()]
        return [path for path in self.files() if path.name == leaf]

    def resolve(self, ref: str, *, referring_dir: Path | None = None) -> Path:
        """Turn a reference into exactly one file, or refuse and say which files it could mean.

        Names stopped being unique the moment flows were filed per app — two apps each owning a
        ``cold_start`` is the point of the layout — so resolution is a search with a deliberate
        order, and it never guesses:

        1. ``<package>:<name>`` addresses one app's flow. Nothing else is considered.
        2. A bare name inside a *composed* flow means the sibling filed next to the referring
           flow: a flow in ``flows/com.example.app/`` saying ``flow: sign_in`` means that app's
           ``sign_in``, not some other app's — and a flat flow composing another flat flow reads
           the same way, which is what keeps an existing pair working after some app introduces
           that name. Only flows filed together can be read as one another's siblings, so this
           step applies solely to a referring directory inside the library.
        3. Otherwise the whole library is searched, and a name held by more than one file is
           **refused** with every candidate named. Picking one — alphabetically first, or the
           foreground app's, or the newest — would replay a different journey than the caller
           asked for against a device it is mutating, and unlike a missing flow that is not
           something the caller can tell from the result.
        """
        app, name = split_flow_ref(ref)
        if app is None and referring_dir is not None:
            sibling = (Path(referring_dir).expanduser() / f"{_safe(name)}.yaml").resolve()
            root = self.flows_dir().resolve()
            if sibling.is_file() and root in (sibling.parent, sibling.parent.parent):
                return sibling
        matches = self.find(ref)
        if not matches:
            raise UsageError(f"no flow named '{ref}'", hint=f"known flows: {self._known()}")
        if len(matches) > 1:
            raise self._ambiguous(ref, matches)
        return matches[0]

    def reference(self, path: Path, counts: dict[str, int] | None = None) -> str | None:
        """The shortest reference that loads *path*, or None when none addresses it.

        A name only one file uses is its own reference; a name two apps share needs the
        ``<package>:<name>`` form. Two flat files cannot collide (one directory, one name), so
        the single unaddressable case is a flat legacy flow whose name a package directory also
        uses — surfaced as ``ref: null`` by ``flow list`` so it can be renamed or filed under
        its app, rather than quietly shadowed by whichever the search happened to see first.
        """
        counts = self._name_counts() if counts is None else counts
        if counts.get(path.stem, 0) <= 1:
            return path.stem
        if path.parent.resolve() != self.flows_dir().resolve():
            qualified = f"{path.parent.name}{FLOW_SCOPE_SEP}{path.stem}"
            if len(self.find(qualified)) == 1:
                return qualified
        return None

    def list(
        self,
        *,
        app: str | None = None,
        active_package: str | None = None,
        active_context_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Describe stored flows, optionally narrowed to the ones *app* can run.

        The *app* filter reads each flow's declared ``app:`` rather than the directory it sits
        in, so one query finds a namespaced flow and a legacy flat one alike. A flow declaring
        no app is listed for every *app* because it runs against every app; the entry's own
        ``app`` field is what tells the two apart.
        """
        counts = self._name_counts()
        out: list[dict[str, Any]] = []
        for p in self.files():
            try:
                flow = self.load_file(p)
            except Exception as exc:
                # An unreadable file declares nothing, so an app query cannot honestly exclude
                # it unless a different app's directory owns it.
                if app is None or p.parent in (self.flows_dir(), self.app_dir(app)):
                    out.append(
                        {
                            "name": p.stem,
                            "storage_name": p.stem,
                            "ref": self.reference(p, counts),
                            "error": str(exc),
                            "path": str(p),
                        }
                    )
                continue
            if app is not None and flow.app not in (None, app):
                continue
            compatible: bool | None = None
            if active_package is not None and active_context_id is not None:
                compatible = flow.app in (None, active_package) and flow.context_id in (
                    None,
                    active_context_id,
                )
            out.append(
                {
                    "name": flow.name,
                    # The declared display name may intentionally differ from the file
                    # name. Execution is keyed by the storage name, so discovery must
                    # expose both instead of recommending a command that cannot load.
                    "storage_name": p.stem,
                    # …and once names repeat across apps, the storage name alone may not
                    # load either: `ref` is the spelling that does.
                    "ref": self.reference(p, counts),
                    "app": flow.app,
                    "context_id": flow.context_id,
                    "steps": len(flow.steps),
                    "params": sorted(flow.params),
                    "description": flow.description,
                    "aliases": flow.aliases,
                    "arrival": flow.arrival,
                    "arrival_screen": flow.arrival_screen,
                    "arrival_status": flow.arrival_status or "unverified",
                    "context_compatible": compatible,
                    "path": str(p),
                }
            )
        return out

    def load_file(self, path: Path) -> Flow:
        """Parse one stored flow file; its file name is the flow's storage identity."""
        return parse_flow_yaml(Path(path).read_text(encoding="utf-8"), name=Path(path).stem)

    def load(self, ref: str, *, referring_dir: Path | None = None) -> Flow:
        return self.load_file(self.resolve(ref, referring_dir=referring_dir))

    def save(self, flow: Flow, *, force: bool = False) -> Path:
        """Write *flow* into its app's directory; existence is judged per app, not per name.

        Another package already owning a flow of this name is not a collision — that is what
        the layout is for — so ``force`` speaks only about the file at :meth:`path`. The cost is
        that the bare name now matches two files and has to be qualified; :meth:`resolve` says
        so instead of choosing.
        """
        check_saveable(flow)  # never write an artefact that cannot run
        path = self.path(flow.name, app=flow.app)
        path.parent.mkdir(parents=True, exist_ok=True)
        rendered = render_flow_yaml(flow)
        if force:
            atomic_write_text(path, rendered)
            return path
        try:
            atomic_create_text(path, rendered)
        except FileExistsError as exc:
            raise UsageError(
                f"flow '{flow.name}' already exists", hint="pass --force to overwrite"
            ) from exc
        return path

    def delete(self, ref: str) -> bool:
        """Delete one flow. Already absent is success; ambiguous is refused.

        Cleanup that has already happened must not fail a teardown, which is why an absent flow
        returns False rather than raising. A name two apps share is a different question:
        removing the wrong app's journey cannot be undone, so the caller is asked which.
        """
        matches = self.find(ref)
        if not matches:
            return False
        if len(matches) > 1:
            raise self._ambiguous(ref, matches)
        matches[0].unlink()
        return True

    def clear(self) -> builtins.list[Path]:
        """Delete every indexed flow and return the exact files removed."""

        deleted: builtins.list[Path] = []
        for path in self.files():
            try:
                path.unlink()
            except FileNotFoundError:
                continue
            deleted.append(path)
        return deleted

    def _declared_app(self, path: Path) -> str | None:
        """The ``app:`` a stored flow declares — None when it declares none or cannot be read."""
        try:
            return self.load_file(path).app
        except (OSError, UsageError, ValueError):
            return None

    def _name_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for path in self.files():
            counts[path.stem] = counts.get(path.stem, 0) + 1
        return counts

    def _known(self) -> str:
        counts = self._name_counts()
        refs = {self.reference(path, counts) or str(path) for path in self.files()}
        return ", ".join(sorted(refs)) or "(none)"

    # `Sequence`, not `list`: this class owns a method called `list`, which shadows the builtin
    # for every annotation declared after it.
    def _ambiguous(self, ref: str, matches: Sequence[Path]) -> UsageError:
        counts = self._name_counts()
        named = ", ".join(
            f"{self.reference(path, counts) or '(unaddressable)'} ({path})" for path in matches
        )
        return UsageError(
            f"flow name '{ref}' is ambiguous: {len(matches)} flows share it",
            hint=f"name one of: {named}",
        )
