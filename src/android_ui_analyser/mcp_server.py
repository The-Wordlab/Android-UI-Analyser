"""MCP server wrapper — a *thin* adapter exposing the engine over the official MCP SDK.

Tools map 1:1 to :class:`~android_ui_analyser.engine.Engine` methods (PRD §11). Each
tool builds nothing of its own: it calls a single shared :class:`Engine` and returns the
pydantic result serialised to JSON (``model_dump``) as a text content block — the exact
same schema the CLI emits. No perception logic lives here.

``build_server(engine)`` returns a configured low-level :class:`mcp.server.Server` so
tests can drive it in-process; ``run_stdio()`` is what ``aua mcp`` invokes.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import mcp.types as types
from mcp.server.lowlevel import Server

from . import DISPLAY_NAME, __version__
from .action_wait import adopted_action_fields, checking_dispatched_action
from .agent_compact import compact_result
from .capabilities import (
    DESKTOP_INSTRUCTION,
    REMOTE_FILES_INSTRUCTION,
    capabilities_for_goal,
    capability_manifest,
    render_mcp_instructions,
)
from .config import Config, load_config
from .engine import Engine, _parse_await_terms
from .errors import AuaError, UsageError
from .mcp_http import (
    PUBLIC_URL_ENV,
    WORKSPACE_ENV,
    clear_workspace,
    create_download_link,
    create_frame_link,
    create_upload_link,
    download_tool_definition,
    downloads_dir,
    frames_dir,
    upload_tool_definition,
    uploads_dir,
)
from .mcp_profiles import (
    COMPACT_FIELD_HELP,
    COMPACT_INSTRUCTIONS,
    COMPACT_WEB_TOOLS,
    MAC_HIDDEN_FIELDS,
    MAC_INSTRUCTIONS,
    MAC_TOOLS,
    WEB_INSTRUCTIONS,
    WEB_TOOL_NAMES,
    ToolProfile,
)
from .platforms import PlatformAdapter, TargetRef
from .projection import Projection, trim_observation_payload
from .schema import OutputFormat, publish_ids
from .selectors import normalize_selector_prefix

SERVER_NAME = DISPLAY_NAME


def _with_image(engine: Engine, args: dict[str, Any]) -> bool | str | None:
    """Per-call ``with_image``, else the engine default set by ``configure``."""
    if "with_image" in args:
        return args["with_image"]
    return getattr(engine, "_default_with_image", None)


def _ordinal(raw: Any) -> int | None:
    """*raw* as a frame-local ordinal, or ``None`` when it is a published stable id.

    A stable id is resolved through the selector instead (see :func:`_selector_from_args`), so
    coercing it here would turn a valid target into a ValueError from inside the dispatcher.
    """
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _point(raw: Any) -> tuple[int, int] | None:
    return (int(raw[0]), int(raw[1])) if raw else None


def _point4(raw: Any) -> tuple[int, int, int, int] | None:
    return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3])) if raw else None


def _element_target(engine: Engine, args: dict[str, Any], *, verb: str) -> Any:
    """The id for a call that takes an id and no selector.

    ``inspect`` reads one element rather than acting on one, so it has no selector parameter to
    carry an identity — but the id a caller holds is a published stable id, and refusing it here
    would mean the one read-only lookup could not accept the ids every other call hands out.
    Resolving through the engine's own key path keeps a single definition of what an id means.
    """
    raw = args.get("id")
    ordinal = _ordinal(raw)
    if ordinal is not None:
        return ordinal
    if isinstance(raw, str) and raw.strip():
        return engine._resolve_action_key(raw.strip(), verb=verb).id
    raise UsageError(f"{verb} needs an element id")


def _selector_from_args(args: dict[str, Any]) -> dict[str, Any] | None:
    """Build the engine selector from an optional stable id, or rid/text/desc (+ index/first).

    ``id`` is accepted here as well as ``stable_key``: ids are *published* as stable ids, so a
    caller pasting one back sends it in the field it came out of. A numeric ``id`` stays an
    ordinal and is handled by the caller of this function.
    """
    from .element_handles import is_handle

    raw_id = args.get("id")
    key = raw_id if is_handle(raw_id) else args.get("stable_key")
    if not (isinstance(key, str) and key.strip()):
        raw = args.get("id")
        if isinstance(raw, str) and raw.strip() and not raw.strip().lstrip("-").isdigit():
            key = raw
    if isinstance(key, str) and key.strip():
        # A stable_key is an identity, not a query: it needs no index/first, and it is the
        # only element name that stays meaningful outside the frame it was published in.
        identity: dict[str, Any] = {"key": key.strip()}
        bounds = args.get("bounds")
        if isinstance(bounds, (list, tuple)) and len(bounds) == 4:
            identity["bounds"] = [int(value) for value in bounds]
        return identity
    rid, text, desc = args.get("rid"), args.get("text"), args.get("desc")
    if rid is None and text is None and desc is None:
        return None
    sel: dict[str, Any] = {
        "rid": normalize_selector_prefix("rid", rid),
        "text": normalize_selector_prefix("text", text),
        "desc": normalize_selector_prefix("desc", desc),
    }
    if args.get("index") is not None:
        sel["index"] = int(args["index"])
    if args.get("first"):
        sel["first"] = True
    return sel


def _optional_mic_target(
    args: dict[str, Any],
) -> tuple[int | None, dict[str, Any] | None]:
    """Return one optional mic control target while refusing ambiguous addressing."""

    target_keys = [
        key for key in ("id", "stable_key", "rid", "text", "desc") if args.get(key) is not None
    ]
    if len(target_keys) > 1:
        raise UsageError(
            "microphone control accepts only one id/stable_key/rid/text/desc target",
            hint="Pass one fresh id or one stable selector; omit the target for audio-only input.",
        )
    if not target_keys:
        if args.get("index") is not None or args.get("first") or args.get("bounds") is not None:
            raise UsageError("index/first/bounds needs a microphone control selector")
        return None, None
    target_key = target_keys[0]
    value = args[target_key]
    if target_key == "id":
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise UsageError("microphone control id must be a nonnegative integer or element key")
        ordinal = _ordinal(value)
        if ordinal is not None and ordinal < 0:
            raise UsageError("microphone control id must be nonnegative")
    if isinstance(value, str) and not value.strip():
        raise UsageError("microphone control target must not be empty")
    identity = target_key == "stable_key" or (target_key == "id" and _ordinal(value) is None)
    if target_key in {"id", "stable_key"} and (args.get("index") is not None or args.get("first")):
        raise UsageError("index/first cannot modify a microphone control id or stable_key")
    bounds = args.get("bounds")
    if bounds is not None:
        if not identity:
            raise UsageError("bounds requires a microphone control element key")
        if (
            not isinstance(bounds, (list, tuple))
            or len(bounds) != 4
            or any(type(coordinate) is not int for coordinate in bounds)
        ):
            raise UsageError("microphone control bounds must contain four integer coordinates")
    selector = _selector_from_args(args)
    element_id = _ordinal(value) if target_key == "id" else None
    if element_id is None and selector is None:
        raise UsageError("microphone control target did not identify an element")
    return element_id, selector


def _dump(result: Any) -> Any:
    # Publish at the boundary: `model_dump` is the internal form and still carries frame
    # ordinals, and this is the last place before the payload reaches an agent.
    return publish_ids(result.model_dump(mode="json") if hasattr(result, "model_dump") else result)


def _engine_method(engine: Engine, name: str) -> Any:
    """Late-bind a new parity method while CLI/engine and MCP land concurrently."""
    return getattr(engine, name)


_LAUNCH_ARGUMENTS_PROP: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Process arguments for the launched app, in order (iOS simulators only; "
    "Android has none and refuses them).",
}
_WITH_IMAGE_PROP: dict[str, Any] = {
    "type": ["boolean", "string"],
    "description": "Keep the returned frame (true or destination path); false disables output. Overrides configure default without another capture.",
}
_OBSERVE_FIELDS_PROP: dict[str, Any] = {
    "type": "string",
    "description": (
        "Columns to keep in the returned `observation` ('all' = full dump). Defaults to a "
        "compact view. This is the cost dial the renamed tools kept instead of `observe`: the "
        "screen always comes back — that is the point of the name — but you choose how much of "
        "it, which is what the CLI's --observe-fields already offered."
    ),
}
_OBSERVE_META_PROP: dict[str, Any] = {
    "type": "string",
    "description": (
        "`meta` keys to keep in the returned `observation`: 'changed' (default — did the screen "
        "move, where am I, plus anything you must not miss), 'all', or a comma-separated key "
        "list. The second cost dial, independent of `observe_fields` on purpose: wanting every "
        "column is not the same as wanting every hint. Research tasks, deeplink suggestions, "
        "capture hints and locale are not in 'changed' — call analyze_screen when you want them."
    ),
}
_XY_PROP: dict[str, Any] = {
    "type": "array",
    "items": {"type": "integer"},
    "minItems": 2,
    "maxItems": 2,
    "description": "A point as [x,y].",
}
_OBSERVE_PROP: dict[str, Any] = {
    "type": "boolean",
    "default": True,
    "description": "Also return the post-action screen analysis.",
}
_ELEMENT_ID_PROP: dict[str, Any] = {
    "type": ["integer", "string"],
    "description": (
        "Copy an element's id from the latest observation, including stable strings like "
        "'el:...'. Also accepts a current-frame numeric ordinal. Do not put this id in rid."
    ),
}
_RESOURCE_ID_PROP: dict[str, Any] = {
    "type": "string",
    "description": (
        "Match the app's resource/test id (resource_id/rid), e.g. 'submit'. "
        "This is not the observation's element id ('el:...')."
    ),
}
_RELATION_SELECTOR_PROP: dict[str, Any] = {
    "type": "object",
    "properties": {
        "rid": _RESOURCE_ID_PROP,
        "text": {"type": "string"},
        "desc": {"type": "string"},
        "index": {"type": "integer", "minimum": 0},
    },
    "oneOf": [
        {"required": ["rid"]},
        {"required": ["text"]},
        {"required": ["desc"]},
    ],
    "additionalProperties": False,
}
_UNTIL_PROPS: dict[str, dict[str, Any]] = {
    "until": {
        "type": "string",
        "description": (
            "After the action, wait for comma-separated semantic terms such as "
            "'rid:result,!text:Loading', then return that settled screen in this same call. "
            "At least one term must be positive arrival evidence."
        ),
    },
    "until_timeout": {
        "type": "integer",
        "default": 30000,
        "minimum": 0,
        "description": "Maximum milliseconds to wait for until.",
    },
    "until_poll": {
        "type": "integer",
        "default": 500,
        "minimum": 10,
        "description": "Milliseconds between until predicate checks.",
    },
}
_DATABASE_PARAMS_PROP: dict[str, Any] = {
    "oneOf": [
        {"type": "array"},
        {"type": "object", "additionalProperties": True},
    ],
    "description": "SQLite bind parameters as a JSON array or object.",
}
_SELECTOR_PROPS: dict[str, Any] = {
    "rid": _RESOURCE_ID_PROP,
    "text": {"type": "string", "description": "Match by visible text."},
    "desc": {"type": "string", "description": "Match by content-desc."},
    "stable_key": {
        "type": "string",
        "description": (
            "Accept a published element handle (el:...) or a reusable selector key "
            "(e.g. rid:continueBtn). Prefer the observation's id: handles follow the same "
            "identified item across reordering and refuse an unavailable or uncertain match."
        ),
    },
    "bounds": {
        "type": "array",
        "items": {"type": "integer"},
        "minItems": 4,
        "maxItems": 4,
        "description": (
            "Where stable_key was seen, as [x1,y1,x2,y2]. Only used to pick between several "
            "elements sharing that key, as reusable list rows do."
        ),
    },
    "index": {"type": "integer", "description": "0-based index when the selector is ambiguous."},
    "first": {"type": "boolean", "default": False, "description": "Take the first match."},
}

# These are the public agent-facing names. The shorter verbs used to advertise an optional
# ``observe`` switch even though their default response already analyzed the resulting screen.
# Models repeatedly ignored that response and called ``analyze_screen`` anyway. Make the
# behavior impossible to miss at tool-selection time, and keep the terse names internal only.
_ANALYZED_TOOL_NAMES: dict[str, str] = {
    "tap": "tap_and_analyze",
    "input": "input_and_analyze",
    "set_files": "upload_and_analyze",
    "save_as": "save_as_and_analyze",
    "swipe": "swipe_and_analyze",
    "key": "key_and_analyze",
    "back_gesture": "back_gesture_and_analyze",
    "wait": "wait_and_analyze",
    "wait_changed": "wait_changed_and_analyze",
    "long_press": "long_press_and_analyze",
    "drag": "drag_and_analyze",
    "mic_inject": "mic_inject_and_analyze",
    "mic_speak": "mic_speak_and_analyze",
    "scroll_to": "scroll_to_and_analyze",
    "wait_stable": "wait_stable_and_analyze",
    "double_tap": "double_tap_and_analyze",
    "clear": "clear_and_analyze",
    "scroll": "scroll_and_analyze",
    "expect": "expect_and_analyze",
    "hide_keyboard": "hide_keyboard_and_analyze",
    "open_link": "open_link_and_analyze",
    "menu": "menu_and_analyze",
    "do": "do_and_analyze",
    "app_window": "app_window_and_analyze",
    "paste": "paste_and_analyze",
    "erase": "erase_and_analyze",
    "a11y_scroll": "a11y_scroll_and_analyze",
    "flags_apply": "flags_apply_and_analyze",
}
_ANALYZED_TOOL_BASES = {public: base for base, public in _ANALYZED_TOOL_NAMES.items()}
_POST_ACTION_WAIT_TOOLS = frozenset({*_ANALYZED_TOOL_BASES, "app_launch_and_analyze", "select_option"})
_ICON_TOOLS = _POST_ACTION_WAIT_TOOLS | {
    "analyze_screen", "session_start", "await_and_analyze", "back_until_and_analyze",
}
_OBSERVATION_TOOL_NAMES = frozenset(
    {
        *_POST_ACTION_WAIT_TOOLS,
        "await_and_analyze",
        "back_until_and_analyze",
        "session_start",
        "session_autopilot",
        "session_walk",
        # `install_app` folds in a screen only when asked to launch. Trimming is a no-op on the
        # responses that carry none, and leaving it out is how MCP and the CLI drifted before:
        # MCP returned every field of every element while the CLI trimmed.
        "install_app",
    }
)
_PHASE_DONE_PROP = {
    "type": "object",
    "description": (
        "Optional checkpoint from the previous result. It advances the current goal phase "
        "without an extra tool call before this tool runs."
    ),
    "properties": {
        "id": {"type": "string"},
        "evidence": {"type": "string", "minLength": 1},
    },
    "required": ["id", "evidence"],
    "additionalProperties": False,
}


_CONTEXT_TOOLS = frozenset({"browser_pages", "browser_proxy", "browser_har", "browser_storage"})


def _observe_context_change(engine: Engine, result: dict[str, Any], *, since_ms: int) -> None:
    """A changed browser context invalidates all preceding ids, including on read failure."""
    result["observation_present"] = False
    try:
        # Keep this read to the new DOM. Never replay a context change
        # because its readback failed (for instance if the last tab closed).
        frame = engine.analyze(
            source="hierarchy", no_cache=True, with_image=False, diagnostics_since_ms=since_ms,
        )
        if engine._observation_is_loading(frame):
            frame.meta.arrival_state = "loading"
            result["note"] = "The new page is loading. Wait for the expected destination."
        result["observation"] = _dump(frame)
        result["observation_present"] = True
    except Exception as exc:
        result["observation_error"] = exc.code if isinstance(exc, AuaError) else "read_failed"
        result["note"] = (
            "Browser context changed. The new page could not be read. "
            "Discard prior ids and check the active page before continuing."
        )


def _validate_until(name: str, args: dict[str, Any]) -> None:
    """Validate a folded action wait before the action can mutate device state."""
    predicate = args.get("until")
    dangling = [key for key in ("until_timeout", "until_poll") if key in args]
    if "until" in args:
        if not isinstance(predicate, str):
            raise UsageError("until needs a string predicate")
        _parse_await_terms(predicate, require_positive=True)
        return
    if name in _POST_ACTION_WAIT_TOOLS and dangling:
        raise UsageError(
            f"{' and '.join(dangling)} only bounds `until`, and no until predicate was given",
            hint="Name the semantic arrival evidence in `until`, for example "
            "'rid:result,!text:Loading'.",
        )


def _fold_action_until(
    engine: Engine,
    name: str,
    args: dict[str, Any],
    payload: Any,
) -> Any:
    """Adopt predicate evidence as an action's final observation, like CLI ``--until``."""
    predicate = args.get("until")
    if name not in _POST_ACTION_WAIT_TOOLS or not predicate or not isinstance(payload, dict):
        return payload
    if not payload.get("ok") or payload.get("observation_present") is None:
        return payload
    timeout_ms = int(args.get("until_timeout", 30000))
    with checking_dispatched_action(str(predicate)):
        awaited = engine.await_predicate(
            str(predicate),
            timeout_ms=timeout_ms,
            poll_ms=int(args.get("until_poll", 500)),
            observe=True,
            adopt_action=True,
            **({"with_image": args["with_image"]} if "with_image" in args else {}),
        )
    for key, value in adopted_action_fields(
        awaited, predicate=str(predicate), requested_ms=timeout_ms, previous_change=payload.get("change"),
    ).items():
        payload[key] = _dump(value)
    return payload


_OBSERVATION_HELP = (
    " Returns the analyzed resulting screen in `observation`; "
    "use its fresh ids directly and do not call analyze_screen next."
)


def _as_analyzed_tool(tool: types.Tool) -> types.Tool:
    """Rename an observed tool and remove the now-contradictory ``observe`` input."""
    public_name = _ANALYZED_TOOL_NAMES.get(tool.name)
    if public_name is None:
        return tool
    schema = dict(tool.inputSchema)
    properties = dict(schema.get("properties") or {})
    properties.pop("observe", None)
    # `observe` contradicted the name; a *width* control does not. Without it MCP had no cost
    # control at all and returned the whole tree on every action, while the CLI trimmed by default.
    properties["observe_fields"] = _OBSERVE_FIELDS_PROP
    properties["observe_meta"] = _OBSERVE_META_PROP
    properties.update(_UNTIL_PROPS)
    schema["properties"] = properties
    return types.Tool(
        name=public_name,
        description=f"{tool.description or 'Perform the action.'}{_OBSERVATION_HELP}",
        inputSchema=schema,
    )


def _with_phase_checkpoint(tool: types.Tool) -> types.Tool:
    """Give every MCP operation the same no-extra-call phase checkpoint as the CLI."""
    if tool.name in {"credential_request", "desktop_access", "companion_status", "ios_device_setup"}:
        return tool
    schema = dict(tool.inputSchema)
    properties = dict(schema.get("properties") or {})
    if tool.name in _ICON_TOOLS:
        properties["with_icons"] = {
            "type": "boolean",
            "description": "Include up to 8 unnamed icon crops keyed to visible IDs when fresh pixels exist.",
        }
    if tool.name == "session_start":
        schema["properties"] = properties
        return tool.model_copy(update={"inputSchema": schema})
    properties["phase_done"] = _PHASE_DONE_PROP
    properties["expect_error"] = {
        "type": "string",
        "description": (
            "Exact machine-readable error code intentionally probed by this invocation; "
            "session review treats it as expected only when the returned code matches."
        ),
    }
    schema["properties"] = properties
    return types.Tool(name=tool.name, description=tool.description, inputSchema=schema)


# --------------------------------------------------------------------------- tool specs


def _tool_definitions() -> list[types.Tool]:
    """The MCP tool catalogue (input schemas only; output is JSON text content)."""
    from .platforms.registry import available_platforms

    match_enum = ["exact", "contains", "regex"]
    source_enum = ["auto", "hierarchy", "vision"]
    from .mcp_development_tools import tool_definitions as development_tool_definitions
    from .mcp_report_tools import tool_definitions as report_tool_definitions

    local = not (os.environ.get(PUBLIC_URL_ENV) or os.environ.get(WORKSPACE_ENV))
    platforms = list(available_platforms())
    local_web: dict[str, Any] = {}
    if local:
        platforms.append("chrome")
        local_web = {
            **_UNTIL_PROPS,
            "desktop_fallback": {
                "type": "boolean",
                "description": (
                    "Omit for automatic Mac Accessibility recovery. False disables desktop access "
                    "and requests a background tab in running Chrome with an extension token. "
                    "True requires permission. Never replays input."
                ),
            },
        }
    tools = [
        *development_tool_definitions(),
        *report_tool_definitions(),
        types.Tool(
            name="companion_status",
            description=(
                "Local cached model availability. No inference or refresh. "
                "Use with_icons on the action for immediate visual hints."
            ),
            inputSchema={
                "type": "object",
                "properties": {"details": {"type": "boolean"}},
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="ios_device_setup",
            description=(
                "Local physical iPhone/iPad setup. Preview with app (bundle ID) first. "
                "Pin the returned device, team and app. Configure reuses a runner. "
                "Ask the owner before install or renew, which sign and install AuATap. "
                "Set activate=true on apply to pin this server's next explicit "
                "session_start(platform='ios-device'), or use the returned --config. No tap."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "app": {"type": "string"},
                    "device": {"type": "string"},
                    "team": {"type": "string"},
                    "activate": {"type": "boolean", "default": False},
                    "action": {"type": "string", "default": "preview",
                               "enum": ["preview", "configure", "install", "renew"]},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="desktop_access",
            description=(
                "Check local Mac permissions for native controls without reading the screen "
                "or switching sessions. Only with user consent, request=true offers a "
                "cancellable setup dialog. Only status=ready confirms access."
            ),
            inputSchema={
                "type": "object",
                "properties": {"request": {"type": "boolean", "default": False}},
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="credential_request",
            description=(
                "Open a private masked Save/Cancel dialog on the MCP server host and save "
                "one environment variable to a .env file. Use when a required API key is "
                "missing; the user types it directly, never in chat or a tool argument. "
                "Returns status only. No device/session is required. A nonempty saved value "
                "is preserved unless replace=true. Requires a graphical desktop on the server "
                "host; remote/headless clients cannot display it locally. The consumer must "
                "load .env as data; saving does not update the server's environment."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "pattern": "^[A-Za-z_][A-Za-z0-9_]*$",
                        "description": "Environment variable name, never its secret value.",
                    },
                    "env_file": {
                        "type": "string",
                        "default": ".env",
                        "description": "Host .env path; prefer an absolute project path.",
                    },
                    "replace": {"type": "boolean", "default": False},
                    "timeout_s": {"type": "integer", "default": 300, "minimum": 1, "maximum": 3600},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="capabilities",
            description=(
                "Discover AuA capabilities, ranked for an optional goal. Start a new kind of "
                "task here only when session_start did not already surface what you need."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "goal": {
                        "type": "string",
                        "description": "Optional natural-language task used to rank the catalogue.",
                    }
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="policy_status",
            description=(
                "Host-only readiness for the optional guarded local policy: effective config, "
                "dependency and artifact/hash checks, and warm-daemon compatibility. Never "
                "loads a model or touches an Android device."
            ),
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="session_start",
            description=(
                "Start goal-aware target work: observe once, surface relevant capabilities, "
                "and return the safest exact recommended call. Use this first."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "The end-to-end test goal."},
                    "platform": {
                        "type": "string",
                        "enum": platforms,
                        "description": (
                            "Choose a platform after finishing the previous session."
                            + (" Local chrome requires approval and a URL each session." if local else "")
                        ),
                    },
                    **local_web,
                    "url": {
                        "type": "string",
                        "description": (
                            "Platform web: the http(s) page the browser opens. Needed unless the "
                            "server's config names one; a new url starts a fresh browser."
                        ),
                    },
                    "contract_yaml": {
                        "type": "string",
                        "description": (
                            "Authored version-1 YAML checkpoints; only fresh assertion proof "
                            "can complete them."
                        ),
                    },
                    "artifacts_dir": {
                        "type": "string",
                        "description": (
                            "Directory for the cross-command evidence bundle; over aua mcp "
                            "--http a relative path lands in the session workspace. "
                            "Required and non-empty when evidence='all' or junit=true."
                        ),
                    },
                    "evidence": {
                        "type": "string",
                        "enum": ["none", "failures", "all"],
                        "default": "failures",
                        "description": (
                            "Omit or use 'failures' for the default; 'none' disables automatic "
                            "evidence. Neither needs artifacts_dir. 'all' requires artifacts_dir."
                        ),
                    },
                    "junit": {
                        "type": "boolean",
                        "default": False,
                        "description": "Write JUnit results; true requires artifacts_dir.",
                    },
                    "wait_for_lease_s": {
                        "type": "number",
                        "minimum": 0,
                        "default": 0,
                        "description": "Bounded device-lease wait in seconds; never steals.",
                    },
                    "start_emulator": {
                        "type": "boolean",
                        "default": True,
                        "description": "Android compatibility alias for provision_target.",
                    },
                    "provision_target": {
                        "type": "boolean",
                        "description": (
                            "Start a compatible selected-platform virtual target when no "
                            "matching target is free."
                        ),
                    },
                    "avoid_targets": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Serials this session must not use, such as a target a failed run "
                            "broke on. AuA picks another free one or provisions a new one."
                        ),
                    },
                    "needs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Required capabilities interpreted by the selected platform "
                            "(Android: root, play, proxy, medium-phone); animations remains a "
                            "shared session-environment request. Record evidence reports on "
                            "medium-phone, a 1080-pixel-wide phone screen up to 2400 px tall."
                        ),
                    },
                    "headed": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Require a visible virtual target; if AuA starts one, show its window."
                        ),
                    },
                    "audio": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "When provisioning boots one, keep host audio enabled so "
                            "microphone injection is available."
                        ),
                    },
                    "animations": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Enable Android animations for this session and restore prior scales "
                            "at finish; animation goals infer this automatically."
                        ),
                    },
                    "avd": {
                        "type": "string",
                        "description": (
                            "Use this AVD and no other; AuA starts it when it is not running."
                        ),
                    },
                    "virtual_target": {
                        "type": "string",
                        "description": (
                            "Use this virtual-target definition of the selected platform and no "
                            "other; avd is the Android alias."
                        ),
                    },
                    "package": {
                        "type": "string",
                        "description": "Launch and observe this package before planning.",
                    },
                    "activity": {
                        "type": "string",
                        "description": "Optional launcher Activity to pin with package.",
                    },
                    "apk": {
                        "type": "string",
                        "description": "Install this APK before planning; the bundle may name the package.",
                    },
                    "reinstall": {"type": "boolean", "default": False},
                    "fresh": {
                        "type": "boolean",
                        "default": False,
                        "description": "Uninstall an existing copy before installing the APK.",
                    },
                    "confirmed": {
                        "type": "boolean",
                        "default": False,
                        "description": "Required confirmation for a destructive fresh install.",
                    },
                    "grant_permissions": {
                        "type": "boolean",
                        "default": False,
                        "description": "Grant runtime permissions after app installation.",
                    },
                    "launch_app": {
                        "type": "boolean",
                        "default": True,
                        "description": "Launch the selected package. On Mac, false binds the named running app without launching it.",
                    },
                    "helper": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Run the authored contract end-to-end inside the device helper, "
                            "then finish the session and restore helper/session state. Requires "
                            "contract_yaml and never falls back to host-agent execution."
                        ),
                    },
                },
                "required": ["goal"],
                "if": {
                    "anyOf": [
                        {"properties": {"evidence": {"const": "all"}}, "required": ["evidence"]},
                        {"properties": {"junit": {"const": True}}, "required": ["junit"]},
                    ]
                },
                "then": {
                    "required": ["artifacts_dir"],
                    "properties": {"artifacts_dir": {"minLength": 1}},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="session_review",
            description=(
                "Review exact caller-visible top_level_calls (lifecycle_calls + task_calls), "
                "journal_events including folded_internal_events, elapsed time, failures, "
                "redundant patterns, and savings. reporting_call_included=false means the "
                "embedded snapshot precedes this review/finish invocation."
            ),
            inputSchema={
                "type": "object",
                "properties": {"session_id": {"type": "string"}},
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="session_progress",
            description=(
                "Return ordered goal phases, the active checkpoint, and one exact next call. "
                "Analyzed tool results include this automatically; call explicitly only after "
                "reconnecting."
            ),
            inputSchema={
                "type": "object",
                "properties": {"session_id": {"type": "string"}},
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="session_walk",
            description=(
                "Follow 1–4 exact navigation targets in one call. Compare two with compare=true "
                "and verify both returns. Only for approved reversible navigation. Never try "
                "unknown effects or autosaving forms. Inspect steps and the final observation."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array", "minItems": 1, "maxItems": 4,
                        "description": "Label, el: or rid: ID, or a step with an exact UI check.",
                        "items": {"anyOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "oneOf": [{"required": ["target"]}, {"required": ["intent", "until"]}],
                                "properties": {
                                    "target": {"type": "string"},
                                    "intent": {"type": "string", "description": "Opt in to one configured local policy choice instead of target. Requires until."},
                                    "option": {"type": "string", "description": "Native option label."},
                                    "until": {"type": "string", "description": "New text:, desc: or rid:."},
                                },
                                "additionalProperties": False,
                            },
                        ]},
                    },
                    "compare": {"type": "boolean", "default": False},
                    "with_image": {"type": "boolean", "description": "Step PNGs and inline overview."},
                    "with_video": {
                        "type": "boolean",
                        "description": "Export existing recorded samples to MP4 if available.",
                    },
                    "session_id": {"type": "string"},
                },
                "required": ["steps"], "additionalProperties": False,
            },
        ),
        types.Tool(
            name="session_autopilot",
            description=(
                "Let the configured warm local policy choose and directly execute a bounded "
                "stretch of fresh-frame, guard-approved navigation taps. AuA re-observes every "
                "action and hands control back on uncertainty, no progress, repetition, input, "
                "mutation, or proof work. Requires policy advisory mode."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "max_steps": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 20,
                        "default": 6,
                    },
                    "max_duration_ms": {
                        "type": "integer",
                        "minimum": 1000,
                        "maximum": 300000,
                        "default": 30000,
                    },
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="session_finish",
            description=(
                "Finish the session, restore session-owned reversible state, release its lease, "
                "and return a compact final verdict. By default an AuA-started target remains warm "
                "until the lease-gated idle timeout; set retain_started_target=false for unattended "
                "runs that must stop that exact boot at cleanup. Set summary=false only when the "
                "full review/evidence payload is needed."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "session_id": {"type": "string"},
                    "allow_incomplete": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Explicitly terminate despite incomplete authored checkpoints."
                        ),
                    },
                    "summary": {
                        "type": "boolean",
                        "default": True,
                        "description": "Compact verdict/cleanup/accounting instead of full detail.",
                    },
                    "retain_started_target": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "Keep an AuA-started target warm; false stops only this session's exact "
                            "boot token after reversible cleanup."
                        ),
                    },
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="session_candidate_flow",
            description=(
                "Preview a contract-proven action path. Replay/save require an explicit reset "
                "flow; saving occurs only after both reset and candidate replay pass."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "session_id": {"type": "string"},
                    "reset_flow": {
                        "type": "string",
                        "description": "Saved flow name or absolute YAML path for deterministic reset.",
                    },
                    "replay": {"type": "boolean", "default": False},
                    "save": {"type": "boolean", "default": False},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="job_start",
            description=(
                "Start one durable read-only wait and return immediately with a reconnectable "
                "job id. Ordinary device tools are serialized until it finishes or is cancelled."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "operation": {
                        "type": "string",
                        "enum": [
                            "await", "wait-stable", "wait-changed", "wait-after-change",
                            "idle-duration",
                        ],
                    },
                    "predicate": {
                        "type": "string",
                        "description": "Required for await, e.g. 'rid:result,!text:Loading'.",
                    },
                    "timeout_ms": {"type": "integer", "minimum": 1, "default": 60000},
                    "poll_ms": {"type": "integer", "minimum": 10, "default": 120},
                    "settle_ms": {"type": "integer", "minimum": 1, "default": 1200},
                    "confirmation_ms": {
                        "type": "integer",
                        "minimum": 0,
                        "default": 1800,
                    },
                    "observe": {"type": "boolean", "default": True},
                },
                "required": ["operation"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="job_status",
            description="Reconnect to a durable wait by id without restarting it.",
            inputSchema={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "recent_output": {
                        "type": "boolean",
                        "default": False,
                        "description": "Include lifecycle events and latest result/error.",
                    },
                },
                "required": ["job_id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="job_wait",
            description=(
                "Wait at most 10 seconds for a durable job; a running result keeps the same id."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "timeout_ms": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 10000,
                        "default": 5000,
                    },
                },
                "required": ["job_id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="job_cancel",
            description="Cancel a durable wait and briefly await terminal acknowledgement.",
            inputSchema={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "wait_ms": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 10000,
                        "default": 1000,
                    },
                },
                "required": ["job_id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="job_list",
            description="List recent durable waits visible to this owner.",
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="orient",
            description=(
                "Return the current app's known screens, verified route suggestions, recipes, "
                "deeplinks, notes, and research tasks without navigating."
            ),
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="reach",
            description=(
                "Reach a semantic destination in one call using the safest verified option: "
                "goto, then a matching safe flow, then an explicitly permitted deeplink or assist."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "goal": {"type": "string"},
                    "until": {
                        "type": "string",
                        "description": "Arrival predicate, for example 'rid:result,!text:Loading'.",
                    },
                    "timeout_ms": {"type": "integer", "default": 30000, "minimum": 0},
                    "poll_ms": {"type": "integer", "default": 300, "minimum": 10},
                    "allow_unsafe": {"type": "boolean", "default": False},
                    "allow_destructive": {"type": "boolean", "default": False},
                    "assist": {
                        "type": "boolean",
                        "default": False,
                        "description": "Permit configured planner assistance after deterministic options.",
                    },
                },
                "required": ["goal"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="await_and_analyze",
            description=(
                "Wait for all comma-separated positive/negative semantic terms and return the "
                "settled analyzed screen plus per-term evidence in one call."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "with_image": _WITH_IMAGE_PROP,
                    "predicate": {
                        "type": "string",
                        "description": "For example 'rid:result,!text:Loading'.",
                    },
                    "timeout_ms": {"type": "integer", "default": 60000, "minimum": 0},
                    "poll_ms": {"type": "integer", "default": 500, "minimum": 10},
                    "match": {
                        "type": "string",
                        "enum": match_enum,
                        "default": "contains",
                    },
                    "ignore_case": {"type": "boolean", "default": False},
                    "observe_fields": _OBSERVE_FIELDS_PROP,
                    "observe_meta": _OBSERVE_META_PROP,
                },
                "required": ["predicate"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="flow_list",
            description=(
                "List saved flows with app/context compatibility, step count, parameters, "
                "arrival proof, description, and path. Flows are filed per app; pass app to "
                "narrow to one package, and replay a flow by its `ref` (a bare name, or "
                "`<package>:<name>` when two apps share one)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "app": {
                        "type": "string",
                        "description": "Package whose flows to list (plus app-agnostic ones).",
                    }
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="flow_save",
            description=(
                "Preview recent recorded actions as an editable reusable flow without writing. "
                "Review scope, value-free selector_resilience, and arrival proof. An unmapped "
                "arrival is captured only from a positive action-bound until satisfied on the "
                "same frame; otherwise it remains unverified. Set save=true only after review. "
                "With yaml, save that flow text instead (an edited flow_show result); force "
                "overwrites."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "yaml": {
                        "type": "string",
                        "description": "Flow YAML to save as is, instead of recorded actions.",
                    },
                    "last": {"type": "integer", "default": 12, "minimum": 1},
                    "save": {
                        "type": "boolean",
                        "default": False,
                        "description": "Write the previewed flow; default false writes nothing.",
                    },
                    "force": {"type": "boolean", "default": False},
                    "dry_run": {
                        "type": "boolean",
                        "default": False,
                        "description": "Deprecated non-writing alias; preview is already default.",
                    },
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="flow_show",
            description="Return a saved flow's YAML, to read or edit and save with flow_save.",
            inputSchema={
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="flow_delete",
            description=(
                "Idempotently delete a saved flow. Returns deleted=false and "
                "status=already_absent when it was already gone. Qualify the name as "
                "`<package>:<flow>` when two apps own flows of that name."
            ),
            inputSchema={
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="map_find",
            description="Find a context-compatible learned route and return its exact goto call without acting.",
            inputSchema={
                "type": "object",
                "properties": {
                    "goal": {"type": "string"},
                    "package": {"type": "string"},
                },
                "required": ["goal"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="suite_run",
            description="Run a YAML acceptance checklist as one grouped assertion call.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "text": {"type": "string", "description": "Inline YAML when path is '-'."},
                    "continue_on_fail": {"type": "boolean", "default": False},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="logcat_mark",
            description="Set a named device-clock logcat mark before the action under test.",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "default": "default"},
                    "clear": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="logcat_dump",
            description="Read only logcat lines since a named mark, with optional grep/tag filters.",
            inputSchema={
                "type": "object",
                "properties": {
                    "since": {
                        "type": "string",
                        "description": (
                            "A mark name, or a time back from now such as 30s or 10m. "
                            "Default: the last action."
                        ),
                    },
                    "grep": {"type": "string"},
                    "tag": {"type": "string"},
                    "lines": {"type": "integer", "minimum": 1},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="app_log_prefs_get",
            description=(
                "Read one app's persisted app_logs preferences: which tags it ignores, which "
                "it reports despite the built-in noise list, any only-list, and the line, "
                "per-tag and priority settings — plus what they resolve to and what the "
                "built-in list already hides."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string", "description": "App id to read."},
                },
                "required": ["package"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="app_log_prefs_set",
            description=(
                "Persist one app's app_logs preferences: ignore a chatty tag, stop ignoring one "
                "(including a tag the built-in noise list hides), keep only the tags you are "
                "chasing, or raise the 20-line budget and the 5-per-tag cap. Stored per app id "
                "beside its map on this host, so every later session inherits it — unlike "
                "`configure`, which lasts this session and applies to every app. Needs no "
                "device. `F` lines survive every tag filter, so this can never hide a crash, "
                "and an ignored tag stays ignored even when only_tags names it too. `configure` "
                "set in this session outranks what is stored here."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string", "description": "App id these apply to."},
                    "ignore_tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Tags to stop reporting for this app (prefix match).",
                    },
                    "unignore_tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Tags to report again — reaches the built-in noise list too. Tags "
                            "that were not being ignored come back in `not_ignored`."
                        ),
                    },
                    "only_tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Report ONLY these tags for this app; [] clears the list. A narrowed "
                            "window says so, as `only` in the digest."
                        ),
                    },
                    "levels": {
                        "type": "string",
                        "description": (
                            "Priority SET, not a floor (default 'DWEF'). 'I' is noisier than 'D' "
                            "on Android, so widen to 'DIWEF' only when chasing a library."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "description": "Lines attached per action (default 20), head+tail on overflow.",
                    },
                    "per_tag": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "description": "Lines one tag may contribute before it is capped (default 5). "
                        "A tag named in only_tags is never capped.",
                    },
                    "scan_lines": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 5000,
                        "description": "Lines read from the window before filtering (default 600).",
                    },
                    "enabled": {
                        "type": "boolean",
                        "description": "Fold this one app's logs into its observations, or not.",
                    },
                    "reset": {
                        "type": "boolean",
                        "default": False,
                        "description": "Forget this app's preferences; cannot be combined with a change.",
                    },
                },
                "required": ["package"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="analyze_screen",
            description="Analyze the current screen and return Set-of-Marks JSON "
            "(elements with stable ids, bounds, centers).",
            inputSchema={
                "type": "object",
                "properties": {
                    "source": {"type": "string", "enum": source_enum, "default": "auto"},
                    "with_ocr": {"type": "boolean"},
                    "no_cache": {
                        "type": "boolean",
                        "default": False,
                        "description": "Force a fresh capture instead of reusing cached hierarchy data.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Return the single best-matching element.",
                    },
                    "with_image": {
                        "type": "boolean",
                        "default": False,
                        "description": "Also save the raw screenshot; its path is in meta.raw_image.",
                    },
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="has",
            description="Quick check: is this text on screen right now? Returns "
            "{found, source, bounds?}.",
            inputSchema={
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "match": {"type": "string", "enum": match_enum, "default": "contains"},
                    "ignore_case": {"type": "boolean", "default": False},
                    "ocr_fallback": {"type": "boolean", "default": True},
                    "by": {
                        "type": "string",
                        "enum": ["text", "id", "desc"],
                        "default": "text",
                        "description": "Match by text, resource-id (finds pruned containers), or desc.",
                    },
                },
                "required": ["text"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="tap",
            description=(
                "Tap by a fresh observation id or by one stable rid/text/desc selector. "
                "Prefer a stable selector when available. For a visual target, use point "
                "in original screenshot pixels."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "id": _ELEMENT_ID_PROP,
                    **_SELECTOR_PROPS,
                    "point": {**_XY_PROP, "items": {"type": "integer", "minimum": 0}},
                    "mouse": {
                        "type": "boolean",
                        "description": "Mac apps: mouse click for a button that ignores a tap.",
                    },
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "oneOf": [
                    {"required": ["point"]},
                    {"required": ["id"]},
                    {"required": ["rid"]},
                    {"required": ["text"]},
                    {"required": ["desc"]},
                ],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="set_files",
            description=(
                "Give the page local files without a native dialog. Target a file input, its label, "
                "or the button that asks for a file (clicked once). rid also finds a hidden input. "
                "No target: the page's only file input, or on macOS the app's open file window. "
                "Success is not proof of a server upload."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "files": {"type": "array", "items": {"type": "string"},
                              "description": "Absolute paths on the AuA host. [] clears the selection."},
                    "id": _ELEMENT_ID_PROP,
                    **{key: _SELECTOR_PROPS[key] for key in ("rid", "text", "desc", "index", "first")},
                    "point": {**_XY_PROP, "items": {"type": "integer", "minimum": 0}},
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["files"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="save_as",
            description="Save under an exact path in a Mac app's open Save window and check the "
            "file on disk. Run the app's Save As or Export command first.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "allow_destructive": {
                        "type": "boolean", "default": False,
                        "description": "Permit replacing a file that is there already.",
                    },
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="select_option",
            description="Select one native single-choice option by exact value or label; returns its screen.",
            inputSchema={
                "type": "object",
                "properties": {"id": _ELEMENT_ID_PROP, "value": {"type": "string"},
                               "label": {"type": "string"}, "observe": _OBSERVE_PROP,
                               "with_image": _WITH_IMAGE_PROP, **_UNTIL_PROPS},
                "required": ["id"],
                "oneOf": [{"required": ["value"], "not": {"required": ["label"]}},
                          {"required": ["label"], "not": {"required": ["value"]}}],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="input",
            description=(
                "Type text into the element with the given id; optionally use the IME submit "
                "action or name one explicit semantic app send control."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "id": _ELEMENT_ID_PROP,
                    "text": {"type": "string"},
                    "submit": {"type": "boolean", "default": False},
                    "send": {
                        "type": "string",
                        "description": "Stable id of the app's explicit send control.",
                    },
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["id", "text"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="swipe",
            description="Swipe a direction (up|down|left|right) or by explicit "
            "[x1,y1,x2,y2] coordinates. With an element (id/rid/text/desc) the swipe happens "
            "on it: inside the scrollable that holds it, else across the element itself. Aim a "
            "carousel, card deck or pager at its card; a swipe across the screen can miss it.",
            inputSchema={
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                    "id": _ELEMENT_ID_PROP,
                    **{key: value for key, value in _SELECTOR_PROPS.items()
                       if key in {"rid", "text", "desc", "index"}},
                    "coords": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 4,
                        "maxItems": 4,
                    },
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="drag",
            description=(
                "Drag: press at the start, optionally hold still (hold_ms), move smoothly to the "
                "end over duration_ms, release without a fling. Use it for games, sliders, "
                "pull-to-aim, drag-and-drop and reordering; use swipe/scroll to move content. "
                "Start is an element (id/rid/text/desc) or from_coords; end is an element "
                "(to_id/to_rid/to_text/to_desc) or to_coords; coords=[x1,y1,x2,y2] sets both."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "id": _ELEMENT_ID_PROP,
                    **{key: value for key, value in _SELECTOR_PROPS.items()
                       if key in {"rid", "text", "desc", "index"}},
                    "to_id": _ELEMENT_ID_PROP,
                    "to_rid": _RESOURCE_ID_PROP,
                    "to_text": {"type": "string", "description": "End at the element with this text."},
                    "to_desc": {"type": "string", "description": "End at the element with this content-desc."},
                    "from_coords": _XY_PROP,
                    "to_coords": _XY_PROP,
                    "coords": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "minItems": 4,
                        "maxItems": 4,
                        "description": "Start and end as [x1,y1,x2,y2].",
                    },
                    "duration_ms": {"type": "integer", "default": 500},
                    "hold_ms": {"type": "integer", "default": 0},
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="key",
            description="Press a hardware/navigation key (back|home|enter|recents|KEYCODE_*). On a "
            "Mac also a command by meaning (copy, paste, select-all, find, new-tab, close-tab, "
            "new-window, save, undo, reload, settings) or a chord such as cmd+o.",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="back_until_and_analyze",
            description=(
                "Navigate back in one bounded call until semantic destination evidence is "
                "present. Re-resolves a visible Back/Navigate-up control on every fresh frame, "
                "then falls back to hardware Back. Returns the final analyzed screen and always "
                "stops if the foreground leaves the starting package. A bare mapped "
                "known_screen name is accepted directly."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "predicate": {
                        "type": "string",
                        "description": (
                            "Bare mapped known_screen name, or ANDed text:/rid:/desc: terms."
                        ),
                    },
                    "back_id": {
                        "type": "integer",
                        "minimum": 0,
                        "description": (
                            "Fresh frame-local id for an unlabeled Back control; first step only."
                        ),
                    },
                    "back_selector": {
                        "type": "object",
                        "description": (
                            "Optional app-owned Back selector, re-resolved on every frame."
                        ),
                        "properties": {
                            "rid": {"type": "string"},
                            "text": {"type": "string"},
                            "desc": {"type": "string"},
                        },
                        "minProperties": 1,
                        "maxProperties": 1,
                        "additionalProperties": False,
                    },
                    "max_steps": {
                        "type": "integer",
                        "default": 4,
                        "minimum": 1,
                        "maximum": 12,
                    },
                    "step_timeout_ms": {
                        "type": "integer",
                        "default": 1200,
                        "minimum": 0,
                    },
                    "poll_ms": {"type": "integer", "default": 200, "minimum": 10},
                    "observe_fields": _OBSERVE_FIELDS_PROP,
                    "observe_meta": _OBSERVE_META_PROP,
                },
                "required": ["predicate"],
                "allOf": [{"not": {"required": ["back_id", "back_selector"]}}],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="wait",
            description="Wait for text to appear (for_) or for the UI to go idle.",
            inputSchema={
                "type": "object",
                "properties": {
                    "with_image": _WITH_IMAGE_PROP,
                    "for_": {"type": "string"},
                    "idle": {"type": "boolean", "default": False},
                    "timeout": {"type": "integer", "default": 5000},
                    "observe": _OBSERVE_PROP,
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="wait_changed",
            description="Block until the accessibility hierarchy fingerprint changes "
            "(any UI tree change). Host-polled stand-in for a11y event push.",
            inputSchema={
                "type": "object",
                "properties": {
                    "with_image": _WITH_IMAGE_PROP,
                    "timeout_ms": {"type": "integer", "default": 15000},
                    "interval_ms": {"type": "integer", "default": 150},
                    "observe": _OBSERVE_PROP,
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="screenshot",
            description="Save a screenshot; set annotate=true to overlay Set-of-Marks numbers.",
            inputSchema={
                "type": "object",
                "properties": {
                    "annotate": {"type": "boolean", "default": False},
                    "path": {"type": "string"},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="inspect",
            description="Return full attributes for one element id from the last analyze.",
            inputSchema={
                "type": "object",
                "properties": {"id": _ELEMENT_ID_PROP},
                "required": ["id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="long_press",
            description="Long-press a current element id or a fresh semantic selector (context menus).",
            inputSchema={
                "type": "object",
                "properties": {
                    "id": _ELEMENT_ID_PROP,
                    **{key: value for key, value in _SELECTOR_PROPS.items()
                       if key in {"rid", "text", "desc", "index"}},
                    "ms": {"type": "integer", "default": 600},
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "oneOf": [{"required": [key]} for key in ("id", "rid", "text", "desc")],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="back_gesture",
            description=(
                "Perform Android's left-edge back gesture without accepting coordinates."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="mic_inject",
            description=(
                "Inject a host U8/S16 PCM WAV into an Android Emulator microphone. An optional "
                "control defaults to push-to-talk hold, or can tap once to start and once to stop."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Host path to a PCM WAV."},
                    "id": {**_ELEMENT_ID_PROP, "minimum": 0, "minLength": 1},
                    **_SELECTOR_PROPS,
                    "control_mode": {
                        "type": "string",
                        "enum": ["hold", "toggle"],
                        "default": "hold",
                        "description": (
                            "hold = DOWN/audio/UP; toggle requires an initially-off target and "
                            "uses one non-retrying tap to start and one to stop."
                        ),
                    },
                    "pre_roll_ms": {"type": "integer", "minimum": 0, "default": 250},
                    "post_roll_ms": {"type": "integer", "minimum": 0, "default": 250},
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="mic_speak",
            description=(
                "On macOS, synthesize text with /usr/bin/say and inject it into an Android "
                "Emulator microphone; optionally hold one control or toggle it on then off."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "speech": {"type": "string", "minLength": 1},
                    "id": {**_ELEMENT_ID_PROP, "minimum": 0, "minLength": 1},
                    **_SELECTOR_PROPS,
                    "control_mode": {
                        "type": "string",
                        "enum": ["hold", "toggle"],
                        "default": "hold",
                        "description": (
                            "hold = DOWN/audio/UP; toggle requires an initially-off target and "
                            "uses one non-retrying tap to start and one to stop."
                        ),
                    },
                    "voice": {"type": "string", "description": "Installed macOS say voice."},
                    "rate": {"type": "integer", "minimum": 1},
                    "pre_roll_ms": {"type": "integer", "minimum": 0, "default": 250},
                    "post_roll_ms": {"type": "integer", "minimum": 0, "default": 250},
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["speech"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="scroll_to",
            description="Find text within panel id or on screen. page-down (default) "
            "looks later, page-up earlier. Legacy up/down follow the finger.",
            inputSchema={
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "id": _ELEMENT_ID_PROP,
                    "match": {"type": "string", "enum": match_enum, "default": "contains"},
                    "ignore_case": {"type": "boolean", "default": False},
                    "direction": {
                        "type": "string",
                        "enum": ["page-down", "page-up", "up", "down", "left", "right"],
                        "default": "up",
                    },
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["text"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="read_list",
            description="Read a long list's text from the accessibility tree (Mac apps): no OCR, no "
            "repeats, off-screen rows included. pages also scrolls that many screenfuls. Sends "
            "nothing but the scrolling.",
            inputSchema={
                "type": "object",
                "properties": {
                    "id": _ELEMENT_ID_PROP,
                    "direction": {
                        "type": "string",
                        "enum": ["page-up", "page-down"],
                        "default": "page-up",
                    },
                    "pages": {"type": "integer", "minimum": 0, "default": 0},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="wait_stable",
            description="Wait until the screen stops visually changing (perceptual hash; "
            "works on opaque/Compose/video screens) — for loading / image generation.",
            inputSchema={
                "type": "object",
                "properties": {
                    "with_image": _WITH_IMAGE_PROP,
                    "interval": {"type": "integer", "default": 200},
                    "settle": {"type": "integer", "default": 600},
                    "timeout": {"type": "integer", "default": 30000},
                    "observe": _OBSERVE_PROP,
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="goto",
            description="Drive to a remembered screen via the learned app map: replays "
            "the recorded steps of each route edge and verifies each hop. Risky deeplink, "
            "external, settings/data/lifecycle, and non-navigation effects are previewed and "
            "refused before execution unless allow_unsafe=true. plan=true previews without "
            "acting. assist=true lets the opt-in planner recover a "
            "divergence (needs planner.enabled). from_here=true resumes mid-edge when "
            "you already navigated part of the way.",
            inputSchema={
                "type": "object",
                "properties": {
                    "goal": {
                        "type": "string",
                        "description": "Screen name or fuzzy goal, e.g. 'settings'.",
                    },
                    "plan": {"type": "boolean", "default": False},
                    "max_steps": {"type": "integer", "default": 8},
                    "allow_destructive": {"type": "boolean", "default": False},
                    "allow_unsafe": {
                        "type": "boolean",
                        "default": False,
                        "description": "Permit disclosed non-navigation route effects after reviewing the preview.",
                    },
                    "assist": {"type": "boolean", "default": False},
                    "from_here": {
                        "type": "boolean",
                        "default": False,
                        "description": "Resume mid-edge from the first matching step on "
                        "the current screen.",
                    },
                },
                "required": ["goal"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="flow_run",
            description="Replay a saved, file-backed, or inline-YAML flow (whole journey — launch, taps, waits, "
            "asserts, cross-app auth) in one call; on divergence returns the failing "
            "step index + remaining steps, resumable via from_step. assist=true lets the "
            "opt-in planner clear a blocker and resume (needs planner.enabled). Optional "
            "artifacts_dir writes portable evidence and JUnit.",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "file": {"type": "string"},
                    "yaml": {"type": "string"},
                    "params": {
                        "type": "object",
                        "description": "${NAME} placeholder values.",
                        "additionalProperties": {"type": "string"},
                    },
                    "dry_run": {"type": "boolean", "default": False},
                    "from_step": {"type": "integer", "default": 0},
                    "allow_destructive": {"type": "boolean", "default": True},
                    "assist": {"type": "boolean", "default": False},
                    "artifacts_dir": {"type": "string"},
                    "evidence": {
                        "type": "string",
                        "enum": ["none", "failures", "all"],
                        "default": "failures",
                    },
                    "junit": {"type": "boolean", "default": False},
                },
                "oneOf": [
                    {"required": ["name"]},
                    {"required": ["file"]},
                    {"required": ["yaml"]},
                ],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="navigate",
            description="Drive to a natural-language goal with the opt-in planner LLM "
            "(needs planner.enabled), recording the path so a later goto replays it for "
            "free. until=<text> stops deterministically; save_flow saves the path.",
            inputSchema={
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "e.g. 'open the image generator'."},
                    "until": {"type": "string"},
                    "max_steps": {"type": "integer", "default": 12},
                    "allow_destructive": {"type": "boolean", "default": False},
                    "save_flow": {"type": "string"},
                },
                "required": ["goal"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="list_devices",
            description="List attached devices (serial, model, android version, state).",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="teardown_status",
            description="List pending undos and blocked ledger files without connecting to a target.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="teardown_run",
            description="Replay safe pending undos; force bypasses leases, never boot/configuration proof.",
            inputSchema={
                "type": "object",
                "properties": {
                    "target_id": {"type": "string"},
                    "force": {"type": "boolean", "default": False},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="teardown_discard",
            description=(
                "Explicitly abandon named stale undos on an unleased target. Archives evidence "
                "but does not connect to or restore the device. Requires human authorization."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "target_id": {"type": "string", "minLength": 1},
                    "keys": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "minItems": 1,
                    },
                    "reason": {"type": "string", "minLength": 1},
                    "confirmed": {"type": "boolean", "default": False},
                },
                "required": ["target_id", "keys", "reason", "confirmed"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="virtual_target_list",
            description="List reusable virtual-target definitions for the selected platform.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="virtual_target_status",
            description="Show configured, running, and AuA-owned virtual targets.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="virtual_target_start",
            description="Start one selected-platform virtual target without opening a session.",
            inputSchema={
                "type": "object",
                "properties": {
                    "definition_id": {"type": "string"},
                    "headless": {"type": "boolean", "default": True},
                    "audio": {"type": "boolean", "default": False},
                    "animations": {"type": "boolean", "default": False},
                    "wait": {"type": "number", "minimum": 0, "default": 120},
                    "owner": {"type": "string"},
                    "parallel": {"type": "boolean", "default": False},
                    "options": {
                        "type": "object",
                        "description": "Opaque options validated by the selected adapter.",
                    },
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="virtual_target_provision",
            description="Select and start a compatible virtual target as one Engine operation.",
            inputSchema={
                "type": "object",
                "properties": {
                    "definition_id": {"type": "string"},
                    "needs": {"type": "array", "items": {"type": "string"}},
                    "headless": {"type": "boolean", "default": True},
                    "audio": {"type": "boolean", "default": False},
                    "animations": {"type": "boolean", "default": False},
                    "wait": {"type": "number", "minimum": 0, "default": 120},
                    "owner": {"type": "string"},
                    "parallel": {"type": "boolean", "default": True},
                    "options": {
                        "type": "object",
                        "description": "Opaque options validated by the selected adapter.",
                    },
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="virtual_target_create",
            description="Create or idempotently reuse a selected-platform target definition.",
            inputSchema={
                "type": "object",
                "properties": {
                    "definition_id": {"type": "string", "minLength": 1},
                    "replace": {"type": "boolean", "default": False},
                    "confirmed": {
                        "type": "boolean",
                        "default": False,
                        "description": "Required when replace=true because saved data may be lost.",
                    },
                    "options": {
                        "type": "object",
                        "description": (
                            "Adapter-owned. Android: profile 'proxy' (small, rootable; the "
                            "default) or 'medium-phone' (rootable 1080-wide phone, for "
                            "evidence), api, accept_licenses."
                        ),
                    },
                },
                "required": ["definition_id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="virtual_target_delete",
            description="Delete a stopped virtual-target definition after confirmation.",
            inputSchema={
                "type": "object",
                "properties": {
                    "definition_id": {"type": "string", "minLength": 1},
                    "confirmed": {"type": "boolean", "default": False},
                    "options": {"type": "object"},
                },
                "required": ["definition_id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="virtual_target_stop",
            description="Stop selected virtual targets while preserving foreign live leases.",
            inputSchema={
                "type": "object",
                "properties": {
                    "target_id": {"type": "string"},
                    "definition_id": {"type": "string"},
                    "owner": {"type": "string"},
                    "mine": {"type": "boolean", "default": False},
                    "all": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="virtual_target_reclaim",
            description="Re-arm retirement supervision for AuA-owned orphan instances.",
            inputSchema={
                "type": "object",
                "properties": {
                    "idle_stop": {"type": "number", "minimum": 0},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="emulator_list",
            description="List configured Android Virtual Devices (AVD names, Play Store vs rootable).",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="host_status",
            description="This machine's free memory and disk, its limits (set by the machine "
            "owner) and the queue of agents waiting to boot an emulator or simulator. "
            "Check it before starting work on a shared machine.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="emulator_status",
            description="SDK/AVD tooling + running emulator serials + what aua started "
            "(owner/port for parallel agents).",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="emulator_start",
            description="Boot an AVD headless (default) for unattended verify. "
            "Use parallel=true when multiple agents share a host (unique port + read-only + owner). "
            "Automatically clears a confirmed unowned proxy black hole inherited from the AVD; "
            "reachable foreign and AuA-owned proxies are preserved. "
            "This provisions an AVD but does not open a goal session; agents should call "
            "session_start for automatic selection/provisioning/leasing. Ordinary device tools follow the "
            "owner's one automatic sticky lease and do not repeat a serial. "
            "REQUIRED: call emulator_stop when done (or stop_mine) — orphaned AVDs burn CPU. "
            "Idle auto-stop is only a safety net.",
            inputSchema={
                "type": "object",
                "properties": {
                    "avd": {"type": "string", "description": "AVD name (omit if only one exists)."},
                    "headless": {"type": "boolean", "default": True},
                    "audio": {
                        "type": "boolean",
                        "default": False,
                        "description": "Keep host audio enabled for emulator microphone injection.",
                    },
                    "parallel": {
                        "type": "boolean",
                        "default": False,
                        "description": "Safe multi-agent boot: free -port, -read-only, owner tag.",
                    },
                    "owner": {
                        "type": "string",
                        "description": "Owner tag for scoped stop (default $AUA_OWNER or auto).",
                    },
                    "port": {
                        "type": "integer",
                        "description": "Even console port 5554–5682 (auto with parallel).",
                    },
                    "read_only": {"type": "boolean"},
                    "gpu": {"type": "string"},
                    "idle_stop": {
                        "type": "integer",
                        "default": 900,
                        "description": "Auto-stop after N seconds idle (0=never). Headless only.",
                    },
                    "wait": {"type": "integer", "default": 120},
                    "animations": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="emulator_stop",
            description="Stop emulator(s) aua started. ALWAYS call before ending a session that "
            "booted an AVD. Prefer serial= for parallel agents; mine=true stops aua-started "
            "(scoped by owner / $AUA_OWNER when set).",
            inputSchema={
                "type": "object",
                "properties": {
                    "serial": {"type": "string", "description": "Kill this emulator serial only."},
                    "avd": {"type": "string"},
                    "owner": {"type": "string", "description": "Stop only this owner's instances."},
                    "mine": {
                        "type": "boolean",
                        "default": False,
                        "description": "Stop aua-started records (filter by owner if set).",
                    },
                    "all": {
                        "type": "boolean",
                        "default": False,
                        "description": "Kill EVERY running emulator (dangerous).",
                    },
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="double_tap",
            description="Double-tap the element with the given id.",
            inputSchema={
                "type": "object",
                "properties": {
                    "id": _ELEMENT_ID_PROP,
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="clear",
            description="Focus an element and clear its text field.",
            inputSchema={
                "type": "object",
                "properties": {
                    "id": _ELEMENT_ID_PROP,
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="scroll",
            description="Scroll page-down for later items or page-up for earlier. Pass id "
            "to target a nested panel. Legacy up/down/left/right follow the finger.",
            inputSchema={
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "enum": ["page-down", "page-up", "up", "down", "left", "right"],
                    },
                    "id": _ELEMENT_ID_PROP,
                    "percent": {"type": "integer", "default": 70},
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["direction"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="expect",
            description="Assert something about the screen (exists/absent/text/state). "
            "ok=false means the assertion failed.",
            inputSchema={
                "type": "object",
                "properties": {
                    "rid": {"type": "string"},
                    "text": {"type": "string"},
                    "desc": {"type": "string"},
                    "exists": {"type": "boolean", "default": False},
                    "absent": {"type": "boolean", "default": False},
                    "text_is": {"type": "string"},
                    "text_contains": {"type": "string"},
                    "checked": {"type": "boolean"},
                    "enabled": {"type": "boolean"},
                    "selected": {"type": "boolean"},
                    "focused": {"type": "boolean"},
                    "count": {"type": "integer", "minimum": 0},
                    "within": _RELATION_SELECTOR_PROP,
                    "same_parent_as": _RELATION_SELECTOR_PROP,
                    "contains_all": {
                        "type": "array",
                        "items": _RELATION_SELECTOR_PROP,
                        "minItems": 1,
                    },
                    "index": {"type": "integer", "minimum": 0},
                    "first": {"type": "boolean", "default": False},
                    "timeout_ms": {"type": "integer", "default": 0},
                    "poll_ms": {"type": "integer", "default": 250},
                    "observe": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="hide_keyboard",
            description="Dismiss the soft keyboard (prefer over key back when the IME is up).",
            inputSchema={
                "type": "object",
                "properties": {
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="open_link",
            description="Open a deeplink URI. Pass package/prefer to skip the system "
            "'Open with…' chooser. On a Mac, go to an app by loose name, a file or folder path, "
            "a web address or settings:NAME, without taking the front.",
            inputSchema={
                "type": "object",
                "properties": {
                    "uri": {"type": "string"},
                    "package": {
                        "type": "string",
                        "description": "Target package — pins the VIEW intent.",
                    },
                    "prefer": {
                        "type": "string",
                        "description": "If a chooser appears, auto-pick this package/label.",
                    },
                    "pin_package": {
                        "type": "boolean",
                        "default": True,
                        "description": "Pin to foreground/package (false = allow chooser).",
                    },
                    "profile": {
                        "type": "string",
                        "description": "On a Mac: open a web address in a new window of this "
                        "browser profile, or a file in this app, by loose name.",
                    },
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["uri"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="clipboard_set",
            description="Set the device clipboard to the given text.",
            inputSchema={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="clipboard_get",
            description="Read the device clipboard.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="paste",
            description="Paste the clipboard into the focused field.",
            inputSchema={
                "type": "object",
                "properties": {
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="copy_text",
            description="Copy an element's text/content-desc to the clipboard "
            "(by id or rid/text/desc selector).",
            inputSchema={
                "type": "object",
                "properties": {
                    "id": _ELEMENT_ID_PROP,
                    **_SELECTOR_PROPS,
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="erase",
            description="Erase text in a field: focus (optional id) then delete chars "
            "or clear all.",
            inputSchema={
                "type": "object",
                "properties": {
                    "id": _ELEMENT_ID_PROP,
                    "chars": {
                        "type": "integer",
                        "description": "Delete this many characters; omit to clear all.",
                    },
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                    **_SELECTOR_PROPS,
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="location_set",
            description="Set GPS mock location (lat, lon).",
            inputSchema={
                "type": "object",
                "properties": {
                    "lat": {"type": "number"},
                    "lon": {"type": "number"},
                },
                "required": ["lat", "lon"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="orientation_set",
            description="Set screen orientation (portrait|landscape|…).",
            inputSchema={
                "type": "object",
                "properties": {"mode": {"type": "string"}},
                "required": ["mode"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="orientation_get",
            description="Get the current screen orientation.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="airplane_set",
            description="Enable or disable airplane mode.",
            inputSchema={
                "type": "object",
                "properties": {"enabled": {"type": "boolean"}},
                "required": ["enabled"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="airplane_toggle",
            description="Toggle airplane mode.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="network_status",
            description=(
                "Read and verify airplane, Wi-Fi, mobile-data, and active default-network state."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "verify": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "Accepted for CLI/MCP command-family parity; status always reads "
                            "back the current Android state."
                        ),
                    }
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="network_offline",
            description=(
                "Save current network controls, disable transports, and verify the device "
                "has no active default network. Always pair with network_restore."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "verify": {"type": "boolean", "default": True},
                    "timeout_ms": {"type": "integer", "minimum": 0, "default": 10000},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="network_restore",
            description="Restore and verify the network controls saved by network_offline.",
            inputSchema={
                "type": "object",
                "properties": {"timeout_ms": {"type": "integer", "minimum": 0, "default": 15000}},
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="network_profile_list",
            description="List reversible Wi-Fi, cellular, slow, and lossy profiles.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="network_profile_status",
            description="Read the active network profile and verify its current evidence.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="network_profile_apply",
            description=(
                "Apply one reversible profile: wifi-only, cellular-only, slow, or lossy. "
                "Restore the active profile before applying another."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "profile": {
                        "type": "string",
                        "enum": ["wifi-only", "cellular-only", "slow", "lossy"],
                    },
                    "loss_percent": {
                        "type": "number",
                        "minimum": 0.1,
                        "maximum": 100,
                        "default": 10,
                    },
                    "timeout_ms": {"type": "integer", "minimum": 0, "default": 15000},
                },
                "required": ["profile"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="network_profile_restore",
            description="Restore and verify conditions saved before the active profile.",
            inputSchema={
                "type": "object",
                "properties": {"timeout_ms": {"type": "integer", "minimum": 0, "default": 20000}},
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="media_add",
            description="Push a local media file onto the device (DCIM/Camera by default).",
            inputSchema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="screen_record_start",
            description=(
                "Start native screen video. Android rotates original MP4 segments for up to "
                "30 minutes; rotation is not guaranteed gapless. Startup success does not prove "
                "continuous coverage. For HTTP traffic use mock_record."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Rarely needed: a name or folder on the device, not a file on this "
                            "machine. Give the file to keep to screen_record_stop."
                        ),
                    },
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="screen_record_stop",
            description=(
                "Stop native video and save a playable MP4 at PATH (also returned in detail). "
                "Android retains PATH.segments/ and PATH.recording.json; multiple segments require host ffmpeg. "
                "Inspect lifecycle, gaps and duration_check; failed coverage returns ok=false. "
                "Native within-segment timing is preserved; joined media omits gaps. Coverage is unverified; "
                "no missing footage is synthesized. Encoder failure salvages finalized segments with "
                "failed coverage; partial originals and pending cleanup are reported. No playable segments "
                "is an error with retained diagnostics. Export failures retain remote evidence for retry."
            ),
            inputSchema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        # Compatibility aliases for clients generated before the clearer screen_* names. Keep
        # them explicit and unmistakable; removing MCP tools breaks cached agent tool calls.
        types.Tool(
            name="record_start",
            description=(
                "Deprecated alias for screen_record_start. Starts MP4 SCREEN VIDEO, never HTTP "
                "traffic; use mock_record for traffic."
            ),
            inputSchema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="record_stop",
            description="Deprecated alias for screen_record_stop; saves playable MP4 at PATH, with original segments and unverified coverage sidecar on Android.",
            inputSchema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="capture_status",
            description="Status of this persistent server's rolling capture buffer.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="capture_last",
            description="Return recent capture frames + cheap local diff summary.",
            inputSchema={
                "type": "object",
                "properties": {
                    "seconds": {"type": "number"},
                    "since": {
                        "type": "string",
                        "description": "Use 'last-action' for frames since the last tap/input.",
                    },
                    "region": {
                        "type": "string",
                        "description": "Filter diff to a 3×3 cell (center, upper, left, …).",
                    },
                    "where_rid": {
                        "type": "string",
                        "description": "Infer region from a resource-id's last-known center.",
                    },
                    "evidence_ref": {
                        "type": "string",
                        "description": "Exact capture_evidence.ref from an action/job; excludes seconds/since.",
                    },
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="capture_export",
            description="Export recent capture frames to a GIF (or MP4 with imageio).",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "seconds": {"type": "number"},
                    "since": {"type": "string"},
                    "format": {"type": "string", "description": "gif|mp4"},
                    "fps": {"type": "number"},
                    "evidence_ref": {
                        "type": "string",
                        "description": "Reuse exact action/job frame window, including a previous sheet's window.",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="capture_sheet",
            description=(
                "Export an evenly sampled PNG contact sheet with relative timestamps; "
                "does not require ffmpeg."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "seconds": {"type": "number"},
                    "since": {
                        "type": "string",
                        "description": "Use 'last-action' for post-action frames.",
                    },
                    "max_frames": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 24,
                        "default": 6,
                    },
                    "columns": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 8,
                        "default": 3,
                    },
                    "timestamps": {"type": "boolean", "default": True},
                    "evidence_ref": {
                        "type": "string",
                        "description": "Exact capture_evidence.ref; the first read/export fixes the frame list.",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="capture_explain",
            description="Narrate recent capture (local summary; optional LLM).",
            inputSchema={
                "type": "object",
                "properties": {
                    "seconds": {"type": "number"},
                    "since": {"type": "string"},
                    "llm": {"type": "boolean"},
                    "evidence_ref": {
                        "type": "string",
                        "description": "Exact capture_evidence.ref from an action/job; excludes seconds/since.",
                    },
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="clock_set",
            description="Set the device clock to a Unix timestamp in milliseconds.",
            inputSchema={
                "type": "object",
                "properties": {
                    "ms": {"type": "integer", "description": "Unix timestamp in milliseconds."},
                },
                "required": ["ms"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="dev_profile",
            description="Apply developer-option profile: ac (anim off + crashes on) or default.",
            inputSchema={
                "type": "object",
                "properties": {"name": {"type": "string", "enum": ["ac", "default"]}},
                "required": ["name"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="a11y_scroll",
            description="Accessibility scroll on an element (forward or backward).",
            inputSchema={
                "type": "object",
                "properties": {
                    "id": _ELEMENT_ID_PROP,
                    "rid": _RESOURCE_ID_PROP,
                    "text": {"type": "string"},
                    "direction": {"type": "string", "enum": ["forward", "backward"]},
                    "observe": {"type": "boolean", "default": True},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="flags_apply",
            description=(
                "Apply feature flags from a YAML file, or the flags given inline with package, "
                "via the package's configured deeplink template, verify them against the app's "
                "shared_prefs, and restart the app (flags read at cold start need the restart)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "flags": {
                        "type": "object",
                        "additionalProperties": {"type": ["string", "number", "boolean"]},
                        "description": "Flags to set, key to value, instead of a YAML file.",
                    },
                    "package": {"type": "string"},
                    "restart": {"type": "boolean", "default": True},
                    "verify": {"type": "boolean", "default": True},
                    "observe": _OBSERVE_PROP,
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="map_audit",
            description="Audit a learned map and persist source/runtime research tasks for "
            "poor names, variants/states, contexts, and untrusted routes.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "context": {"type": "string"},
                },
                "required": ["package"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="reconcile_plan",
            description="Create canonical research tasks for an external agent. AuA does "
            "not spawn the agent.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "context": {"type": "string"},
                },
                "required": ["package"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="reconcile_submit",
            description="Submit a structured external-agent report. verdict=apply is "
            "validated, committed atomically, and given a rollback id.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "report": {"type": "object", "additionalProperties": True},
                },
                "required": ["package", "report"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="reconcile_status",
            description="List research tasks, queued reports, and correction events.",
            inputSchema={
                "type": "object",
                "properties": {"package": {"type": "string"}},
                "required": ["package"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="reconcile_apply",
            description="Apply a queued review report by task id.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "task_id": {"type": "string"},
                },
                "required": ["package", "task_id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="reconcile_rollback",
            description="Restore the transaction snapshot for a correction event.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "rollback_id": {"type": "string"},
                },
                "required": ["package", "rollback_id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="knowledge_list",
            description=(
                "List provenance-bearing app knowledge. With query, return only accepted "
                "facts whose aliases, name or text match that goal phrasing, best first."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "status": {"type": "string"},
                    "query": {"type": "string"},
                },
                "required": ["package"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="knowledge_add",
            description="Save feedback or source/runtime research for future agents.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "kind": {"type": "string"},
                    "text": {"type": "string"},
                    "name": {"type": "string"},
                    "aliases": {"type": "array", "items": {"type": "string"}},
                    "context": {"type": "string"},
                    "source": {"type": "string"},
                    "agent": {"type": "string"},
                    "session": {"type": "string"},
                    "evidence": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["package", "text"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="prepare_start",
            description=(
                "Before testing an unfamiliar claim: get the short list of things AuA cannot work "
                "out for itself (build, sign-in, what the pre-condition is in code, how to reach "
                "it, UI-only or end-to-end, and what must be on screen). Questions the app map "
                "already answers are not asked."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "goal": {"type": "string"},
                    "context": {"type": "string"},
                },
                "required": ["package", "goal"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="prepare_answer",
            description=(
                "Answer prepare_start's questions. When none are left this writes the contract, "
                "saves the scenario, and returns the run command plus the translation of every "
                "answer into an assertion - check it before running."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "prepare_id": {"type": "string"},
                    "answers": {"type": "object", "additionalProperties": {"type": "string"}},
                    "artifacts_dir": {"type": "string"},
                    "remember": {"type": "boolean"},
                    "agent": {"type": "string"},
                },
                "required": ["package", "prepare_id", "answers"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="prepare_run",
            description=(
                "Run a prepared scenario end to end and return the verdict with every screenshot, "
                "video and report it produced. AuA drives the device itself when a controller "
                "model is configured; otherwise the exact commands to drive it come back instead. "
                "The result always says which, and which files a person must read before the "
                "bundle is shared."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "scenario": {"type": "string"},
                    "output": {"type": "string"},
                    "timeout_s": {"type": "number"},
                },
                "required": ["package", "scenario"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="prepare_show",
            description="Show one interview without changing it.",
            inputSchema={
                "type": "object",
                "properties": {"package": {"type": "string"}, "prepare_id": {"type": "string"}},
                "required": ["package", "prepare_id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="prepare_discard",
            description=(
                "Drop an unfinished preparation interview. Saved scenarios are untouched; "
                "returns whether an in-progress interview was removed."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "prepare_id": {"type": "string"},
                },
                "required": ["package", "prepare_id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="prepare_list",
            description="Interviews in flight and scenarios already prepared for this app.",
            inputSchema={
                "type": "object",
                "properties": {"package": {"type": "string"}},
                "required": ["package"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="knowledge_stale",
            description="Mark one knowledge item stale while retaining its evidence.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "id": {"type": "string"},
                },
                "required": ["package", "id"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="proxy_start",
            description="Start headless mitmproxy + device http_proxy (needs [proxy] extra).",
            inputSchema={
                "type": "object",
                "properties": {
                    "port": {
                        "type": "integer",
                        "default": 0,
                        "description": "mitmdump listen port; 0 = free random high port.",
                    }
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="proxy_stop",
            description="Stop mitmproxy and clear the device HTTP proxy.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="proxy_status",
            description=(
                "Is interception ACTUALLY working end to end? Returns state="
                "unproxied|healthy|degraded|foreign|blackholed plus owned/intercepting. "
                "Diagnoses a device pointed at a proxy no aua owns — including the black-hole "
                "state where every app request fails with ConnectException."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "heal": {
                        "type": "boolean",
                        "default": True,
                        "description": (
                            "Re-establish a dropped adb reverse tunnel when the process and "
                            "device setting already check out. Never heals a proxy this "
                            "session cannot prove is its own."
                        ),
                    }
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="mock_replay",
            description="Load a YAML cassette as live HTTP mock rules.",
            inputSchema={
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
                "additionalProperties": False,
            },
        ),
        # Without these two, MCP could only *consume* the mock surface: start the proxy and
        # replay a cassette somebody else authored with the CLI. Recording and ad-hoc stubbing
        # are how a cassette comes to exist, so an MCP-only agent could never begin.
        types.Tool(
            name="mock_record",
            description=(
                "Record live HTTP traffic into a named YAML cassette (start|stop). Records "
                "requests/responses through the proxy, not screen video — for video use "
                "screen_record_start. Requires proxy_start first."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["start", "stop"],
                        "description": "Begin or end the recording window.",
                    },
                    "name": {
                        "type": "string",
                        "description": "Cassette name; required for start.",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="mock_list",
            description="List the armed HTTP mock rules, with their ids and how often each fired.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="mock_clear",
            description="Remove one HTTP mock rule by id, or every rule when no id is given.",
            inputSchema={
                "type": "object",
                "properties": {"rule_id": {"type": "string", "description": "From mock_list."}},
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="mock_map",
            description=(
                "Arm one ad-hoc HTTP mock rule: answer METHOD PATH with a fixed status and body. "
                "Appends to the live rules the proxy already reloads, so no restart is needed."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "method": {
                        "type": "string",
                        "description": "HTTP method, for example GET or POST.",
                    },
                    "path": {
                        "type": "string",
                        "description": "Request path to match, for example /v1/hub.",
                    },
                    "status": {
                        "type": "integer",
                        "default": 200,
                        "description": "Status code to answer with.",
                    },
                    "body": {
                        "type": "string",
                        "description": "Response body to answer with.",
                    },
                },
                "required": ["method", "path"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="mock_rewrite",
            description=(
                "Arm one HTTP rule that lets the request REACH the server and then patches "
                "the real response — status, headers, or individual JSON fields. Use this "
                "instead of mock_map to reproduce a server-side condition (a 429, a missing "
                "field) on real data. A rule with no host and a catch-all path is refused: "
                "it would also intercept the platform's connectivity probes and the device "
                "would look offline."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "method": {
                        "type": "string",
                        "description": "HTTP method, for example GET or POST. `*` matches any.",
                    },
                    "path": {
                        "type": "string",
                        "description": "Request path to match, for example /v1/hub.",
                    },
                    "host": {
                        "type": "string",
                        "description": "Restrict the rule to one host.",
                    },
                    "status": {
                        "type": "integer",
                        "description": "Replace the response status code.",
                    },
                    "headers": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                        "description": "Response headers to set.",
                    },
                    "body": {
                        "type": "string",
                        "description": "Replace the whole response body.",
                    },
                    "set_json": {
                        "type": "object",
                        "description": (
                            "JSON fields to set, keyed by path: `items[0].title` or "
                            "`items.0.title`, values as-is."
                        ),
                    },
                    "delete_json": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "JSON field paths to delete.",
                    },
                    "times": {
                        "type": "integer",
                        "default": 0,
                        "description": "Fire at most N times; 0 means every time.",
                    },
                },
                "required": ["method", "path"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="app",
            description="Inspect or control the foreground app "
            "(foreground|stop|kill|clear|grant|uninstall|current). Use app_launch_and_analyze to launch. "
            "Uninstall removes the app and all its data; requires confirmed=true.",
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string"},
                    "package": {"type": "string"},
                    "activity": {"type": "string"},
                    "clear_state": {"type": "boolean", "default": False},
                    "confirmed": {"type": "boolean", "default": False},
                    "arguments": _LAUNCH_ARGUMENTS_PROP,
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="app_launch_and_analyze",
            description="Launch an app and return the analyzed resulting screen in `observation`; "
            "use its fresh ids directly and do not call analyze_screen next.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "activity": {"type": "string"},
                    "clear_state": {"type": "boolean", "default": False},
                    "confirmed": {
                        "type": "boolean",
                        "default": False,
                        "description": "Required when clear_state=true because it wipes app data.",
                    },
                    "arguments": _LAUNCH_ARGUMENTS_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                    **_UNTIL_PROPS,
                },
                "required": ["package"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="menu",
            description="Run one Mac menu-bar command such as 'File > Export…'. Case and dots do "
            "not matter, and one unique name is enough. Needs no focus when the app allows it.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1},
                    "allow_destructive": {
                        "type": "boolean", "default": False,
                        "description": "Permit quitting, deleting, sending or paying.",
                    },
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="do",
            description="Do several steps in one call and get the last screen. Steps are plain "
            "words: open X, tap X, double-click X, right-click X, hold X, type TEXT into FIELD, clear FIELD, key K, back, "
            "menu A > B, window T, wait X, wait gone X, see X, scroll up|down|top|bottom, "
            "scroll to X, turn on|off X, pick CHOICE in X, set X to VALUE. Stops at the first step that fails and names what is left.",
            inputSchema={
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array", "minItems": 1, "maxItems": 25,
                        "items": {"type": "string", "minLength": 1},
                    },
                    "allow_destructive": {
                        "type": "boolean", "default": False,
                        "description": "Permit steps that delete, send, pay or quit.",
                    },
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["steps"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="menu_find",
            description="Search the current Mac app's menu commands by loose name. Returns paths "
            "and keys, and runs nothing.",
            inputSchema={
                "type": "object",
                "properties": {"words": {"type": "string"}},
                "required": ["words"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="app_list",
            description="List running Mac apps with window titles. With query, find running and "
            "installed apps by loose name.",
            inputSchema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="app_window",
            description="Work in the Mac window whose title matches, whichever app owns it, "
            "without taking the front.",
            inputSchema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "minLength": 1},
                    "observe": _OBSERVE_PROP,
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["title"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="app_status",
            description="Read package presence and version from AuA's leased target. This is "
            "read-only; the result includes the exact selected serial.",
            inputSchema={
                "type": "object",
                "properties": {"package": {"type": "string", "minLength": 1}},
                "required": ["package"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="shell_read_only",
            description="Run one bounded read-only diagnostic command on AuA's leased target. "
            "Every argv item is quoted before Android's remote shell parses it; unknown or "
            "mutating verbs are refused, and each output stream is capped at 256 KiB.",
            inputSchema={
                "type": "object",
                "properties": {
                    "argv": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "description": "Command argv, for example ['pm', 'path', 'com.example.app'].",
                    },
                    "timeout_ms": {
                        "type": "integer",
                        "default": 30000,
                        "minimum": 100,
                        "maximum": 120000,
                    },
                },
                "required": ["argv"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="install_app",
            description="Install an app bundle (.apk) on the device instead of shelling out to "
            "`adb install`. Idempotent: the same build already there is left alone, and a rebuild "
            "with the same version is installed. With launch=true it also opens the app and returns the resulting screen in "
            "`observation` — use its fresh ids and do not call analyze_screen next.",
            inputSchema={
                "type": "object",
                "properties": {
                    "bundle": {
                        "type": "string",
                        "description": "Host path to the .apk to install.",
                    },
                    "package": {
                        "type": "string",
                        "description": "Optional assertion: fail if the bundle declares another "
                        "package id.",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["if-needed", "reinstall", "fresh"],
                        "default": "if-needed",
                        "description": "Differs only when the app is already installed. "
                        "if-needed: skip unless the version or the build differs. reinstall: push anyway, "
                        "keeping app data. fresh: uninstall first (wipes data; the only mode that "
                        "survives a signing-key change).",
                    },
                    "confirmed": {
                        "type": "boolean",
                        "default": False,
                        "description": "Required when mode=fresh because it wipes app data.",
                    },
                    "grant_permissions": {
                        "type": "boolean",
                        "default": False,
                        "description": "Pre-grant runtime permissions. Off by default: it skips "
                        "the permission dialog a scenario may be there to verify.",
                    },
                    "launch": {"type": "boolean", "default": False},
                    "activity": {"type": "string"},
                    "timeout_ms": {"type": "integer", "default": 300000, "minimum": 1000},
                    "with_image": _WITH_IMAGE_PROP,
                },
                "required": ["bundle"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="helper_status",
            description=(
                "Report whether the selected platform's optional on-device helper is "
                "installed, enabled, bound, and ready."
            ),
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="helper_install",
            description="Explicitly install the selected platform's optional device helper.",
            inputSchema={
                "type": "object",
                "properties": {
                    "reinstall": {"type": "boolean", "default": False},
                    "force": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="helper_enable",
            description=(
                "Enable the optional device helper through the shared Engine path, with "
                "write-ahead restoration of device state."
            ),
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="helper_model_run",
            description=(
                "After one platform-neutral helper handoff, run DeepSeek V4.1 Flash's complete "
                "observe/act/verify loop on the target. The server reads the provider key from "
                "its environment; credentials are never accepted as tool arguments."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "minLength": 1},
                    "checks": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string", "minLength": 1},
                                "kind": {
                                    "type": "string",
                                    "enum": [
                                        "first_visible", "ever_visible", "final_visible",
                                        "final_absent", "never_visible",
                                    ],
                                },
                                "selector": {
                                    "type": "string", "enum": ["rid", "text", "desc", "package"]
                                },
                                "value": {"type": "string", "minLength": 1},
                            },
                            "required": ["id", "kind", "selector", "value"],
                            "additionalProperties": False,
                        },
                    },
                    "max_steps": {"type": "integer", "minimum": 1, "maximum": 32, "default": 16},
                    "time_limit_s": {
                        "type": "number", "minimum": 10, "maximum": 600, "default": 180
                    },
                    "cost_limit_usd": {
                        "type": "number", "exclusiveMinimum": 0, "maximum": 1, "default": 0.05
                    },
                    "api_key_env": {"type": "string", "default": "OPEN_ROUTER_API_KEY"},
                },
                "required": ["goal", "checks"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="helper_disable",
            description="Disable the optional device helper and restore its saved setup state.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="helper_remove",
            description="Disable and explicitly uninstall the optional device helper.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="database_list",
            description="List a debuggable package's private SQLite databases and WAL/SHM sizes.",
            inputSchema={
                "type": "object",
                "properties": {"package": {"type": "string"}},
                "required": ["package"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="database_schema",
            description="Return tables/views, columns, indexes, foreign keys, and CREATE SQL.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "database": {"type": "string"},
                    "table": {"type": "string"},
                    "restart": {"type": "boolean", "default": True},
                },
                "required": ["package", "database"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="database_query",
            description=(
                "Run one read-only SQLite statement against a private-database snapshot and "
                "return columns plus JSON rows. By default this keeps the app running and "
                "preserves navigation/UI state. Pass `live: false` only when a transactionally "
                "coherent snapshot is required; that force-stops the app and the result's "
                "`warning` says the previous UI state is gone."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "database": {"type": "string"},
                    "sql": {"type": "string"},
                    "parameters": _DATABASE_PARAMS_PROP,
                    "limit": {"type": "integer", "default": 100, "minimum": 1, "maximum": 1000},
                    "timeout_ms": {"type": "integer", "default": 5000, "minimum": 1},
                    "restart": {"type": "boolean", "default": True},
                    "live": {
                        "type": "boolean",
                        "default": True,
                        "description": "Keep the app running and preserve UI state (default). "
                        "Set false for a coherent stop-first snapshot. Ignores `restart` when "
                        "true.",
                    },
                },
                "required": ["package", "database", "sql"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="database_execute",
            description=(
                "Execute confirmed INSERT/UPDATE/DELETE/REPLACE/WITH statements. Stops the "
                "app, creates a restore point, validates integrity/foreign keys, replaces the "
                "database without stale sidecars, and relaunches by default."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "database": {"type": "string"},
                    "sql": {"type": "string"},
                    "parameters": _DATABASE_PARAMS_PROP,
                    "timeout_ms": {"type": "integer", "default": 5000, "minimum": 1},
                    "restart": {"type": "boolean", "default": True},
                    "confirmed": {
                        "type": "boolean",
                        "description": "Must be true after reviewing the data mutation.",
                    },
                },
                "required": ["package", "database", "sql", "confirmed"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="database_backup",
            description="Create a private host restore point with the database and sidecars.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "database": {"type": "string"},
                    "restart": {"type": "boolean", "default": True},
                },
                "required": ["package", "database"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="database_backups",
            description="List restore points scoped to this device, package, and database.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "database": {"type": "string"},
                },
                "required": ["package", "database"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="database_restore",
            description=(
                "Restore a confirmed database backup after preserving the current state as a "
                "new safety backup."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "database": {"type": "string"},
                    "backup_id": {"type": "string"},
                    "restart": {"type": "boolean", "default": True},
                    "confirmed": {
                        "type": "boolean",
                        "description": "Must be true after reviewing the restore point id.",
                    },
                },
                "required": ["package", "database", "backup_id", "confirmed"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="datastore_list",
            description=(
                "List a debuggable package's Jetpack DataStore preference files. These hold "
                "theme, onboarding and similar app state; feature flags live in shared_prefs."
            ),
            inputSchema={
                "type": "object",
                "properties": {"package": {"type": "string"}},
                "required": ["package"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="datastore_get",
            description=(
                "Read one DataStore file as typed key/value pairs. Does not stop the app, so "
                "the caller keeps its navigation state."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "datastore": {"type": "string"},
                    "keys": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["package", "datastore"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="datastore_set",
            description=(
                "Merge typed values into one DataStore file: force-stops the app (a running "
                "app never re-reads the file), takes a restore point, writes, and relaunches by "
                "default. Keys not named are preserved. The app is back at its cold-start "
                "screen afterwards, so re-navigate."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "datastore": {"type": "string"},
                    "values": {
                        "type": "object",
                        "description": (
                            "Keyed by preference name. Either a bare JSON value, or "
                            '{"type": "bool|int|long|float|double|string|string_set", '
                            '"value": ...} when the stored type must be pinned.'
                        ),
                    },
                    "restart": {"type": "boolean", "default": True},
                    "confirmed": {
                        "type": "boolean",
                        "description": "Must be true after reviewing the values to write.",
                    },
                },
                "required": ["package", "datastore", "values", "confirmed"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="datastore_backup",
            description="Copy one DataStore file to a private host restore point.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "datastore": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["package", "datastore"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="datastore_backups",
            description="List restore points scoped to this device, package, and datastore.",
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "datastore": {"type": "string"},
                },
                "required": ["package", "datastore"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="datastore_restore",
            description=(
                "Restore a confirmed datastore backup after preserving the current state as a "
                "new safety backup."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "package": {"type": "string"},
                    "datastore": {"type": "string"},
                    "backup_id": {"type": "string"},
                    "restart": {"type": "boolean", "default": True},
                    "confirmed": {
                        "type": "boolean",
                        "description": "Must be true after reviewing the restore point id.",
                    },
                },
                "required": ["package", "datastore", "backup_id", "confirmed"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="resolve",
            description="Remap a previous-frame id or stable_key onto the current screen.",
            inputSchema={
                "type": "object",
                "properties": {
                    "target": {
                        "description": "A published stable id, or a legacy frame-local integer id.",
                        "oneOf": [{"type": "integer"}, {"type": "string"}],
                    },
                },
                "required": ["target"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="browser_status",
            description="Show the active browser page, pages/frames, supported controls, and network state.",
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="browser_logs",
            description="Read or clear browser console, page error, request, response, and WebSocket events.",
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["read", "clear"], "default": "read"},
                    "limit": {"type": "integer", "minimum": 1, "default": 100},
                    "kinds": {"type": "array", "items": {"type": "string"}},
                    "since_ms": {"type": "integer", "minimum": 0},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="browser_storage",
            description="Inspect, export, import, clear, or reset browser storage and HTTP cache.",
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["show", "export", "import", "clear", "cache_clear", "reset"],
                        "default": "show",
                    },
                    "path": {"type": "string"},
                    "kinds": {"type": "array", "items": {"type": "string"}},
                    "include_values": {
                        "type": "boolean",
                        "default": False,
                        "description": "Include potentially sensitive cookie/storage values.",
                    },
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="browser_network",
            description="Inspect network controls or set online/offline and latency/bandwidth throttling.",
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["status", "offline", "online", "throttle"],
                        "default": "status",
                    },
                    "latency_ms": {"type": "integer", "minimum": 0, "default": 0},
                    "download_kbps": {"type": "integer", "minimum": 0, "default": 0},
                    "upload_kbps": {"type": "integer", "minimum": 0, "default": 0},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="browser_cors",
            description="Add a host-scoped CORS response rule or clear all AuA CORS rules.",
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["add", "clear"]},
                    "origin": {"type": "string"},
                    "hosts": {"type": "array", "items": {"type": "string"}},
                    "methods": {"type": "array", "items": {"type": "string"}},
                    "headers": {"type": "array", "items": {"type": "string"}},
                    "credentials": {"type": "boolean", "default": False},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="browser_proxy",
            description="Set or clear the browser-context proxy; credentials stay in server environment variables.",
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["set", "clear"]},
                    "server": {"type": "string"},
                    "bypass": {"type": "string"},
                    "username": {"type": "string"},
                    "password_env": {"type": "string"},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="browser_har",
            description="Start/stop HAR recording or enable/clear deterministic HAR replay.",
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["start", "stop", "replay", "clear"]},
                    "path": {"type": "string"},
                    "url": {"type": "string"},
                    "not_found": {"type": "string", "enum": ["abort", "fallback"], "default": "abort"},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="browser_mock",
            description="Add a browser request response/abort mock or clear one/all mocks.",
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["add", "clear"]},
                    "url": {"type": "string"},
                    "status": {"type": "integer", "minimum": 100, "maximum": 599, "default": 200},
                    "body": {"type": "string", "default": ""},
                    "headers": {"type": "object", "additionalProperties": {"type": "string"}},
                    "abort": {"type": "boolean", "default": False},
                    "rule_id": {"type": "string"},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="browser_pages",
            description="List pages/frames, select a popup/tab, or close one page.",
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "select", "close"], "default": "list"},
                    "page_id": {"type": "string"},
                },
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="browser_trace",
            description="Start a Playwright trace or stop it into a new trace archive path.",
            inputSchema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["start", "stop"]},
                    "path": {"type": "string"},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="configure",
            description="Set session defaults for subsequent action tools "
            "(e.g. with_image on every observation, or which app log levels they fold in).",
            inputSchema={
                "type": "object",
                "properties": {
                    "agent_response": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Return a shared agent envelope with explicit success/error, current "
                            "session context, and the observation/image already produced by this "
                            "call. Persists on this MCP server; false restores legacy responses."
                        ),
                    },
                    "text": {
                        "type": "boolean",
                        "description": (
                            "Answer with the screen as plain text in reading order: kind, state, "
                            "label and a short id per control. About a tenth of the tokens, and "
                            "enough to act without a screenshot. Persists until false."
                        ),
                    },
                    "with_image": {
                        "type": "boolean",
                        "description": "Default with_image for action tools that observe.",
                    },
                    "app_logs": {
                        "type": "boolean",
                        "description": (
                            "Fold what the app logged during an action into its observation "
                            "(default true). Set false to stop paying for it."
                        ),
                    },
                    "app_log_levels": {
                        "type": "string",
                        "description": (
                            "Log priorities to fold in, as a SET not a floor (default 'DWEF'). "
                            "'I' is noisier than 'D' on Android — measured, every 'I' line in a "
                            "real launch window came from an SDK or the runtime — so widen to "
                            "'DIWEF' only when chasing a library. 'F' is always included."
                        ),
                    },
                    "app_log_limit": {
                        "type": "integer",
                        "minimum": 1,
                        "description": (
                            "Lines folded into each action (default 20). Raise it for one stretch "
                            "of a session; use app_log_prefs_set to keep it for an app."
                        ),
                    },
                    "app_log_per_tag": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Lines one tag may contribute before it is capped (default 5).",
                    },
                    "app_log_ignore_tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Tags to drop this session, on top of the built-in noisy list. "
                            "Replaces the current session list; [] clears it."
                        ),
                    },
                    "app_log_keep_tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Tags to report despite the built-in noisy list, this session. "
                            "Replaces the current session list; [] clears it."
                        ),
                    },
                    "app_log_only_tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Fold in ONLY these tags this session; [] clears the list. 'F' lines "
                            "survive it, so this cannot hide a crash."
                        ),
                    },
                },
                "additionalProperties": False,
            },
        ),
    ]
    return [_with_phase_checkpoint(_as_analyzed_tool(tool)) for tool in tools]


# --------------------------------------------------------------------------- dispatch


def _request_credential(args: dict[str, Any]) -> dict[str, Any]:
    """Host credential boundary shared by direct dispatch and the MCP handler."""
    from .credentials import request_secret

    return request_secret(
        args.get("name", ""),
        args.get("env_file", ".env"),
        replace=args.get("replace", False),
        timeout_s=args.get("timeout_s", 300),
    )


def _upload_url(engine: Engine, args: dict[str, Any]) -> dict[str, Any]:
    public_url = os.environ.get(PUBLIC_URL_ENV)
    if not public_url:
        raise UsageError("upload_url works only through `aua mcp --http`", hint="Use a local path instead.")
    workspace = os.environ.get(WORKSPACE_ENV)
    try:
        return create_upload_link(
            uploads_dir(engine.config),
            str(args.get("name", "")),
            public_url,
            workspace=Path(workspace) if workspace else None,
            folder=str(args.get("path") or ""),
            unzip=bool(args.get("unzip", False)),
        )
    except ValueError as err:
        raise UsageError(str(err)) from err


def _download_url(engine: Engine, args: dict[str, Any]) -> dict[str, Any]:
    public_url = os.environ.get(PUBLIC_URL_ENV)
    workspace = os.environ.get(WORKSPACE_ENV)
    if not public_url or not workspace:
        raise UsageError(
            "download_url works only through `aua mcp --http`", hint="Read the file directly."
        )
    try:
        return create_download_link(
            downloads_dir(engine.config), Path(workspace), str(args.get("path", "")), public_url
        )
    except ValueError as err:
        raise UsageError(
            str(err), hint="Give tools a relative output path so their files land in the workspace."
        ) from err


_LAST_SESSION_FINISHED_AT: float | None = None


def _clear_remote_workspace() -> None:
    """A new session starts without what the last one left; files sent since then stay."""
    workspace = os.environ.get(WORKSPACE_ENV)
    if workspace and _LAST_SESSION_FINISHED_AT is not None:
        clear_workspace(Path(workspace), _LAST_SESSION_FINISHED_AT)


def _flag_text(value: Any) -> str:
    """JSON true stays `true`, as a flag file would write it, not Python's `True`."""
    return json.dumps(value) if isinstance(value, bool) else str(value)


def _cassette_into_workspace(recorded: Any) -> Any:
    """Over HTTP, a recorded cassette is also copied where download_url can fetch it."""
    workspace = os.environ.get(WORKSPACE_ENV)
    if not workspace or not isinstance(recorded, dict) or recorded.get("action") != (
        "mock-record-stop"
    ):
        return recorded
    import shutil

    copy = Path(workspace) / "cassettes" / Path(str(recorded["path"])).name
    copy.parent.mkdir(exist_ok=True)
    shutil.copyfile(recorded["path"], copy)
    recorded["workspace_path"] = str(copy)
    return recorded


def _remote_files_note() -> dict[str, str] | None:
    workspace = os.environ.get(WORKSPACE_ENV)
    if not workspace:
        return None
    return {
        "workspace": workspace,
        "note": (
            "Files under this folder (relative paths land here) stay until this connection's "
            "next session_start, which deletes what the previous session left but keeps files "
            "uploaded since, or until the connection closes; folders left behind go after 24 "
            "hours. Fetch what you need with download_url after session_finish and before the "
            "next session_start."
        ),
    }


def _engine_for_platform(
    engine: Engine, platform: str, *, url: str | None = None,
    restore_web: dict[str, Any] | None = None,
    prepared: Config | None = None,
) -> Engine:
    """``engine``, or a fresh Engine on ``platform`` (and web ``url``) once nothing is left
    running on this one."""
    current = engine.config.device.platform
    web_options = (
        dict(restore_web) if restore_web is not None
        else dict(engine.config.platforms.get("web") or {})
    )
    chrome = platform == "chrome"
    if chrome:
        if os.environ.get(PUBLIC_URL_ENV) or os.environ.get(WORKSPACE_ENV):
            raise UsageError("Chrome attachment is local only.")
        if not url:
            raise UsageError("An approved Chrome session needs an explicit HTTP(S) URL.")
        from .platforms.web import chrome_destination

        url = chrome_destination(url)
        platform = "web"
        web_options["connection"] = "existing-chrome"
    if url is not None and platform != "web":
        raise UsageError("url is the page to open on platform 'web'", hint='Add platform: "web".')
    if (prepared is None and not chrome and restore_web is None and platform == current
            and (url is None or url == web_options.get("url"))):
        return engine
    _reject_open_session(engine, then=f"session_start with platform {platform!r}")
    if platform == "web" and not (url or web_options.get("url") or web_options.get("connection")):
        raise UsageError(
            "a web session needs the page to open",
            hint='Pass url, e.g. session_start(platform: "web", url: "https://example.com").',
        )
    config = engine.config.model_copy(deep=True)
    config.device.platform = platform
    config.device.serial = None
    if prepared is not None:
        config.device.serial = prepared.device.serial
        config.platforms[platform] = prepared.platform_options(platform)
    if chrome:
        from .platforms.playwright_extension import ATTACHED_TARGET_ID

        config.device.serial = ATTACHED_TARGET_ID
    if restore_web is not None:
        config.platforms["web"] = web_options
    if url is not None:
        config.platforms["web"] = {**web_options, "url": url}
    return _replace_engine(engine, config)


def _engine_for_target(engine: Engine, args: dict[str, Any]) -> Engine:
    """``engine``, or a fresh Engine when *args* of session_start rule out the target it holds.

    An Engine cannot be pointed at another target: its caches, jobs and capture buffer all belong
    to the first one. Without this, avd and avoid_targets were silently ignored from a
    connection's second session on. A target the server was started for is never left.
    """
    held = getattr(engine._device, "serial", None) or engine.config.device.serial
    definition = args.get("virtual_target") or args.get("avd")
    if engine._configured_serial or not held:
        return engine
    if held not in (args.get("avoid_targets") or []) and not (
        definition and held in engine._targets_not_named(definition)
    ):
        return engine
    _reject_open_session(engine, then=f"session_start again to leave {held}")
    config = engine.config.model_copy(deep=True)
    config.device.serial = None
    owner, leased = engine._lease_owner_resolved, engine._lease_serial
    fresh = _replace_engine(engine, config)
    if owner and leased:
        # Calls made outside a session leased it too, and an owner may hold only one target.
        from . import leases

        leases.release(engine._lease_registry_dir, leased, owner=owner, platform=engine.platform.name)
    return fresh


def _reject_open_session(engine: Engine, *, then: str) -> None:
    from .jobs import reject_if_active
    from .session import load_session_state

    platform = engine.config.device.platform
    session_id = getattr(engine, "_session_id", None)
    state = (
        load_session_state(engine.config.cache.dir, session_id=session_id, platform=platform)
        if session_id
        else None
    )
    if state is not None and state.finished_ms is None:
        raise UsageError(
            f"the {platform} session {session_id} is still open",
            hint=f"Call session_finish, then {then}.",
        )
    reject_if_active(engine, "session_start")


def _replace_engine(engine: Engine, config: Config) -> Engine:
    """A fresh Engine on *config*, with this connection's settings carried over from *engine*."""
    from .jobs import manager_for

    fresh = Engine(config)
    _ = fresh.platform  # An unusable platform fails here, while the current Engine still serves.
    for setting in ("_mcp_agent_response", "_default_with_image", "_session_log_fields"):
        if hasattr(engine, setting):
            setattr(fresh, setting, getattr(engine, setting))
    manager_for(engine).shutdown()
    engine.close()
    fresh.capture_service_start()
    return fresh


def _dispatch(engine: Engine, name: str, args: dict[str, Any]) -> Any:
    """Call the engine method for ``name``; the server brackets the complete response turn."""
    return _dispatch_tool(engine, name, args)


def _dispatch_tool(engine: Engine, name: str, args: dict[str, Any]) -> Any:
    """Call the engine method for ``name`` and return a JSON-serialisable payload."""
    if name == "companion_status":
        from . import companions

        if companions.remote():
            raise UsageError("Companion discovery is local only.", code="companion_local_only")
        return companions.status(details=args.get("details", False))
    if name == "ios_device_setup":
        if os.environ.get(PUBLIC_URL_ENV) or os.environ.get(WORKSPACE_ENV):
            raise UsageError("Device setup is local only.", code="setup_local_only")
        if args.get("activate") and args.get("action", "preview") == "preview":
            raise UsageError("Activate only on configure, install or renew.")
        return engine.setup_point_taps(
            platform="ios-device", **{k: v for k, v in args.items() if k != "activate"}
        )
    if name == "desktop_access":
        if os.environ.get(PUBLIC_URL_ENV) or os.environ.get(WORKSPACE_ENV):
            raise UsageError("Desktop access is local only.", code="desktop_local_only")
        return engine.desktop_access(request=args.get("request", False))
    if name == "credential_request":
        return _request_credential(args)
    if name == "upload_url":
        return _upload_url(engine, args)
    if name == "download_url":
        return _download_url(engine, args)
    from . import mcp_report_tools

    if name in mcp_report_tools.TOOL_NAMES:
        return mcp_report_tools.dispatch(name, args, downloads=downloads_dir(engine.config))
    from .mcp_development_tools import TOOL_NAMES as development_tool_names

    args = dict(args)
    internal_name = _ANALYZED_TOOL_BASES.get(name)
    await_arrival = internal_name in {"tap", "input", "scroll", "key", "set_files", "save_as", "menu"} and bool(args.get("until"))
    if (internal_name in {"scroll", "scroll_to"} or name == "read_list") and "id" in args:
        anchor = args["id"]
        if type(anchor) is not int and not (isinstance(anchor, str) and anchor.strip()):
            raise UsageError("a scroll anchor must be a nonempty element id")
    if internal_name is not None:
        name = internal_name
        args = {**args, "observe": True}
        # Dropped rather than read: no engine method takes it. The caller's copy in `args_in`
        # is what trims the folded observation, at the boundary every tool returns through.
        args.pop("observe_fields", None)
        args.pop("observe_meta", None)
        for wrapper_arg in _UNTIL_PROPS:
            args.pop(wrapper_arg, None)
    elif name in _ANALYZED_TOOL_NAMES:
        raise UsageError(
            f"MCP tool '{name}' was renamed to '{_ANALYZED_TOOL_NAMES[name]}'",
            hint="The renamed tool already returns the analyzed resulting screen; use its "
            "`observation` and do not call `analyze_screen` afterward.",
        )
    if name == "policy_status":
        from .daemon import policy_runtime_status

        return policy_runtime_status(engine.config)
    from .jobs import manager_for, reject_if_active

    jobs = manager_for(engine)
    if name == "job_start":
        operation = str(args.pop("operation", ""))
        return jobs.start(operation, args)
    if name == "job_status":
        return jobs.status(
            str(args.get("job_id") or ""),
            recent_output=bool(args.get("recent_output", False)),
        )
    if name == "job_wait":
        return jobs.wait(
            str(args.get("job_id") or ""),
            timeout_ms=int(args.get("timeout_ms", 5_000)),
        )
    if name == "job_cancel":
        return jobs.cancel(
            str(args.get("job_id") or ""),
            wait_ms=int(args.get("wait_ms", 1_000)),
        )
    if name == "job_list":
        return jobs.list(limit=int(args.get("limit", 20)))
    if name not in {
        "app_log_prefs_get",
        "app_log_prefs_set",
        "capabilities",
        "session_progress",
        "session_autopilot",
        "session_review",
        "session_candidate_flow",
        "configure",
    }:
        reject_if_active(engine, name)

    if name in development_tool_names and name != "journey_finish":
        result = _dump(getattr(engine, name)(**args))
        if name == "journey_start" and isinstance(result, dict) and result.get("ok") is not False:
            engine.capture_service_start(restart=True)
            if result.get("virtual_target_started") or result.get("emulator_started"):
                _track_mcp_target(engine, result)
        return result

    img = _with_image(engine, args)

    if name == "capabilities":
        goal = args.get("goal")
        return {"capabilities": capabilities_for_goal(str(goal)) if goal else capability_manifest()}
    if name == "session_start":
        _clear_remote_workspace()
        start_kwargs: dict[str, Any] = {
            "start_emulator": bool(args.get("start_emulator", True)),
            "headed": bool(args.get("headed", False)),
            "audio": bool(args.get("audio", False)),
            "animations": bool(args.get("animations", False)),
            "avd": args.get("avd"),
            "needs": args.get("needs"),
            "package": args.get("package"),
            "activity": args.get("activity"),
            "apk": args.get("apk"),
            "reinstall": bool(args.get("reinstall", False)),
            "fresh": bool(args.get("fresh", False)),
            "confirmed": bool(args.get("confirmed", False)),
            "grant_permissions": bool(args.get("grant_permissions", False)),
            "launch_app": bool(args.get("launch_app", True)),
        }
        if "provision_target" in args:
            start_kwargs["provision_target"] = bool(args["provision_target"])
        if args.get("avoid_targets"):
            start_kwargs["avoid_targets"] = [str(item) for item in args["avoid_targets"]]
        if "virtual_target" in args:
            start_kwargs["virtual_target"] = args["virtual_target"]
        if "helper" in args:
            start_kwargs["helper"] = bool(args["helper"])
        if args.get("until"):
            if args.get("platform") not in {"web", "chrome"} or not args.get("url"):
                raise UsageError("A session arrival wait requires a web or Chrome URL.")
            start_kwargs["_initial_wait"] = (
                str(args["until"]), int(args.get("until_timeout", 30000)),
                int(args.get("until_poll", 500)),
            )
        if "desktop_fallback" in args:
            if (args.get("platform") != "chrome" or type(args["desktop_fallback"]) is not bool
                    or not args.get("url") or os.environ.get(WORKSPACE_ENV)
                    or os.environ.get(PUBLIC_URL_ENV)):
                raise UsageError("Desktop fallback requires approved local Chrome and a URL.")
            start_kwargs.update(_initial_link=args["url"], _desktop_fallback=args["desktop_fallback"])
        for key in ("contract_yaml", "artifacts_dir", "evidence", "junit", "wait_for_lease_s"):
            if key in args:
                start_kwargs[key] = args[key]
        started = _dump(
            _engine_method(engine, "session_start")(
                str(args["goal"]),
                **start_kwargs,
            )
        )
        if not bool(args.get("helper", False)):
            engine.capture_service_start(restart=True)
        if isinstance(started, dict) and (
            started.get("virtual_target_started") or started.get("emulator_started")
        ):
            _track_mcp_target(engine, started)
        remote_files = _remote_files_note()
        if remote_files and isinstance(started, dict):
            started["remote_files"] = remote_files
        return started
    if name == "session_review":
        return _dump(_engine_method(engine, "session_review")(session_id=args.get("session_id")))
    if name == "session_progress":
        return _dump(_engine_method(engine, "session_progress")(session_id=args.get("session_id")))
    if name == "session_walk":
        return _dump(engine.session_walk(
            args["steps"], session_id=args.get("session_id"), compare=args.get("compare", False),
            with_image=args.get("with_image"), with_video=args.get("with_video", False),
        ))
    if name == "session_autopilot":
        return _dump(
            _engine_method(engine, "session_autopilot")(
                session_id=args.get("session_id"),
                max_steps=int(args.get("max_steps", 6)),
                max_duration_ms=int(args.get("max_duration_ms", 30_000)),
            )
        )
    if name in {"session_finish", "journey_finish"}:
        finish_kwargs: dict[str, Any] = {
            "session_id": args.get("session_id"),
        }
        if name == "session_finish":
            finish_kwargs["summary"] = bool(args.get("summary", True))
        if "allow_incomplete" in args:
            finish_kwargs["allow_incomplete"] = bool(args["allow_incomplete"])
        if "retain_started_target" in args:
            finish_kwargs["retain_started_target"] = bool(args["retain_started_target"])
        finished = _engine_method(engine, name)(**finish_kwargs)
        if isinstance(finished, dict):
            stopped_ids = [
                item.get("virtual_target", {}).get("target_id")
                for item in finished.get("cleanup") or []
                if isinstance(item, dict)
                and item.get("action") == "owned_virtual_target_stop"
                and item.get("ok") is True
                and isinstance(item.get("virtual_target"), dict)
            ]
            _forget_mcp_targets(engine, [target_id for target_id in stopped_ids if target_id])
            if finished.get("terminated"):
                global _LAST_SESSION_FINISHED_AT
                _LAST_SESSION_FINISHED_AT = time.time()
        return _dump(finished)
    if name == "session_candidate_flow":
        return _dump(
            _engine_method(engine, "session_candidate_flow")(
                str(args["name"]),
                session_id=args.get("session_id"),
                reset_flow=args.get("reset_flow"),
                replay=bool(args.get("replay", False)),
                save=bool(args.get("save", False)),
            )
        )
    if name == "orient":
        return _dump(engine.orient())
    if name == "reach":
        return _dump(
            _engine_method(engine, "reach")(
                str(args["goal"]),
                until=args.get("until"),
                timeout_ms=int(args.get("timeout_ms", 30000)),
                interval_ms=int(args.get("poll_ms", 300)),
                allow_unsafe=bool(args.get("allow_unsafe", False)),
                allow_destructive=bool(args.get("allow_destructive", False)),
                assist=bool(args.get("assist", False)),
            )
        )
    if name == "await_and_analyze":
        return _dump(
            engine.await_predicate(
                str(args["predicate"]),
                timeout_ms=int(args.get("timeout_ms", 60000)),
                poll_ms=int(args.get("poll_ms", 500)),
                match=args.get("match", "contains"),
                ignore_case=bool(args.get("ignore_case", False)),
                observe=True,
                with_image=img,
            )
        )
    if name == "flow_list":
        return engine.flow_list(app=args.get("app"))
    if name in {"flow_show", "flow_save"}:
        from .flows import FlowStore, parse_flow_yaml

        flows = FlowStore(engine.config.memory, platform=engine.platform.name)
        if name == "flow_show":
            flow_file = flows.resolve(str(args["name"]))
            return {"ok": True, "path": str(flow_file), "yaml": flow_file.read_text("utf-8")}
        if args.get("yaml"):
            written = parse_flow_yaml(str(args["yaml"]), name=str(args["name"]))
            flow_file = flows.save(written, force=bool(args.get("force", False)))
            return {"ok": True, "saved": True, "name": written.name, "path": str(flow_file)}
    if name == "flow_save":
        return _dump(
            engine.flow_save(
                str(args["name"]),
                last=int(args.get("last", 12)),
                save=bool(args.get("save", False)),
                force=bool(args.get("force", False)),
                dry_run=bool(args.get("dry_run", False)),
            )
        )
    if name == "flow_delete":
        return _dump(engine.flow_delete(str(args["name"])))
    if name == "map_find":
        return _dump(
            engine.map_find(
                str(args["goal"]),
                package=args.get("package"),
            )
        )
    if name == "suite_run":
        return _dump(
            engine.suite_run(
                str(args["path"]),
                text=args.get("text"),
                continue_on_fail=bool(args.get("continue_on_fail", False)),
            )
        )
    if name == "logcat_mark":
        return _dump(
            engine.logcat_mark(
                str(args.get("name", "default")),
                clear=bool(args.get("clear", False)),
            )
        )
    if name == "logcat_dump":
        return _dump(
            engine.logcat(
                since=args.get("since"),
                grep=args.get("grep"),
                tag=args.get("tag"),
                lines=args.get("lines"),
            )
        )
    if name == "app_log_prefs_get":
        return _dump(engine.app_log_prefs(app=str(args["package"])))
    if name == "app_log_prefs_set":
        return _dump(
            engine.app_log_prefs_set(
                app=str(args["package"]),
                ignore_tags=args.get("ignore_tags"),
                unignore_tags=args.get("unignore_tags"),
                only_tags=args.get("only_tags"),
                levels=args.get("levels"),
                limit=args.get("limit"),
                per_tag=args.get("per_tag"),
                scan_lines=args.get("scan_lines"),
                enabled=args.get("enabled"),
                reset=bool(args.get("reset", False)),
            )
        )
    if name == "analyze_screen":
        result = engine.analyze(
            source=args.get("source", "auto"),
            with_ocr=args.get("with_ocr"),
            no_cache=bool(args.get("no_cache", False)),
            query=args.get("query"),
            with_image=args.get("with_image", False),
        )
        return _dump(result)
    if name == "has":
        return _dump(
            engine.has(
                args["text"],
                match=args.get("match", "contains"),
                ignore_case=args.get("ignore_case", False),
                ocr_fallback=args.get("ocr_fallback", True),
                by=args.get("by", "text"),
            )
        )
    if name == "tap":
        if "point" in args:
            point = args["point"]
            if (
                not isinstance(point, list) or len(point) != 2
                or any(type(v) is not int or v < 0 for v in point)
                or any(k in args for k in ("id", "mouse", *_SELECTOR_PROPS))
            ):
                raise UsageError("point requires two non-negative integer pixels and no selector")
            return _dump(engine.tap_point(
                *point, observe=args.get("observe", True), with_image=img,
                _await_arrival=await_arrival,
            ))
        return _dump(
            engine.tap(
                _ordinal(args.get("id")),
                selector=_selector_from_args(args),
                observe=args.get("observe", True),
                with_image=img,
                _await_arrival=await_arrival,
                mouse=bool(args.get("mouse", False)),
            )
        )
    if name == "set_files":
        return _dump(engine.set_files(
            _ordinal(args.get("id")), files=args["files"], point=args.get("point"),
            selector=_selector_from_args(args),
            observe=args.get("observe", True), with_image=img, _await_arrival=await_arrival,
        ))
    if name == "save_as":
        return _dump(engine.save_as(
            args["path"], allow_destructive=args.get("allow_destructive", False),
            observe=args.get("observe", True), with_image=img, _await_arrival=await_arrival,
        ))
    if name == "select_option":
        return _dump(engine.select_option(
            _ordinal(args.get("id")), selector=_selector_from_args(args),
            value=args.get("value"), label=args.get("label"),
            observe=args.get("observe", True), with_image=img,
            _await_arrival=bool(args.get("until")),
        ))
    if name == "input":
        return _dump(
            engine.input_text(
                _ordinal(args.get("id")),
                args["text"],
                selector=_selector_from_args(args),
                submit=args.get("submit", False),
                send_key=args.get("send"),
                observe=args.get("observe", True),
                with_image=img,
                **({"_await_arrival": True} if await_arrival else {}),
            )
        )
    if name == "swipe":
        coords = args.get("coords")
        coord_tuple: tuple[int, int, int, int] | None = None
        if coords:
            x1, y1, x2, y2 = (int(c) for c in coords)
            coord_tuple = (x1, y1, x2, y2)
        return _dump(
            engine.swipe(
                direction=args.get("direction"),
                from_id=_ordinal(args.get("id")),
                selector=_selector_from_args(args),
                coords=coord_tuple,
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "drag":
        to_args = {key: args.get(f"to_{key}") for key in ("id", "rid", "text", "desc")}
        return _dump(
            engine.drag(
                _ordinal(args.get("id")),
                selector=_selector_from_args(args),
                to_id=_ordinal(to_args["id"]),
                to_selector=_selector_from_args(to_args),
                from_coords=_point(args.get("from_coords")),
                to_coords=_point(args.get("to_coords")),
                coords=_point4(args.get("coords")),
                duration_ms=int(args.get("duration_ms", 500)),
                hold_ms=int(args.get("hold_ms", 0)),
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "key":
        return _dump(
            engine.key(
                args["name"],
                observe=args.get("observe", True),
                with_image=img,
                **({"_await_arrival": True} if await_arrival else {}),
            )
        )
    if name == "back_gesture":
        return _dump(
            engine.back_gesture(
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "wait":
        return _dump(
            engine.wait(
                for_=args.get("for_"),
                idle=args.get("idle", False),
                timeout_ms=args.get("timeout", 5000),
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "back_until_and_analyze":
        return _dump(
            engine.back_until(
                args["predicate"],
                back_id=args.get("back_id"),
                back_selector=args.get("back_selector"),
                max_steps=int(args.get("max_steps", 4)),
                step_timeout_ms=int(args.get("step_timeout_ms", 1200)),
                poll_ms=int(args.get("poll_ms", 200)),
            )
        )
    if name == "wait_changed":
        return _dump(
            engine.wait_changed(
                timeout_ms=int(args.get("timeout_ms", 15000)),
                interval_ms=args.get("interval_ms"),
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "screenshot":
        return _dump(engine.screenshot(args.get("path"), annotate=args.get("annotate", False)))
    if name == "inspect":
        return _dump(engine.inspect(_element_target(engine, args, verb="inspect")))
    if name == "long_press":
        return _dump(
            engine.long_press(
                _ordinal(args.get("id")),
                selector=_selector_from_args(args),
                ms=int(args.get("ms", 600)),
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "mic_inject":
        element_id, selector = _optional_mic_target(args)
        return _dump(
            engine.mic_inject(
                args["path"],
                element_id,
                selector=selector,
                control_mode=str(args.get("control_mode", "hold")),
                pre_roll_ms=int(args.get("pre_roll_ms", 250)),
                post_roll_ms=int(args.get("post_roll_ms", 250)),
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "mic_speak":
        element_id, selector = _optional_mic_target(args)
        return _dump(
            engine.mic_speak(
                str(args["speech"]),
                element_id,
                selector=selector,
                control_mode=str(args.get("control_mode", "hold")),
                voice=args.get("voice"),
                rate=int(args["rate"]) if args.get("rate") is not None else None,
                pre_roll_ms=int(args.get("pre_roll_ms", 250)),
                post_roll_ms=int(args.get("post_roll_ms", 250)),
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "scroll_to":
        return _dump(
            engine.scroll_to(
                args["text"],
                from_id=_ordinal(args.get("id")),
                selector=_selector_from_args({"id": args.get("id")}),
                match=args.get("match", "contains"),
                ignore_case=args.get("ignore_case", False),
                direction=args.get("direction", "up"),
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "read_list":
        return engine.read_list(
            args.get("direction", "page-up"),
            pages=int(args.get("pages", 0)),
            from_id=_ordinal(args.get("id")),
            selector=_selector_from_args({"id": args.get("id")}),
        )
    if name == "wait_stable":
        return _dump(
            engine.wait_stable(
                interval_ms=int(args.get("interval", 200)),
                settle_ms=int(args.get("settle", 600)),
                timeout_ms=int(args.get("timeout", 30000)),
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "goto":
        # Plain dict (route/hops/handoff) — same payload the CLI/daemon emit.
        return engine.goto(
            args["goal"],
            plan=args.get("plan", False),
            max_steps=int(args.get("max_steps", 8)),
            allow_destructive=args.get("allow_destructive", False),
            allow_unsafe=args.get("allow_unsafe", False),
            assist=args.get("assist", False),
            from_here=args.get("from_here", False),
        )
    if name == "flow_run":
        return engine.flow_run(
            args.get("name"),
            file=args.get("file"),
            yaml=args.get("yaml"),
            params={str(k): str(v) for k, v in (args.get("params") or {}).items()},
            dry_run=args.get("dry_run", False),
            from_step=int(args.get("from_step", 0)),
            allow_destructive=args.get("allow_destructive", True),
            assist=args.get("assist", False),
            artifacts_dir=args.get("artifacts_dir"),
            evidence=args.get("evidence", "failures"),
            junit=args.get("junit", False),
        )
    if name == "navigate":
        return engine.navigate(
            args["goal"],
            until=args.get("until"),
            max_steps=int(args.get("max_steps", 12)),
            allow_destructive=args.get("allow_destructive", False),
            save_flow=args.get("save_flow"),
        )
    if name == "list_devices":
        return [d.model_dump(mode="json") for d in engine.list_devices()]
    if name == "teardown_status":
        return engine.teardown_status()
    if name == "teardown_run":
        return engine.teardown_run(
            serial=args.get("target_id"),
            force=bool(args.get("force", False)),
            dry_run=bool(args.get("dry_run", False)),
        )
    if name == "teardown_discard":
        return engine.teardown_discard(
            serial=str(args["target_id"]),
            keys=list(args["keys"]),
            reason=str(args["reason"]),
            confirmed=bool(args.get("confirmed", False)),
        )
    if name == "virtual_target_list":
        return engine.virtual_target_list()
    if name == "virtual_target_status":
        return engine.virtual_target_status()
    if name in {"virtual_target_start", "virtual_target_provision"}:
        common: dict[str, Any] = {
            "headless": bool(args.get("headless", True)),
            "audio": bool(args.get("audio", False)),
            "animations": bool(args.get("animations", False)),
            "wait_s": float(args.get("wait", 120)),
            "owner": args.get("owner"),
            "parallel": bool(args.get("parallel", name == "virtual_target_provision")),
            "options": dict(args.get("options") or {}),
        }
        if name == "virtual_target_provision":
            out = engine.virtual_target_provision(
                args.get("definition_id"),
                needs=args.get("needs") or [],
                **common,
            )
        else:
            out = engine.virtual_target_start(args.get("definition_id"), **common)
        _track_mcp_target(engine, out)
        engine.capture_service_start(restart=True)
        return out
    if name == "virtual_target_create":
        replace_existing = bool(args.get("replace", False))
        if replace_existing and not bool(args.get("confirmed", False)):
            raise UsageError(
                "virtual_target_create replace=true needs confirmed=true",
                hint="Replacement may discard the existing virtual target's saved data.",
            )
        return engine.virtual_target_create(
            str(args["definition_id"]),
            replace=replace_existing,
            options=dict(args.get("options") or {}),
        )
    if name == "virtual_target_delete":
        return engine.virtual_target_delete(
            str(args["definition_id"]),
            confirmed=bool(args.get("confirmed", False)),
            options=dict(args.get("options") or {}),
        )
    if name == "virtual_target_stop":
        from . import leases as leases_mod

        out = engine.virtual_target_stop(
            target_id=args.get("target_id"),
            definition_id=args.get("definition_id"),
            owner=args.get("owner"),
            mine=bool(args.get("mine", False)),
            all_targets=bool(args.get("all", False)),
            lease_owner=leases_mod.resolve_owner(args.get("owner")),
        )
        stopped = out.get("stopped_target_ids") if isinstance(out, dict) else None
        if isinstance(stopped, list):
            _forget_mcp_targets(engine, stopped)
            attached = getattr(engine, "_device", None)
            if attached is not None and attached.target_id in stopped:
                engine.close()
        return out
    if name == "virtual_target_reclaim":
        idle = args.get("idle_stop")
        if idle is None:
            idle = float(getattr(engine.config.teardown, "emulator_idle_stop_s", 1200.0))
        return engine.virtual_target_reclaim(idle_timeout_s=float(idle))
    if name == "emulator_list":
        return engine.emulator_list()
    if name == "host_status":
        from . import host

        return host.status(engine.config)
    if name == "emulator_status":
        return engine.emulator_status()
    if name == "emulator_start":
        headless = bool(args.get("headless", True))
        idle = args.get("idle_stop")
        if idle is None:
            # Same default as the CLI, windowed included: MCP and CLI must share one policy or
            # an agent's emulator outlives it on whichever surface was forgotten.
            idle = float(getattr(engine.config.teardown, "emulator_idle_stop_s", 1200.0))
        out = engine.emulator_start(
            args.get("avd"),
            headless=headless,
            audio=bool(args.get("audio", False)),
            animations=bool(args.get("animations", False)),
            wait_s=float(args.get("wait", 120)),
            gpu=args.get("gpu"),
            idle_timeout_s=float(idle),
            parallel=bool(args.get("parallel", False)),
            port=args.get("port"),
            read_only=args.get("read_only"),
            owner=args.get("owner"),
        )
        _track_mcp_target(engine, out)
        engine.capture_service_start(restart=True)
        return out
    if name == "emulator_stop":
        from . import leases as leases_mod

        out = engine.emulator_stop(
            serial=args.get("serial"),
            avd=args.get("avd"),
            owner=args.get("owner"),
            mine=bool(args.get("mine", False)),
            all_devices=bool(args.get("all", False)),
            lease_owner=leases_mod.resolve_owner(args.get("owner")),
        )
        stopped = out.get("stopped") if isinstance(out, dict) else None
        if isinstance(stopped, list):
            _forget_mcp_targets(engine, stopped)
            # A long-lived MCP Engine may otherwise keep a Device and memory cursor bound to
            # the boot that was just stopped. Drop only when its attached serial was stopped;
            # the next tool call reconnects and claims the new boot instance before reading.
            attached = getattr(engine, "_device", None)
            if attached is not None and attached.serial in stopped:
                engine.close()
        return out
    if name == "double_tap":
        return _dump(
            engine.double_tap(
                _ordinal(args.get("id")),
                selector=_selector_from_args(args),
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "clear":
        return _dump(
            engine.clear(
                _ordinal(args.get("id")),
                selector=_selector_from_args(args),
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "scroll":
        return _dump(
            engine.scroll(
                args.get("direction"),
                from_id=_ordinal(args.get("id")),
                selector=_selector_from_args(args),
                percent=int(args.get("percent", 70)),
                observe=args.get("observe", True),
                with_image=img,
                **({"_await_arrival": True} if await_arrival else {}),
            )
        )
    if name == "expect":
        return _dump(
            engine.expect(
                rid=args.get("rid"),
                text=args.get("text"),
                desc=args.get("desc"),
                exists=args.get("exists", False),
                absent=args.get("absent", False),
                text_is=args.get("text_is"),
                text_contains=args.get("text_contains"),
                checked=args.get("checked"),
                enabled=args.get("enabled"),
                selected=args.get("selected"),
                focused=args.get("focused"),
                count=args.get("count"),
                within=args.get("within"),
                same_parent_as=args.get("same_parent_as"),
                contains_all=args.get("contains_all"),
                index=args.get("index"),
                first=args.get("first", False),
                timeout_ms=int(args.get("timeout_ms", args.get("timeout", 0))),
                poll_ms=int(args.get("poll_ms", 250)),
                observe=args.get("observe", False),
            )
        )
    if name == "hide_keyboard":
        return _dump(
            engine.hide_keyboard(
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "open_link":
        return _dump(
            engine.open_link(
                args["uri"],
                package=args.get("package"),
                prefer=args.get("prefer"),
                pin_package=args.get("pin_package", True),
                observe=args.get("observe", True),
                with_image=img,
                **({"profile": args["profile"]} if args.get("profile") else {}),
            )
        )
    if name == "clipboard_set":
        return _dump(engine.clipboard_set(args["text"]))
    if name == "clipboard_get":
        return _dump(engine.clipboard_get())
    if name == "paste":
        return _dump(
            engine.paste(
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "copy_text":
        selector = _selector_from_args(args)
        element_id = _ordinal(args.get("id"))
        return _dump(engine.copy_text(element_id, selector=selector))
    if name == "erase":
        selector = _selector_from_args(args)
        element_id = _ordinal(args.get("id"))
        return _dump(
            engine.erase(
                element_id,
                selector=selector,
                chars=args.get("chars"),
                observe=args.get("observe", True),
                with_image=img,
            )
        )
    if name == "location_set":
        return _dump(engine.location_set(float(args["lat"]), float(args["lon"])))
    if name == "orientation_set":
        return _dump(engine.orientation_set(args["mode"]))
    if name == "orientation_get":
        return _dump(engine.orientation_get())
    if name == "airplane_set":
        return _dump(engine.airplane_set(bool(args["enabled"])))
    if name == "airplane_toggle":
        return _dump(engine.airplane_toggle())
    if name == "network_status":
        return _dump(engine.network_status())
    if name == "network_offline":
        return _dump(
            engine.network_offline(
                verify=bool(args.get("verify", True)),
                timeout_ms=int(args.get("timeout_ms", 10_000)),
            )
        )
    if name == "network_restore":
        return _dump(engine.network_restore(timeout_ms=int(args.get("timeout_ms", 15_000))))
    if name == "network_profile_list":
        return _dump(engine.network_profile_list())
    if name == "network_profile_status":
        return _dump(engine.network_profile_status())
    if name == "network_profile_apply":
        return _dump(
            engine.network_profile_apply(
                str(args["profile"]),
                loss_percent=float(args.get("loss_percent", 10.0)),
                timeout_ms=int(args.get("timeout_ms", 15_000)),
            )
        )
    if name == "network_profile_restore":
        return _dump(engine.network_profile_restore(timeout_ms=int(args.get("timeout_ms", 20_000))))
    if name == "media_add":
        return _dump(engine.media_add(args["path"]))
    if name in {"screen_record_start", "record_start"}:
        return _dump(engine.record_start(args.get("path")))
    if name in {"screen_record_stop", "record_stop"}:
        return _dump(engine.record_stop(args["path"]))
    if name == "clock_set":
        ms = args.get("ms", args.get("timestamp_ms"))
        return _dump(engine.clock_set(timestamp_ms=int(ms) if ms is not None else None))
    if name == "capture_status":
        return _dump(engine.capture_status())
    if name == "capture_last":
        return _dump(
            engine.capture_last(
                seconds=args.get("seconds"),
                since=args.get("since"),
                region=args.get("region"),
                where_rid=args.get("where_rid"),
                evidence_ref=args.get("evidence_ref"),
            )
        )
    if name == "capture_export":
        return _dump(
            engine.capture_export(
                args["path"],
                seconds=args.get("seconds"),
                since=args.get("since"),
                fmt=args.get("format", "gif"),
                fps=float(args.get("fps") or 8.0),
                evidence_ref=args.get("evidence_ref"),
            )
        )
    if name == "capture_sheet":
        return _dump(
            engine.capture_sheet(
                args["path"],
                seconds=args.get("seconds"),
                since=args.get("since"),
                max_frames=int(args.get("max_frames", 6)),
                columns=int(args.get("columns", 3)),
                timestamps=bool(args.get("timestamps", True)),
                evidence_ref=args.get("evidence_ref"),
            )
        )
    if name == "capture_explain":
        return _dump(
            engine.capture_explain(
                seconds=args.get("seconds"),
                since=args.get("since"),
                llm=bool(args.get("llm", False)),
                evidence_ref=args.get("evidence_ref"),
            )
        )
    if name == "dev_profile":
        return _dump(engine.dev_profile(args["name"]))
    if name == "a11y_scroll":
        sel = _selector_from_args(args)
        eid = _ordinal(args.get("id"))
        return _dump(
            engine.a11y_scroll(
                eid,
                selector=sel,
                direction=args.get("direction", "forward"),
                observe=args.get("observe", True),
            )
        )
    if name == "flags_apply" and args.get("flags"):
        if not args.get("package"):
            raise UsageError("inline flags need a package", hint="Pass package with flags.")
        return _dump(
            engine.flags_set(
                str(args["package"]),
                {str(key): _flag_text(value) for key, value in args["flags"].items()},
                observe=args.get("observe", True),
                restart=args.get("restart", True),
                verify=args.get("verify", True),
            )
        )
    if name == "flags_apply":
        if not args.get("path"):
            raise UsageError("flags_apply needs a YAML path or inline flags")
        return _dump(
            engine.flags_apply(
                args["path"],
                package=args.get("package"),
                observe=args.get("observe", True),
                restart=args.get("restart", True),
                verify=args.get("verify", True),
            )
        )
    if name in {
        "prepare_start",
        "prepare_answer",
        "prepare_show",
        "prepare_discard",
        "prepare_list",
        "prepare_run",
    }:
        # Preparation is a conversation about an app, not a run on a device: it needs the app map
        # and nothing else, which is why these are lease-free.
        from . import prepare_store

        store = engine._memory
        if store is None:
            raise AuaError("memory is disabled", code="usage")
        package = str(args["package"])
        if name == "prepare_start":
            return prepare_store.start(
                store, package=package, goal=str(args["goal"]), context=args.get("context")
            )
        if name == "prepare_show":
            return prepare_store.show(store, package=package, prepare_id=str(args["prepare_id"]))
        if name == "prepare_discard":
            prepare_id = str(args["prepare_id"])
            dropped = prepare_store.PrepareStore(store).discard_session(package, prepare_id)
            return {"ok": True, "prepare_id": prepare_id, "discarded": dropped}
        if name == "prepare_list":
            return prepare_store.catalogue(store, package=package)
        if name == "prepare_run":
            from .prepare_run import default_output, run_scenario

            record = prepare_store.PrepareStore(store).load_scenario(package, str(args["scenario"]))
            target = args.get("output") or default_output(str(record["name"]))
            return run_scenario(
                engine.config,
                record,
                output=target,
                timeout_s=args.get("timeout_s"),
            )
        answers = args.get("answers") or {}
        if not isinstance(answers, dict) or not answers:
            raise AuaError("prepare_answer needs a non-empty `answers` object", code="usage")
        return prepare_store.answer(
            store,
            package=package,
            prepare_id=str(args["prepare_id"]),
            answers={str(key): str(value) for key, value in answers.items()},
            remember=bool(args.get("remember", True)),
            artifacts_dir=args.get("artifacts_dir"),
            agent=args.get("agent"),
        )

    if name in {
        "map_audit",
        "reconcile_plan",
        "reconcile_submit",
        "reconcile_status",
        "reconcile_apply",
        "reconcile_rollback",
        "knowledge_list",
        "knowledge_add",
        "knowledge_stale",
    }:
        from .memory import AppMap, KnowledgeEvidence
        from .reconcile import ReconciliationStore, ResearchReport, audit_map

        store = engine._memory
        if store is None:
            raise AuaError("memory is disabled", code="usage")
        package = str(args["package"])
        app_map = store.load(package) or AppMap(package=package)
        reconciliation = ReconciliationStore(store)
        try:
            if name == "map_audit":
                context = (
                    args.get("context")
                    or store.load_session(engine.device.serial).active_context_id
                )
                payload = audit_map(app_map, context_id=context).model_dump(mode="json")
                payload["research_tasks"] = [
                    task.model_dump(mode="json")
                    for task in reconciliation.plan(package, context_id=context)
                ]
                return payload
            if name == "reconcile_plan":
                context = (
                    args.get("context")
                    or store.load_session(engine.device.serial).active_context_id
                )
                tasks = reconciliation.plan(package, context_id=context)
                return {
                    "package": package,
                    "tasks": [task.model_dump(mode="json") for task in tasks],
                }
            if name == "reconcile_submit":
                report = ResearchReport.model_validate(args["report"])
                return reconciliation.submit(package, report)
            if name == "reconcile_status":
                return reconciliation.status(package)
            if name == "reconcile_apply":
                raw = next(
                    (
                        item
                        for item in app_map.pending_reports
                        if item.get("task_id") == args["task_id"]
                    ),
                    None,
                )
                if raw is None:
                    raise ValueError(f"no queued report for task: {args['task_id']}")
                report = ResearchReport.model_validate({**raw, "verdict": "apply"})
                return reconciliation.apply(package, report).model_dump(mode="json")
            if name == "reconcile_rollback":
                return reconciliation.rollback(package, str(args["rollback_id"])).model_dump(
                    mode="json"
                )
            if name == "knowledge_list":
                status = args.get("status")
                query = args.get("query")
                if isinstance(query, str) and query.strip():
                    from .session import relevant_knowledge

                    return {
                        "package": package,
                        "query": query,
                        "knowledge": relevant_knowledge(app_map, query, limit=10),
                    }
                return {
                    "package": package,
                    "knowledge": [
                        item.model_dump(mode="json")
                        for item in app_map.knowledge
                        if status is None or item.status == status
                    ],
                }
            if name == "knowledge_add":
                item = store.remember_knowledge(
                    package,
                    kind=args.get("kind", "claim"),
                    text=args["text"],
                    name=args.get("name"),
                    aliases=[str(alias) for alias in args.get("aliases", [])],
                    context_id=args.get("context"),
                    source=args.get("source", "agent"),
                    agent=args.get("agent"),
                    session=args.get("session"),
                    evidence=[
                        KnowledgeEvidence(kind="agent", ref=ref) for ref in args.get("evidence", [])
                    ],
                )
                return item.model_dump(mode="json") if item else {}
            if name == "knowledge_stale":
                item = next(
                    (known for known in app_map.knowledge if known.id == args["id"]),
                    None,
                )
                if item is None:
                    raise ValueError(f"unknown knowledge item: {args['id']}")
                item.status = "stale"
                store.save(app_map)
                return {"ok": True, "id": args["id"], "status": "stale"}
        except (ValueError, OSError) as exc:
            raise AuaError(str(exc), code="usage") from exc
    if name == "proxy_start":
        return _dump(engine.proxy_start(port=args.get("port") or None))
    if name == "proxy_stop":
        return _dump(engine.proxy_stop())
    if name == "proxy_status":
        return _dump(engine.proxy_status(heal=bool(args.get("heal", True))))
    if name == "mock_replay":
        return _dump(engine.mock_replay(args["name"]))
    if name == "mock_record":
        recorded = _dump(engine.mock_record(str(args["action"]), args.get("name")))
        return _cassette_into_workspace(recorded)
    if name == "mock_list":
        return _dump(engine.mock_list())
    if name == "mock_clear":
        if args.get("rule_id"):
            return _dump(engine.mock_rm(str(args["rule_id"])))
        return _dump(engine.mock_clear())
    if name == "mock_map":
        return _dump(
            engine.mock_map(
                str(args["method"]),
                str(args["path"]),
                status=int(args.get("status", 200)),
                body=args.get("body"),
            )
        )
    if name == "mock_rewrite":
        raw_status = args.get("status")
        return _dump(
            engine.mock_rewrite(
                str(args["method"]),
                str(args["path"]),
                host=args.get("host"),
                status=int(raw_status) if raw_status is not None else None,
                headers=args.get("headers") or None,
                body=args.get("body"),
                set_json=args.get("set_json") or None,
                delete_json=args.get("delete_json") or None,
                times=int(args.get("times", 0)),
            )
        )
    if name == "app":
        if str(args["action"]).lower() == "launch":
            raise UsageError(
                "MCP app launch is named 'app_launch_and_analyze'",
                hint="That tool returns the launched screen in `observation`; use its fresh ids "
                "without calling `analyze_screen` afterward.",
            )
        return _dump(
            engine.app(
                args["action"],
                package=args.get("package"),
                activity=args.get("activity"),
                clear_state=args.get("clear_state", False),
                confirmed=args.get("confirmed", False),
                arguments=tuple(args.get("arguments") or ()),
            )
        )
    if name == "app_launch_and_analyze":
        for wrapper_arg in _UNTIL_PROPS:
            args.pop(wrapper_arg, None)
        return _dump(
            engine.app(
                "launch",
                package=args["package"],
                activity=args.get("activity"),
                clear_state=args.get("clear_state", False),
                confirmed=args.get("confirmed", False),
                observe=True,
                with_image=img,
                arguments=tuple(args.get("arguments") or ()),
            )
        )
    if name == "menu":
        return _dump(engine.menu(
            args["path"], allow_destructive=args.get("allow_destructive", False),
            observe=args.get("observe", True), with_image=img, _await_arrival=await_arrival,
        ))
    if name == "do":
        return _dump(engine.do_steps(
            args["steps"], allow_destructive=args.get("allow_destructive", False),
            observe=args.get("observe", True), with_image=img,
        ))
    if name == "menu_find":
        return _dump(engine.menu_find(args["words"]))
    if name == "app_list":
        return _dump(engine.app_list(args.get("query")))
    if name == "app_window":
        return _dump(engine.app_window(
            args["title"], observe=args.get("observe", True), with_image=img,
        ))
    if name == "app_status":
        return _dump(engine.app_status(args["package"]))
    if name == "shell_read_only":
        return _dump(
            engine.shell(
                list(args["argv"]),
                timeout_ms=int(args.get("timeout_ms", 30000)),
            )
        )
    if name == "install_app":
        launch = bool(args.get("launch", False))
        return _dump(
            engine.install_app(
                args["bundle"],
                package=args.get("package"),
                mode=str(args.get("mode", "if-needed")),
                confirmed=bool(args.get("confirmed", False)),
                grant_permissions=bool(args.get("grant_permissions", False)),
                launch=launch,
                activity=args.get("activity"),
                observe=launch,
                with_image=img,
                timeout_ms=int(args.get("timeout_ms", 300000)),
            )
        )
    if name == "helper_status":
        return _dump(engine.helper_status())
    if name == "helper_install":
        return _dump(
            engine.helper_install(
                reinstall=bool(args.get("reinstall", False)),
                force=bool(args.get("force", False)),
            )
        )
    if name == "helper_enable":
        return _dump(engine.helper_enable())
    if name == "helper_model_run":
        return _dump(
            engine.run_model_on_device(
                args["goal"],
                args["checks"],
                max_steps=int(args.get("max_steps", 16)),
                time_limit_s=float(args.get("time_limit_s", 180.0)),
                cost_limit_usd=float(args.get("cost_limit_usd", 0.05)),
                api_key_env=str(args.get("api_key_env", "OPEN_ROUTER_API_KEY")),
            )
        )
    if name == "helper_disable":
        return _dump(engine.helper_disable())
    if name == "helper_remove":
        return _dump(engine.helper_remove())
    if name == "database_list":
        return engine.database_list(args["package"])
    if name == "database_schema":
        return engine.database_schema(
            args["package"],
            args["database"],
            table=args.get("table"),
            restart=args.get("restart", True),
        )
    if name == "database_query":
        return engine.database_query(
            args["package"],
            args["database"],
            args["sql"],
            parameters=args.get("parameters"),
            limit=int(args.get("limit", 100)),
            timeout_ms=int(args.get("timeout_ms", 5000)),
            restart=args.get("restart", True),
            live=bool(args.get("live", True)),
        )
    if name == "database_execute":
        return engine.database_execute(
            args["package"],
            args["database"],
            args["sql"],
            parameters=args.get("parameters"),
            timeout_ms=int(args.get("timeout_ms", 5000)),
            restart=args.get("restart", True),
            confirmed=args.get("confirmed", False),
        )
    if name == "database_backup":
        return engine.database_backup(
            args["package"],
            args["database"],
            restart=args.get("restart", True),
        )
    if name == "database_backups":
        return engine.database_backups(args["package"], args["database"])
    if name == "database_restore":
        return engine.database_restore(
            args["package"],
            args["database"],
            args["backup_id"],
            restart=args.get("restart", True),
            confirmed=args.get("confirmed", False),
        )
    if name == "datastore_list":
        return engine.datastore_list(args["package"])
    if name == "datastore_get":
        return engine.datastore_get(
            args["package"],
            args["datastore"],
            keys=args.get("keys"),
        )
    if name == "datastore_set":
        return engine.datastore_set(
            args["package"],
            args["datastore"],
            args["values"],
            restart=args.get("restart", True),
            confirmed=args.get("confirmed", False),
        )
    if name == "datastore_backup":
        return engine.datastore_backup(
            args["package"],
            args["datastore"],
            reason=args.get("reason", "manual"),
        )
    if name == "datastore_backups":
        return engine.datastore_backups(args["package"], args["datastore"])
    if name == "datastore_restore":
        return engine.datastore_restore(
            args["package"],
            args["datastore"],
            args["backup_id"],
            restart=args.get("restart", True),
            confirmed=args.get("confirmed", False),
        )
    if name == "browser_status":
        return engine.browser_status()
    if name == "browser_logs":
        if args.get("action", "read") == "clear":
            return engine.browser_logs_clear()
        return engine.browser_logs(
            limit=int(args.get("limit", 100)),
            kinds=list(args.get("kinds") or []),
            since_ms=(int(args["since_ms"]) if args.get("since_ms") is not None else None),
        )
    if name == "browser_storage":
        action = str(args.get("action", "show"))
        path = str(args.get("path") or "")
        if action in {"export", "import"} and not path:
            raise UsageError(f"browser storage {action} needs path")
        if action == "show":
            return engine.browser_storage(include_values=bool(args.get("include_values", False)))
        if action == "export":
            return engine.browser_storage_export(path)
        if action == "import":
            return engine.browser_storage_import(path)
        if action == "clear":
            return engine.browser_storage_clear(list(args.get("kinds") or []))
        if action == "cache_clear":
            return engine.browser_cache_clear()
        return engine.browser_reset()
    if name == "browser_network":
        action = str(args.get("action", "status"))
        if action == "status":
            return engine.browser_network_status()
        if action in {"offline", "online"}:
            return engine.browser_offline(action == "offline")
        return engine.browser_throttle(
            latency_ms=int(args.get("latency_ms", 0)),
            download_kbps=int(args.get("download_kbps", 0)),
            upload_kbps=int(args.get("upload_kbps", 0)),
        )
    if name == "browser_cors":
        if args["action"] == "clear":
            return engine.browser_cors_clear()
        origin = str(args.get("origin") or "")
        hosts = list(args.get("hosts") or [])
        if not origin or not hosts:
            raise UsageError("browser CORS add needs origin and at least one host")
        return engine.browser_cors_add(
            origin=origin,
            hosts=hosts,
            methods=list(args.get("methods") or []),
            headers=list(args.get("headers") or []),
            credentials=bool(args.get("credentials", False)),
        )
    if name == "browser_proxy":
        if args["action"] == "clear":
            return engine.browser_proxy_clear()
        server = str(args.get("server") or "")
        if not server:
            raise UsageError("browser proxy set needs server")
        password = None
        password_env = args.get("password_env")
        if password_env is not None:
            password = os.environ.get(str(password_env))
            if password is None:
                raise UsageError(
                    f"proxy password environment variable {password_env!r} is not set"
                )
        return engine.browser_proxy_set(
            server,
            bypass=args.get("bypass"),
            username=args.get("username"),
            password=password,
        )
    if name == "browser_har":
        action = str(args["action"])
        path = str(args.get("path") or "")
        if action in {"start", "replay"} and not path:
            raise UsageError(f"browser HAR {action} needs path")
        if action == "start":
            return engine.browser_har_start(path)
        if action == "stop":
            return engine.browser_har_stop()
        if action == "replay":
            return engine.browser_har_replay(
                path,
                url=args.get("url"),
                not_found=str(args.get("not_found", "abort")),
            )
        return engine.browser_har_clear()
    if name == "browser_mock":
        if args["action"] == "clear":
            return engine.browser_mock_clear(args.get("rule_id"))
        url = str(args.get("url") or "")
        if not url:
            raise UsageError("browser mock add needs url")
        return engine.browser_mock_add(
            url,
            status=int(args.get("status", 200)),
            body=str(args.get("body", "")),
            headers=dict(args.get("headers") or {}),
            abort=bool(args.get("abort", False)),
        )
    if name == "browser_pages":
        action = str(args.get("action", "list"))
        if action == "list":
            return engine.browser_pages()
        page_id = str(args.get("page_id") or "")
        if not page_id:
            raise UsageError(f"browser page {action} needs page_id")
        if action == "select":
            return engine.browser_page_select(page_id)
        return engine.browser_page_close(page_id)
    if name == "browser_trace":
        if args["action"] == "start":
            return engine.browser_trace_start()
        path = str(args.get("path") or "")
        if not path:
            raise UsageError("browser trace stop needs path")
        return engine.browser_trace_stop(path)
    if name == "resolve":
        # Engine.resolve may land soon; call through getattr so MCP stays ahead of the method.
        result = getattr(engine, "resolve")(args["target"])  # noqa: B009
        return _dump(result)
    if name == "configure":
        if "agent_response" in args:
            if not isinstance(args["agent_response"], bool):
                raise UsageError("agent_response must be a boolean")
            # This flag belongs to the server, not the platform/runtime Engine interface.
            setattr(engine, "_mcp_agent_response", args["agent_response"])  # noqa: B010
        if "text" in args:
            if not isinstance(args["text"], bool):
                raise UsageError("text must be a boolean")
            setattr(engine, "_mcp_text", args["text"])  # noqa: B010 - belongs to the server
        if "with_image" in args:
            engine._default_with_image = args["with_image"]
            engine._with_image_unset = False
        if "app_logs" in args:
            engine.config.logs.enabled = bool(args["app_logs"])
        # Every log field set here is recorded as a SESSION field, which is what makes it beat a
        # stored per-app preference. An agent asking for 60 lines while chasing a library must get
        # 60 even on an app whose remembered preference says 20 — otherwise this tool quietly does
        # nothing for exactly the apps that use the persisted one.
        for arg, field in (
            ("app_log_levels", "levels"),
            ("app_log_limit", "limit"),
            ("app_log_per_tag", "per_tag"),
            ("app_log_ignore_tags", "deny_tags"),
            ("app_log_keep_tags", "keep_tags"),
            ("app_log_only_tags", "only_tags"),
        ):
            if arg not in args:
                continue
            if field in {"deny_tags", "keep_tags", "only_tags"}:
                value: Any = [str(tag) for tag in (args[arg] or []) if str(tag).strip()]
            elif field == "levels":
                value = str(args[arg])
            else:
                value = int(args[arg])
            setattr(engine.config.logs, field, value)
            engine._session_log_fields.add(field)
        configured = {
            "ok": True,
            "with_image": getattr(engine, "_default_with_image", None),
            "app_logs": engine.config.logs.enabled,
            "app_log_levels": engine.config.logs.levels,
            "app_log_limit": engine.config.logs.limit,
            "app_log_per_tag": engine.config.logs.per_tag,
            "app_log_ignore_tags": list(engine.config.logs.deny_tags),
            "app_log_keep_tags": list(engine.config.logs.keep_tags),
            "app_log_only_tags": list(engine.config.logs.only_tags),
        }
        if "text" in args:
            configured["text"] = args["text"]
        if "agent_response" in args or getattr(engine, "_mcp_agent_response", False):
            configured["agent_response"] = getattr(engine, "_mcp_agent_response", False)
        return configured
    raise AuaError(f"unknown tool '{name}'", code="usage")


def _icon_block(
    engine: Engine, payload: dict[str, Any], fingerprint: str | None,
) -> types.ImageContent | None:
    """Include optional hints without letting a rendering failure invalidate an action."""
    frame, pixels = engine._last_analyze_result, engine._last_analyze_image
    if frame is None or pixels is None:
        return None
    with contextlib.suppress(Exception):
        from .icon_sheet import render_icon_sheet

        rendered = render_icon_sheet(frame, pixels, payload, fingerprint=fingerprint)
        if rendered is not None:
            png, tiles = rendered
            image = types.ImageContent(
                type="image", mimeType="image/png", data=base64.b64encode(png).decode("ascii"),
            )
            payload["icon_sheet"] = {"tiles": tiles, "hint": "Use element IDs to act."}
            return image
    return None


def _image_block(name: str, payload: Any) -> types.ImageContent | None:
    """Return the picture a tool was asked for as an inline image block, when there is one.

    This handles full pictures. Opt-in icon previews use :func:`_icon_block`. The frame an
    analyze or action saved stays a path in `meta.raw_image` (over `aua mcp --http` also
    `meta.raw_image_url`, see :func:`_link_frames`), opened only when the caller wants it.
    """
    if not isinstance(payload, dict):
        return None
    path: str | None = None
    if name == "screenshot" and payload.get("ok"):
        path = payload.get("detail")
    elif name == "capture_sheet" and payload.get("ok"):
        path = payload.get("path")
    elif name == "session_walk":
        path = ((payload.get("overview") or {}).get("meta") or {}).get("raw_image")
    elif name == "preview_render" and payload.get("ok"):
        # The first rendered preview is visible to vision-capable clients immediately;
        # every additional PNG/tree remains addressable in the artifact list.
        previews = payload.get("previews") or []
        if previews and isinstance(previews[0], dict):
            path = previews[0].get("imagePath")
    if not path:
        return None
    try:
        data = base64.b64encode(Path(path).read_bytes()).decode("ascii")
    except OSError:
        return None
    return types.ImageContent(type="image", data=data, mimeType="image/png")


def _link_frames(engine: Engine, payload: Any) -> bool:
    """Over `aua mcp --http`, give every `meta` that names a saved frame a one-time URL for it.

    The path names a file on this machine, which the caller cannot open. Runs on the payload
    as it leaves, after projection and journaling, so the URL is never trimmed or stored.
    """
    public_url = os.environ.get(PUBLIC_URL_ENV)
    workspace = os.environ.get(WORKSPACE_ENV)
    if not public_url or not workspace:
        return False
    linked = False
    if isinstance(payload, dict) and payload.get("action") == "session-walk":
        recording = payload.get("recording") or {}
        path = recording.get("video_path")
        if isinstance(path, str) and path.endswith(".mp4"):
            with contextlib.suppress(OSError, ValueError):
                link = create_download_link(
                    downloads_dir(engine.config), Path(workspace), path, public_url,
                )
                recording["video_url"] = link["url"]
                linked = True
    pending = [payload]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        if not isinstance(node, dict):
            continue
        pending.extend(node.values())
        meta = node.get("meta")
        if not isinstance(meta, dict):
            continue
        for key in ("raw_image", "annotated_image"):
            path = meta.get(key)
            if not isinstance(path, str):
                continue
            url = create_frame_link(
                downloads_dir(engine.config),
                frames_dir(engine.config),
                Path(workspace),
                path,
                public_url,
            )
            if url:
                meta[f"{key}_url"] = url
                linked = True
    return linked


def _agent_response_context(engine: Engine) -> dict[str, Any]:
    """Copy held context without connecting, reading a device, or consulting old results."""
    device = getattr(engine, "_device", None)
    return {
        "platform": engine.platform.name,
        "target_id": (
            getattr(device, "serial", None)
            or getattr(engine, "_lease_serial", None)
            or engine.config.device.serial
        ),
        "owner": (
            getattr(engine, "_lease_owner_resolved", None) or getattr(engine, "_lease_owner", None)
        ),
        # Capture tools also return session_id, but that names a buffer, never the goal.
        "session_id": getattr(engine, "_session_id", None),
        "cache_dir": str(engine.config.cache.dir),
    }


def _agent_response(
    engine: Engine,
    name: str,
    payload: Any,
    image: types.ImageContent | None,
    *,
    exit_code: int | None = None,
    transport_error: bool = False,
) -> types.CallToolResult:
    """Adapt this call's result; image selection happens against the original payload."""
    from .agent_results import normalize_result

    normalized = normalize_result(
        payload,
        command=name,
        context=_agent_response_context(engine),
        exit_code=exit_code,
        transport_error=transport_error,
    )
    blocks: list[types.ContentBlock] = [
        types.TextContent(type="text", text=json.dumps(normalized, ensure_ascii=False))
    ]
    if image is not None:
        blocks.append(image)
    return types.CallToolResult(
        content=blocks, structuredContent=normalized, isError=not normalized["ok"]
    )


# --------------------------------------------------------------------------- server


@dataclass(frozen=True)
class _McpStartedTarget:
    target: TargetRef
    instance_token: str
    expected_pid: int | None
    config: Config
    platform: PlatformAdapter


# A native id and an owner label can both be reused. Retain the exact adapter/configuration
# and boot token from startup; no exit path may widen this to target-id or owner-wide stop.
_MCP_STARTED_TARGETS: dict[tuple[int, str, str], _McpStartedTarget] = {}
_LEASE_FREE_TOOLS = frozenset(
    {
        "development_tool", "development_tools_status", "development_tools_setup",
        "development_tools_catalogue", "preview_list", "preview_render",
        "preview_inspect", "preview_check", "journey_validate", "journey_start",
        "journey_status", "journey_record",
        "credential_request",
        "desktop_access",
        "ios_device_setup",
        "report_guide",
        "report_player",
        "report_publish",
        "app_log_prefs_get",
        "app_log_prefs_set",
        "capabilities",
        "capture_explain",
        "capture_export",
        "capture_last",
        "capture_sheet",
        "capture_status",
        "configure",
        "emulator_list",
        "emulator_start",
        "emulator_status",
        "emulator_stop",
        "flow_delete",
        "host_status",
        "flow_list",
        "flow_save",
        "flow_show",
        "job_cancel",
        "job_list",
        "job_status",
        "job_wait",
        "knowledge_add",
        "knowledge_list",
        "knowledge_stale",
        "prepare_answer",
        "prepare_discard",
        "prepare_list",
        "prepare_show",
        "prepare_start",
        "list_devices",
        "map_audit",
        "map_find",
        "policy_status",
        "reconcile_apply",
        "reconcile_plan",
        "reconcile_rollback",
        "reconcile_status",
        "reconcile_submit",
        "session_candidate_flow",
        "session_start",
        "session_progress",
        "session_review",
        "teardown_status",
        "teardown_run",
        "teardown_discard",
        "virtual_target_create",
        "virtual_target_delete",
        "virtual_target_list",
        "virtual_target_provision",
        "virtual_target_reclaim",
        "virtual_target_start",
        "virtual_target_status",
        "virtual_target_stop",
    }
)


def _track_mcp_target(engine: Engine, result: Any) -> None:
    if not isinstance(result, dict):
        return
    target_id = result.get("target_id") or result.get("serial")
    token = (
        result.get("instance_token")
        or result.get("virtual_target_instance_token")
        or result.get("instance")
    )
    if not isinstance(target_id, str) or not isinstance(token, str) or not token:
        return  # No exact ownership proof: never manufacture a broad cleanup request.
    selected = engine.platform
    _MCP_STARTED_TARGETS[(id(selected), target_id, token)] = _McpStartedTarget(
        target=TargetRef(selected.name, target_id),
        instance_token=token,
        expected_pid=result.get("pid") if isinstance(result.get("pid"), int) else None,
        config=engine.config.model_copy(deep=True),
        platform=selected,
    )


def _forget_mcp_targets(engine: Engine, target_ids: list[Any]) -> None:
    for key, started in list(_MCP_STARTED_TARGETS.items()):
        if started.platform is engine.platform and started.target.target_id in target_ids:
            del _MCP_STARTED_TARGETS[key]


def cleanup_mcp_emulators(
    cache_dir: str | Path | None = None,
    *,
    platform: Any | None = None,
    lease_registry_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Stop only exact owned boots, through their original Engine strategy.

    Optional arguments filter the historical cleanup surface; they never substitute another
    platform or configuration for a tracked boot. Failed cleanup remains retryable at atexit.
    """
    from . import leases

    stopped: list[str] = []
    preserved: list[str] = []
    caller = leases.owner_caller(leases.resolve_owner()) or {}
    caller_process = (caller.get("pid"), caller.get("started"))
    for key, started in list(_MCP_STARTED_TARGETS.items()):
        if platform is not None and started.platform is not platform:
            continue
        if cache_dir is not None and Path(started.config.cache.dir) != Path(cache_dir):
            continue
        registry = started.config.lease.registry_dir or started.config.cache.dir
        if lease_registry_dir is not None and Path(registry) != Path(lease_registry_dir):
            continue
        ser = started.target.target_id
        lease = leases.read_lease(registry, started.target)
        lease_process = (
            lease.get("owner_pid") if lease else None,
            lease.get("owner_started") if lease else None,
        )
        if lease is not None and (
            leases.pending_handoff(lease)
            or (lease_process != (None, None) and lease_process != caller_process)
        ):
            # The orchestrator may have handed the running emulator to a child. Its lifecycle
            # safety net must not tear down a device that now has a different live agent.
            preserved.append(ser)
            del _MCP_STARTED_TARGETS[key]
            continue
        try:
            cleanup_engine = Engine(started.config, platform=started.platform)
            out = cleanup_engine.virtual_target_stop_instance(
                started.instance_token,
                expected_pid=started.expected_pid,
                owner=leases.resolve_owner(),
                requested_by="mcp-exit-cleanup",
            )
        except Exception:
            preserved.append(ser)
            continue
        stopped.extend(out.get("stopped_target_ids", []))
        preserved.extend(out.get("preserved_target_ids", []))
        del _MCP_STARTED_TARGETS[key]
    return {
        "ok": True,
        "action": "mcp-emulator-cleanup",
        "stopped": stopped,
        "preserved": preserved,
    }


def build_server(
    engine: Engine,
    *,
    tool_profile: ToolProfile | str = ToolProfile.full,
    on_engine_change: Callable[[Engine], None] | None = None,
) -> Server:
    """Build a low-level MCP :class:`Server` bound to ``engine`` (for stdio + tests).

    ``session_start`` with another ``platform`` replaces the Engine; ``on_engine_change`` hears
    of the new one so its owner can close it.
    """
    profile = ToolProfile(tool_profile)
    remote = bool(os.environ.get(PUBLIC_URL_ENV))
    desktop = not remote and not os.environ.get(WORKSPACE_ENV)
    extra = REMOTE_FILES_INSTRUCTION if remote else DESKTOP_INSTRUCTION if desktop else ""
    definitions = _tool_definitions()
    # The personal Chrome shortcut is explicit and local. Keep a copy of
    # the previous web options so a later isolated session cannot inherit it.
    restore_web: dict[str, Any] | None = None
    prepared: Config | None = None
    if profile is ToolProfile.compact:
        definitions = [tool for tool in definitions if tool.name in COMPACT_WEB_TOOLS]
        for tool in definitions:
            properties = dict(tool.inputSchema.get("properties", {}))
            for key, help_text in COMPACT_FIELD_HELP.items():
                if key in properties:
                    properties[key] = {**properties[key], "description": help_text}
            if tool.description:
                tool.description = tool.description.removesuffix(_OBSERVATION_HELP)
            if tool.name in _CONTEXT_TOOLS:
                tool.description = (tool.description or "") + " Changes include a fresh page read."
            if tool.name in _OBSERVATION_TOOL_NAMES | _CONTEXT_TOOLS | {"analyze_screen", "flow_run"}:
                properties["full_result"] = {
                    "type": "boolean", "description": "Use the regular response.",
                }
            tool.inputSchema = {**tool.inputSchema, "properties": properties}
        instructions = (COMPACT_INSTRUCTIONS + " " + extra).rstrip()
    elif profile is ToolProfile.mac:
        definitions = [tool for tool in definitions if tool.name in MAC_TOOLS]
        for tool in definitions:
            properties = {
                key: value for key, value in tool.inputSchema.get("properties", {}).items()
                if key not in MAC_HIDDEN_FIELDS
            }
            tool.inputSchema = {**tool.inputSchema, "properties": properties}
            if tool.description:
                tool.description = tool.description.removesuffix(_OBSERVATION_HELP)
        instructions = (MAC_INSTRUCTIONS + " " + extra).rstrip()
    elif profile is ToolProfile.web:
        definitions = [tool for tool in definitions if tool.name in WEB_TOOL_NAMES]
        instructions = (WEB_INSTRUCTIONS + " " + extra).rstrip()
    else:
        instructions = render_mcp_instructions(remote=remote, desktop=desktop)
    if not desktop:
        definitions = [t for t in definitions if t.name not in {"desktop_access", "companion_status", "ios_device_setup"}]
    if remote:
        # Served by `aua mcp --http`: the caller is on another machine, so files travel through
        # one-time links, and a dialog on this machine's desktop would reach nobody.
        definitions = [tool for tool in definitions if tool.name != "credential_request"]
        definitions += [upload_tool_definition(), download_tool_definition()]
    listed_names = frozenset(tool.name for tool in definitions)
    engine.capture_service_start()
    server: Server = Server(SERVER_NAME, version=__version__, instructions=instructions)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return definitions

    @server.call_tool()
    async def call_tool(
        name: str, arguments: dict[str, Any]
    ) -> list[types.ContentBlock] | types.CallToolResult:
        nonlocal engine, restore_web, prepared
        if (profile is not ToolProfile.full or remote or not desktop) and name not in listed_names:
            # A stale client may still send a tool cached from the full catalogue. Refuse
            # before dispatch, since the SDK cannot schema-validate an unlisted tool.
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=json.dumps(
                            {
                                "error": {
                                    "code": "tool_profile_unavailable",
                                    "message": f"Tool {name!r} is not in the {profile.value!r} profile; "
                                    "restart with --tool-profile full to use the full catalogue.",
                                }
                            }
                        ),
                    )
                ],
                isError=True,
            )
        if remote:
            from .mcp_remote import confine

            try:
                arguments = confine(name, arguments or {}, engine.config)
            except AuaError as err:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=json.dumps(err.to_dict()))],
                    isError=True,
                )
        start_args = arguments or {}
        if name == "session_start" and "desktop_fallback" in start_args and (
            not desktop or start_args.get("platform") != "chrome"
            or type(start_args["desktop_fallback"]) is not bool
        ):
            approval_error = UsageError("Desktop fallback requires approved local Chrome.")
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=json.dumps(approval_error.to_dict()))],
                isError=True,
            )
        if name == "session_start" and (
            start_args.get("platform") or start_args.get("url") or restore_web is not None
        ):
            try:
                if restore_web is not None and not start_args.get("platform"):
                    raise UsageError(
                        "Choose a platform after a Chrome session.",
                        hint="Use web for normal browsing or chrome with fresh approval.",
                    )
                chosen = str(start_args.get("platform") or engine.config.device.platform)
                previous = restore_web
                if chosen == "chrome":
                    if not desktop:
                        raise UsageError("Chrome attachment is local only.")
                    if previous is None:
                        previous = dict(engine.config.platforms.get("web") or {})
                use_prepared = prepared is not None and start_args.get("platform") == prepared.device.platform
                switched = _engine_for_platform(
                    engine, chosen, url=start_args.get("url"), restore_web=restore_web,
                    prepared=prepared if use_prepared else None,
                )
                if use_prepared:
                    prepared = None
            except AuaError as err:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=json.dumps(err.to_dict()))],
                    isError=True,
                )
            if switched is not engine:
                restore_web = previous if chosen == "chrome" else None
                engine = switched
                if on_engine_change is not None:
                    on_engine_change(engine)
        if name == "session_start":
            try:
                moved = _engine_for_target(engine, start_args)
            except AuaError as err:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=json.dumps(err.to_dict()))],
                    isError=True,
                )
            if moved is not engine:
                engine = moved
                if on_engine_change is not None:
                    on_engine_change(engine)
        if name in {"credential_request", "desktop_access", "companion_status", "ios_device_setup"}:
            import anyio

            # Local setup has its own device transaction. Keep dialogs and Xcode work
            # outside the live session turn and off the server event loop.
            try:
                if name == "credential_request":
                    result = await anyio.to_thread.run_sync(_request_credential, dict(arguments or {}))
                else:
                    result = await anyio.to_thread.run_sync(_dispatch, engine, name, dict(arguments or {}))
                    if name == "ios_device_setup" and start_args.get("activate"):
                        # Use the verified adapter result, never reopen a caller-controlled path.
                        prepared = Config.model_validate({
                            "device": {"platform": "ios-device", "serial": result["device"]},
                            "platforms": {"ios-device": result["platform_options"]},
                        })
                        result["mcp_next"] = 'session_start(platform="ios-device", goal="...")'
            except AuaError as err:
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=json.dumps(err.to_dict()))],
                    isError=True,
                )
            return types.CallToolResult(
                content=[
                    types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))
                ],
                isError=name == "credential_request" and not result.get("ok", False),
            )
        from . import journal as journal_mod
        from .coaching import emitted_fingerprint

        args_in = dict(arguments or {})
        with_icons = args_in.pop("with_icons", False) is True and name in _ICON_TOOLS
        icon_image: types.ImageContent | None = None
        previous_frame = engine._last_analyze_result if with_icons else None
        if with_icons and name in _POST_ACTION_WAIT_TOOLS:
            args_in.setdefault("with_image", False)
        compact = (
            profile is ToolProfile.compact
            and not args_in.pop("full_result", False)
            and not {"observe_fields", "observe_meta"}.intersection(args_in)
            and name in _OBSERVATION_TOOL_NAMES | _CONTEXT_TOOLS | {"analyze_screen", "flow_run"}
        )
        journal_args = dict(args_in)
        phase_done = args_in.pop("phase_done", None)
        expected_error_code = args_in.pop("expect_error", None)
        annotation_warnings: list[dict[str, Any]] = []
        invocation_id = uuid.uuid4().hex
        started_at = time.monotonic()
        payload: Any = None

        # One MCP tool call is one caller turn. Keep it open through folded waits and response
        # decoration so the report can compare the fingerprint actually returned to the caller.
        engine.open_caller_turn()

        def journal_call(*, ok: bool, error: dict[str, Any] | None = None) -> None:
            from . import leases

            device = getattr(engine, "_device", None)
            serial = getattr(device, "serial", None) or getattr(
                engine.config.device, "serial", None
            )
            session_id = (
                (
                    payload.get("session_id")
                    if name.startswith("session_") and isinstance(payload, dict)
                    else None
                )
                or args_in.get("session_id")
                or getattr(engine, "_session_id", None)
            )
            # Capture readers also return a session_id, but it names their rolling buffer.
            # Preserve that response metadata without mistaking it for the active goal.
            extra: dict[str, Any] = {"invocation_id": invocation_id}
            if session_id:
                extra["session_id"] = str(session_id)
            if isinstance(expected_error_code, str) and expected_error_code:
                extra["expected_error_code"] = expected_error_code
                extra["expected_error_matched"] = (
                    isinstance(error, dict) and error.get("code") == expected_error_code
                )
            with contextlib.suppress(Exception):
                journal_mod.record(
                    cache_dir=engine.config.cache.dir,
                    serial=serial,
                    platform=engine.platform.name,
                    source="mcp",
                    cmd=name,
                    args=journal_args,
                    ok=ok,
                    duration_ms=(time.monotonic() - started_at) * 1000.0,
                    result=payload,
                    error=error,
                    extra=extra,
                    owner=leases.resolve_owner(
                        getattr(engine, "_lease_owner_resolved", None)
                        or getattr(engine, "_lease_owner", None)
                    ),
                )

        def observation_view() -> Projection | None:
            spec = args_in.get("observe_fields")
            if spec is None:
                spec = getattr(engine.config.output, "observation_fields", None)
            meta_spec = args_in.get("observe_meta")
            if meta_spec is None:
                meta_spec = getattr(engine.config.output, "observation_meta", None)
            return Projection.for_observation(spec, meta=meta_spec, fmt=OutputFormat.json)

        # The text form chooses for itself what is worth a word, so it needs the whole screen.
        as_text = getattr(engine, "_mcp_text", profile is ToolProfile.mac) and not getattr(
            engine, "_mcp_agent_response", False
        )

        def prepare_response(result: Any) -> Any:
            from .coaching import decorate_result

            result = publish_ids(result)
            result = decorate_result(
                engine,
                name,
                result,
                args=args_in,
                current_recorded=False,
                invocation_id=invocation_id,
                duration_ms=(time.monotonic() - started_at) * 1000.0,
            )
            # Trim the folded observation the same way the CLI does. Applied here, at the one
            # boundary every tool returns through, rather than at ~40 `_dump` sites — and via the
            # shared helper, because these two surfaces had already drifted once: MCP was
            # returning every field of every element on every action while the CLI trimmed.
            if (
                isinstance(result, dict) and not compact and not as_text
                and name in _OBSERVATION_TOOL_NAMES
            ):
                result = trim_observation_payload(result, observation_view(), fmt=OutputFormat.json)
            if annotation_warnings and isinstance(result, dict):
                result["annotation_warnings"] = annotation_warnings
            return result

        try:
            if isinstance(phase_done, dict):
                try:
                    _engine_method(engine, "session_mark_phase")(
                        str(phase_done.get("id") or ""),
                        str(phase_done.get("evidence") or ""),
                    )
                except (AuaError, OSError, ValueError) as err:
                    if isinstance(err, AuaError):
                        raw = err.to_dict().get("error")
                        warning = dict(raw) if isinstance(raw, dict) else {"message": str(err)}
                    else:
                        warning = {"code": "annotation_failed", "message": str(err)}
                    warning["annotation"] = "phase_done"
                    annotation_warnings.append(warning)
            # The long-lived MCP Engine may already cache a Device from a previous tool call.
            # Revalidate and fence that lease before any new dispatch can touch it.
            if name not in _LEASE_FREE_TOOLS:
                engine.begin_device_use()
            _validate_until(name, args_in)
            changed_context = name in ("browser_proxy", "browser_har") or (
                name == "browser_pages" and args_in.get("action") in ("select", "close")
            ) or (
                name == "browser_storage"
                and args_in.get("action") in ("import", "clear", "cache_clear", "reset")
            )
            context_started_ms = int(time.time() * 1000) if changed_context else None
            payload = _dispatch(engine, name, args_in)
            if (
                context_started_ms is not None and profile is ToolProfile.compact
                and isinstance(payload, dict) and payload.get("ok")
            ):
                _observe_context_change(engine, payload, since_ms=context_started_ms)
            payload = _fold_action_until(engine, name, args_in, payload)
            # Projection can strip the fingerprint. Preserve the final frame identity
            # before trimming, but use only handles that survived in the actual response.
            fingerprint = emitted_fingerprint(payload) if with_icons else None
            payload = prepare_response(payload)
            if isinstance(payload, dict):
                from .observation_contract import prioritize_action

                payload = compact_result(payload) if compact else prioritize_action(payload)
                if with_icons and engine._last_analyze_result is not previous_frame:
                    icon_image = _icon_block(engine, payload, fingerprint)
            words = None
            if as_text and isinstance(payload, dict):
                from .screen_text import render_text

                words = render_text(payload, mcp=True)
            text = words or json.dumps(
                payload, ensure_ascii=False, separators=(",", ":") if compact else None
            )
        except AuaError as err:
            envelope = err.to_dict()
            error = envelope.get("error")
            # An uncertain mutation may already have taken effect. Its forced observation
            # is caller evidence too: publish/project it without replaying the action or
            # running a success-bound predicate. Decoration remains best effort so a
            # bookkeeping problem cannot replace the primary no-retry error.
            attached = error.get("result") if isinstance(error, dict) else None
            emitted_error_result: Any = None
            if isinstance(error, dict) and isinstance(attached, dict):
                payload = publish_ids(attached)
                with contextlib.suppress(Exception):
                    payload = prepare_response(payload)
                error["result"] = payload
                emitted_error_result = payload
            elif isinstance(error, dict) and isinstance(error.get("observation"), dict):
                # The error already read the screen. Publish that evidence without
                # success decoration: artifact policies there can acquire another screenshot.
                payload = publish_ids({"observation": error["observation"]})
                if error.get("code") == "selector_not_found":
                    from .agent_results import normalize_result
                    from .observation_contract import build_observation_contract

                    # Selector misses carry a full frame for transport projection. Other
                    # errors already prepared their evidence and must retain its metadata.
                    recovery = payload["observation"]
                    metadata = recovery.get("meta")
                    original_contract = (
                        metadata.get("observation_contract") if isinstance(metadata, dict) else None
                    )
                    if not isinstance(original_contract, dict):
                        original_contract = build_observation_contract(recovery, command=name)
                    with contextlib.suppress(Exception):
                        payload = trim_observation_payload(
                            payload, observation_view(), fmt=OutputFormat.json
                        )
                    recovery = payload["observation"]
                    if isinstance(recovery.get("meta"), dict):
                        # Recalculate visibility after projection while retaining any producer
                        # refusal whose underlying caveat the requested fields might omit.
                        recovery["meta"]["observation_contract"] = normalize_result(
                            {"observation": recovery, "observation_contract": original_contract},
                            command=name,
                        )["observation_contract"]
                error["observation"] = payload["observation"]
                emitted_error_result = payload
            journal_call(ok=False, error=error if isinstance(error, dict) else None)
            engine.close_caller_turn(emitted_fingerprint(emitted_error_result))
            _link_frames(engine, envelope)
            error_blocks: list[types.ContentBlock] = [
                types.TextContent(type="text", text=json.dumps(envelope, ensure_ascii=False))
            ]
            if getattr(engine, "_mcp_agent_response", False):
                return _agent_response(engine, name, envelope, None, exit_code=int(err.exit_code))
            if isinstance(error, dict) and error.get("retry_safe") is False:
                return types.CallToolResult(content=error_blocks, isError=True)
            return error_blocks
        except Exception as err:
            journal_call(ok=False, error={"code": "error", "message": str(err)})
            engine.close_caller_turn()
            if getattr(engine, "_mcp_agent_response", False):
                return _agent_response(
                    engine,
                    name,
                    {"error": {"code": "internal_error", "message": str(err)}},
                    None,
                    exit_code=1,
                    transport_error=True,
                )
            raise
        finally:
            engine.release_device_use()
        engine.close_caller_turn(emitted_fingerprint(payload))
        journal_call(ok=not (isinstance(payload, dict) and payload.get("ok") is False))
        if _link_frames(engine, payload):
            text = json.dumps(payload, ensure_ascii=False)
        blocks: list[types.ContentBlock] = [types.TextContent(type="text", text=text)]
        image = icon_image or _image_block(name, payload)
        if getattr(engine, "_mcp_agent_response", False):
            return _agent_response(engine, name, payload, image)
        if image is not None:
            blocks.append(image)
        if name == "session_walk" and isinstance(payload, dict) and payload.get("ok") is False:
            return types.CallToolResult(content=blocks, isError=True)
        return blocks

    return server


def build_default_engine(config: Config | None = None) -> Engine:
    """Build an :class:`Engine` from an effective config (device connects lazily).

    ``aua mcp`` has already resolved global ``--config``/``--profile``/CLI overrides.  Accepting
    that object here keeps the stdio server on the same effective configuration instead of
    silently doing a second, context-free discovery pass.
    """
    return Engine(config if config is not None else load_config())


def run_stdio(
    config: Config | None = None, *, tool_profile: ToolProfile | str = ToolProfile.full
) -> None:
    """Run the MCP server over stdio — the entry point used by ``aua mcp``."""
    import atexit
    import contextlib

    import anyio
    from mcp.server.stdio import stdio_server

    profile = ToolProfile(tool_profile)  # Validate before constructing any runtime services.
    if os.environ.get(PUBLIC_URL_ENV):
        from . import leases

        # Every HTTP session is a child of one server; each must lease as its own agent.
        os.environ[leases.OWNER_PID_ENV] = str(os.getpid())
    engines = [build_default_engine(config)]
    server = build_server(engines[0], tool_profile=profile, on_engine_change=engines.append)
    # If the MCP client disconnects without emulator_stop, tear down what we started.
    atexit.register(
        cleanup_mcp_emulators,
        engines[0].config.cache.dir,
        lease_registry_dir=engines[0].config.lease.registry_dir,
    )

    async def _serve() -> None:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())

    from . import companions

    discovery = companions.start_background()
    try:
        anyio.run(_serve)
    finally:
        discovery.set()
        engine = engines[-1]
        with contextlib.suppress(Exception):
            from .jobs import manager_for

            manager_for(engine).shutdown()
        with contextlib.suppress(Exception):
            engine.close()
        for used in engines:
            with contextlib.suppress(Exception):
                cleanup_mcp_emulators(
                    used.config.cache.dir,
                    platform=used.platform,
                    lease_registry_dir=used.config.lease.registry_dir,
                )


__all__ = [
    "SERVER_NAME",
    "build_default_engine",
    "build_server",
    "cleanup_mcp_emulators",
    "run_stdio",
]
