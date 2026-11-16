"""Explicit MCP discovery profiles, independent of platform action dispatch."""

from enum import Enum

from . import CHAT_NAME_INSTRUCTION


class ToolProfile(str, Enum):
    full = "full"
    web = "web"
    compact = "web-compact"


# Deliberately enumerated: new native/admin tools must not silently grow this surface.
# Keep reusable navigation and memory alongside the basic browser interaction loop.
WEB_TOOL_NAMES = frozenset(
    {
        "companion_status",
        "desktop_access",
        "configure",
        "session_start",
        "session_progress",
        "session_walk",
        "session_review",
        "session_finish",
        "analyze_screen",
        "has",
        "tap_and_analyze",
        "input_and_analyze",
        "select_option",
        "upload_and_analyze",
        "clear_and_analyze",
        "swipe_and_analyze",
        "drag_and_analyze",
        "key_and_analyze",
        "scroll_and_analyze",
        "scroll_to_and_analyze",
        "wait_and_analyze",
        "wait_changed_and_analyze",
        "wait_stable_and_analyze",
        "await_and_analyze",
        "expect_and_analyze",
        "screenshot",
        "inspect",
        "open_link_and_analyze",
        "orient",
        "reach",
        "goto",
        "map_find",
        "flow_list",
        "flow_show",
        "flow_run",
        "flow_save",
        "flow_delete",
        "browser_status",
        "browser_logs",
        "browser_storage",
        "browser_network",
        "browser_cors",
        "browser_proxy",
        "browser_har",
        "browser_mock",
        "browser_pages",
        "browser_trace",
        "report_guide",
        "report_player",
        "report_publish",
    }
)

WEB_INSTRUCTIONS = (
    f"{CHAT_NAME_INSTRUCTION} Start with session_start(goal). It "
    "observes once and recommends a verified route, saved flow, or analyzed action. "
    "Use its recommended_call when available. session_walk runs up to four approved "
    "navigation steps or compares two known reversible routes with compare=true. "
    "Analyzed actions already return a fresh "
    "observation and element ids: do not follow them with analyze_screen unless you need "
    "a different view. Put semantic arrival terms in until to fold verification into the "
    "action. For repeated saves use the actual path and status, e.g. "
    "until='net:POST /drafts=201,text:Saved'. Use phase_done on the next call "
    "to acknowledge a goal checkpoint without an extra round trip. Use browser_pages "
    "for tabs/popups and frames, browser_logs for console/page/network diagnostics, and "
    "browser_network/browser_cors/browser_proxy/browser_har/browser_mock for browser "
    "controls. browser_storage values are sensitive and require explicit opt-in. "
    "Call session_finish to restore the starting browser context; session_review "
    "reports caller-visible calls, retries and run health. Unsafe or destructive effects "
    "require explicit authorization. This profile changes tool discovery, not the selected "
    "platform: unsupported adapter operations still fail explicitly. Only listed tools "
    "are available in this process; restart with --tool-profile full for other tools."
)


# Keep the verified action loop, replay, memory and recovery. No new tool becomes
# callable merely by adding it to the full catalogue.
COMPACT_WEB_TOOLS = frozenset({
    "companion_status", "desktop_access",
    "session_start", "session_progress", "session_walk", "session_finish", "session_review",
    "analyze_screen", "inspect", "screenshot", "tap_and_analyze", "input_and_analyze",
    "select_option", "upload_and_analyze", "key_and_analyze", "scroll_and_analyze", "scroll_to_and_analyze",
    "await_and_analyze", "wait_changed_and_analyze", "expect_and_analyze",
    "browser_pages", "browser_logs", "map_find", "goto", "flow_run", "flow_save", "flow_list",
    "flow_show", "browser_status", "browser_storage", "browser_network", "browser_cors",
    "browser_proxy", "browser_har", "browser_mock", "browser_trace",
})

COMPACT_INSTRUCTIONS = (
    f"{CHAT_NAME_INSTRUCTION} "
    "Start once with session_start(platform='web', url=..., goal=...). Prefer verified goto "
    "or flow_run. session_walk takes 1-4 navigation steps or compare=true for two approved "
    "reversible routes. Use a unique id and until='text:Saved,!text:Saving'. For repeats include "
    "the actual request, e.g. 'net:POST /drafts=201,text:Saved'. Only observation_contract."
    "readiness=ready confirms arrival. not_checked means no destination test. "
    "Reuse change, new_controls and fresh reusable ids without "
    "analyze_screen. Never replay uncertain input. Scroll page-down "
    "for later rows, id for a panel. Check browser_issues before browser_logs. Proxy changes "
    "restart the context. Storage values and unsafe actions need approval. Omitted flags "
    "default false except enabled. Pass phase_done on the next call. End with session_finish."
)


# These descriptions otherwise repeat across every tool in the discovery response.
COMPACT_FIELD_HELP = {
    "id": "Latest element id (el:…). For scrolling, the panel or a row inside it.",
    "rid": "Page resource/test id.",
    "stable_key": "Reusable selector fingerprint from the observation.",
    "bounds": "Resolve duplicate stable keys with [x1,y1,x2,y2].",
    "expect_error": "Exact code of an intentional negative check.",
    "phase_done": "Previous checkpoint id and evidence.",
    "observe_fields": "Observation columns, or all.",
    "observe_meta": "Observation metadata keys, or all.",
    "with_image": "Also return a frame or save it at this path.",
    "with_icons": "Show unnamed icons with IDs if available.",
    "until": "New positive result, e.g. rid:receipt,!text:Loading.",
    "until_timeout": "Arrival budget in ms.",
    "until_poll": "Poll interval in ms.",
}
