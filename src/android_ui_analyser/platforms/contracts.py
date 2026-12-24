"""Structural contracts for platform and per-target capabilities.

Capability discovery is part of AUA's public plugin boundary. A string in an adapter's
``capabilities`` set is therefore a promise, not documentation: this module describes which
object owns that promise and which members must exist before shared code may invoke it.

Host-wide optional services keep their larger contracts in :mod:`platforms.services`; importing
that catalogue here would create an unnecessary cycle, so :class:`PlatformAdapter` combines the
two catalogues when resolving a service.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from inspect import getattr_static
from typing import Any


class CapabilityScope(StrEnum):
    """The object on which a capability's structural members live."""

    ADAPTER = "adapter"
    RUNTIME = "runtime"
    SERVICE = "service"


@dataclass(frozen=True)
class CapabilitySpec:
    """One stable platform capability and its complete callable/data surface."""

    name: str
    scope: CapabilityScope
    members: frozenset[str]
    inherited_defaults: frozenset[str] = frozenset()


def _spec(
    name: str,
    scope: CapabilityScope,
    *members: str,
    inherited_defaults: tuple[str, ...] = (),
) -> CapabilitySpec:
    return CapabilitySpec(
        name=name,
        scope=scope,
        members=frozenset(members),
        inherited_defaults=frozenset(inherited_defaults),
    )


# Per-target operations. The runtime is deliberately split into focused surfaces so a platform
# can ship hierarchy/input first and explicitly refuse features it cannot support.
RUNTIME_CAPABILITIES: dict[str, CapabilitySpec] = {
    "ui.target_tap": _spec("ui.target_tap", CapabilityScope.RUNTIME, "click_element"),
    "ui.files": _spec("ui.files", CapabilityScope.RUNTIME, "set_files"),
    "ui.mouse_click": _spec("ui.mouse_click", CapabilityScope.RUNTIME, "mouse_click"),
    "ui.save_file": _spec("ui.save_file", CapabilityScope.RUNTIME, "save_file"),
    "ui.item_menu": _spec("ui.item_menu", CapabilityScope.RUNTIME, "show_item_menu"),
    "ui.adjust": _spec("ui.adjust", CapabilityScope.RUNTIME, "adjust"),
    "ui.page_reveal": _spec("ui.page_reveal", CapabilityScope.RUNTIME, "reveal", "reveal_end"),
    "ui.page_choice": _spec("ui.page_choice", CapabilityScope.RUNTIME, "choose_in_page"),
    "app.link_window": _spec("app.link_window", CapabilityScope.RUNTIME, "open_link_in"),
    "ui.page_access": _spec(
        "ui.page_access", CapabilityScope.RUNTIME,
        "page_access_needed", "open_page_access", "close_page_access",
    ),
    "ui.select": _spec("ui.select", CapabilityScope.RUNTIME, "select_option"),
    "ui.scroll_container": _spec(
        "ui.scroll_container", CapabilityScope.RUNTIME, "scroll_container"
    ),
    "ui.list_rows": _spec("ui.list_rows", CapabilityScope.RUNTIME, "list_rows"),
    "device.development_tools": _spec(
        "device.development_tools", CapabilityScope.RUNTIME,
        "execute_development_tool", "restore_development_tool",
        "prepare_development_ui", "restore_development_ui",
    ),
    "ui.query_batch": _spec(
        "ui.query_batch", CapabilityScope.RUNTIME, "find_texts",
        inherited_defaults=("find_texts",),
    ),
    "ui.read_deadline": _spec("ui.read_deadline", CapabilityScope.RUNTIME, "read_deadline"),
    "ui.tree": _spec(
        "ui.tree",
        CapabilityScope.RUNTIME,
        "current_app",
        "display_geometry",
        "window_size",
        "dump_hierarchy",
        inherited_defaults=("display_geometry",),
    ),
    "ui.input": _spec(
        "ui.input",
        CapabilityScope.RUNTIME,
        "click",
        "long_click",
        "send_text",
        "clear_text",
        "send_ime_action",
        "swipe",
        "press",
        "find_text",
    ),
    # A screenshot-only target may accept a pixel tap without any other input verbs.
    "ui.tap_point": _spec("ui.tap_point", CapabilityScope.RUNTIME, "click"),
    "ui.back_gesture": _spec(
        "ui.back_gesture", CapabilityScope.RUNTIME, "back_gesture"
    ),
    "app.attach": _spec("app.attach", CapabilityScope.RUNTIME, "attach_app"),
    "app.directory": _spec(
        "app.directory", CapabilityScope.RUNTIME, "find_app", "list_apps", "select_window"
    ),
    "app.menu": _spec("app.menu", CapabilityScope.RUNTIME, "find_menu", "run_menu"),
    "app.lifecycle": _spec(
        "app.lifecycle",
        CapabilityScope.RUNTIME,
        "launch_app",
        "stop_app",
        "clear_app",
        "grant_permissions",
        "granted_permissions",
        "restore_permissions",
    ),
    "app.files": _spec(
        "app.files",
        CapabilityScope.RUNTIME,
        "read_app_file",
        "write_app_file",
        "remove_app_files",
    ),
    "app.links": _spec("app.links", CapabilityScope.RUNTIME, "open_link", "query_uri_handlers"),
    "device.keyboard": _spec(
        "device.keyboard",
        CapabilityScope.RUNTIME,
        "hide_keyboard",
        "keyboard_visible",
        "erase_chars",
    ),
    "device.clipboard": _spec(
        "device.clipboard",
        CapabilityScope.RUNTIME,
        "set_clipboard",
        "get_clipboard",
        "paste",
    ),
    "device.location": _spec("device.location", CapabilityScope.RUNTIME, "set_location"),
    "device.orientation": _spec(
        "device.orientation", CapabilityScope.RUNTIME, "set_orientation", "get_orientation"
    ),
    "device.airplane": _spec(
        "device.airplane", CapabilityScope.RUNTIME, "set_airplane_mode", "get_airplane_mode"
    ),
    "device.media": _spec(
        "device.media",
        CapabilityScope.RUNTIME,
        "media_directory",
        "add_media",
        "remove_added_media",
    ),
    "device.recording": _spec(
        "device.recording",
        CapabilityScope.RUNTIME,
        "active_recording",
        "clear_failed_recording_state",
        "failed_recording_start",
        "recording_destination",
        "start_recording",
        "stop_recording",
        "discard_recording",
        "recording_is_inert",
        inherited_defaults=("recording_is_inert", "clear_failed_recording_state", "failed_recording_start"),
    ),
    "device.recording.recovery": _spec(
        "device.recording.recovery",
        CapabilityScope.RUNTIME,
        "archive_stale_recording",
        "recording_path_is_unrecoverable",
        inherited_defaults=("recording_path_is_unrecoverable",),
    ),
    "device.recording.timeline": _spec(
        "device.recording.timeline",
        CapabilityScope.RUNTIME,
        "recording_metadata",
    ),
    "device.clock": _spec(
        "device.clock",
        CapabilityScope.RUNTIME,
        "set_clock",
        "get_clock_ms",
        "utc_offset_minutes",
    ),
    "device.accessibility": _spec("device.accessibility", CapabilityScope.RUNTIME, "a11y_action"),
    "device.touch": _spec(
        "device.touch", CapabilityScope.RUNTIME, "click_once", "touch_down", "touch_up"
    ),
    "device.drag": _spec("device.drag", CapabilityScope.RUNTIME, "drag"),
    "device.proxy": _spec(
        "device.proxy",
        CapabilityScope.RUNTIME,
        "set_http_proxy",
        "reverse_port",
        "remove_reverse_port",
    ),
    "device.shell": _spec("device.shell", CapabilityScope.RUNTIME, "run_read_only_shell"),
    "browser.storage": _spec(
        "browser.storage",
        CapabilityScope.RUNTIME,
        "browser_storage",
        "browser_storage_export",
        "browser_storage_import",
        "browser_storage_clear",
        "browser_cache_clear",
        "browser_reset",
    ),
    "browser.network": _spec(
        "browser.network",
        CapabilityScope.RUNTIME,
        "browser_network_status",
        "browser_set_offline",
        "browser_set_throttle",
        "browser_set_cors",
        "browser_clear_cors",
        "browser_set_proxy",
        "browser_clear_proxy",
        "browser_har_start",
        "browser_har_stop",
        "browser_har_replay",
        "browser_har_clear",
        "browser_mock_add",
        "browser_mock_clear",
    ),
    "browser.diagnostics": _spec(
        "browser.diagnostics",
        CapabilityScope.RUNTIME,
        "browser_diagnostics",
        "browser_diagnostics_clear",
        "browser_diagnostics_mark",
    ),
    "browser.pages": _spec(
        "browser.pages",
        CapabilityScope.RUNTIME,
        "browser_pages",
        "browser_page_select",
        "browser_page_close",
    ),
    "browser.trace": _spec(
        "browser.trace",
        CapabilityScope.RUNTIME,
        "browser_trace_start",
        "browser_trace_stop",
    ),
    "session.state": _spec(
        "session.state",
        CapabilityScope.RUNTIME,
        "session_state_begin",
        "session_state_finish",
    ),
}


# Operations implemented by the adapter itself rather than its connected runtime.
ADAPTER_CAPABILITIES: dict[str, CapabilitySpec] = {
    "session.initial_link": _spec("session.initial_link", CapabilityScope.ADAPTER, "initial_link"),
    "ui.screenshot": _spec("ui.screenshot", CapabilityScope.ADAPTER, "capture_screenshot"),
    # A watcher's view of a target it does not drive: no runtime is connected, nothing is
    # installed or started on the target, and an agent's automation session is left alone.
    "ui.peek": _spec("ui.peek", CapabilityScope.ADAPTER, "peek_foreground_app", "peek_screenshot"),
    "app.status": _spec("app.status", CapabilityScope.ADAPTER, "installed_app"),
    "app.install": _spec(
        "app.install",
        CapabilityScope.ADAPTER,
        "inspect_app_bundle",
        "installed_app",
        "install_app_bundle",
        "uninstall_app",
    ),
    "device.logs": _spec(
        "device.logs",
        CapabilityScope.ADAPTER,
        "clear_diagnostics",
        "diagnostic_logs",
        "diagnostic_window",
        "mark_diagnostics",
        "recent_logs",
    ),
}


DIRECT_CAPABILITIES: dict[str, CapabilitySpec] = {
    **RUNTIME_CAPABILITIES,
    **ADAPTER_CAPABILITIES,
}


def normalize_capability(name: str) -> str:
    """Canonical spelling shared by declaration, lookup, error, and cache keys."""

    normalized = str(name).strip().lower().replace("-", "_")
    # These names predate the platform contract and described Android's AVD implementation.
    # Keep accepting them without freezing Android vocabulary into API v1.
    if normalized in {"emulator", "virtual_devices"}:
        return "virtual_targets"
    return normalized


def missing_structural_members(
    target: Any,
    members: frozenset[str],
    *,
    default_owner: type[Any] | None = None,
    inherited_defaults: frozenset[str] = frozenset(),
) -> list[str]:
    """Return members that are absent or not callable on *target*.

    The current contracts contain operations only. Keeping this check strict catches the common
    plugin failure where a capability is copied into the declaration but its implementation was
    omitted or set to ``None``.
    """

    missing: list[str] = []
    for name in members:
        if not callable(getattr(target, name, None)):
            missing.append(name)
            continue
        if default_owner is None:
            continue
        try:
            implementation = getattr_static(type(target), name)
            default = getattr_static(default_owner, name)
        except AttributeError:
            continue
        if implementation is default and name not in inherited_defaults:
            missing.append(name)
    return sorted(missing)
