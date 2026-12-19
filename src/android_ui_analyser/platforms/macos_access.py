"""Quiet Mac permission checks and a local, user-operated setup dialog."""

from __future__ import annotations

import platform
from typing import Any

from ..errors import DeviceError, UsageError
from .macos_tools import PEEKABOO_INSTALL_HINT, MacTools, remote_host

_PANES = {
    "accessibility": ("Accessibility", "Privacy_Accessibility"),
    "screen_recording": ("Screen Recording", "Privacy_ScreenCapture"),
}
_NAMES = {
    "accessibility": "accessibility",
    "screen recording": "screen_recording",
    "screen & system audio recording": "screen_recording",
}
_SETTINGS = "x-apple.systempreferences:com.apple.preference.security?"
_RECHECK = "Check again with desktop_access() or `aua --platform macos doctor`."

# Only fixed choices are passed on argv. A page, model or helper can never author the
# dialog or supply a settings URL. No System Events, keystrokes or permission grants.
_DIALOG = b"""on run choices
    set explanation to "AuA needs Mac access for a native control outside the web page."
    if choices contains "Accessibility" then
        set explanation to explanation & return & return & "Accessibility lets the app running AuA read and operate controls in other apps."
    end if
    if choices contains "Screen Recording" then
        set explanation to explanation & return & return & "Screen Recording lets that app capture window contents, including private information."
    end if
    set explanation to explanation & return & return & "Choose a pane to open in Privacy & Security. Only enable access for a host you trust. You can revoke it there at any time."
    try
        set answer to display dialog explanation with title "AuA - Mac access" buttons ({"Cancel"} & choices) default button "Cancel" cancel button "Cancel" giving up after 45
        if gave up of answer then return "timeout"
        return button returned of answer
    on error number -128
        return "cancel"
    end try
end run
"""


def require_local() -> None:
    if remote_host():
        raise UsageError(
            "AuA does not share the server's macOS desktop over HTTP.",
            code="desktop_local_only",
            hint="Use AuA locally on the Mac that owns the window.",
        )
    if platform.system() != "Darwin":
        raise DeviceError("Mac access is available only on a Mac.", code="unsupported_host")


class MacAccess:
    """A settings pane opening is never evidence of a permission grant."""

    def __init__(self, tools: MacTools) -> None:
        self.tools = tools

    def checks(self) -> dict[str, Any]:
        require_local()
        try:
            path = self.tools.resolve_peekaboo()
            version = self.tools.version()
        except DeviceError as exc:
            return {"peekaboo": {"ok": False, "detail": exc.message, "hint": PEEKABOO_INSTALL_HINT}}
        checks: dict[str, Any] = {"peekaboo": {"ok": True, "detail": f"{path} ({version})"}}
        try:
            entries = self.tools.peekaboo("permissions", timeout_s=5.0).get("permissions")
        except DeviceError:
            entries = None
        values: dict[str, list[Any]] = {key: [] for key in _PANES}
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict):
                    key = _NAMES.get(str(entry.get("name", "")).casefold().strip())
                    if key is not None:
                        values[key].append(entry.get("isGranted"))
        for key, (name, pane) in _PANES.items():
            value = values[key][0] if len(values[key]) == 1 else None
            if value is True:
                checks[key] = {"ok": True, "detail": "granted"}
            elif value is False:
                checks[key] = {
                    "ok": False,
                    "detail": "missing",
                    "hint": f"Ask the user to review {name} for the app running AuA. "
                    f"Run `aua --platform macos doctor --fix` with permission or open {_SETTINGS}{pane}.",
                }
            else:
                checks[key] = {
                    "ok": False,
                    "detail": "unknown",
                    "hint": f"Could not verify {name}. Check Peekaboo's local permission status.",
                }
        return checks

    def check(self, *, request: bool = False) -> dict[str, Any]:
        if not isinstance(request, bool):
            raise UsageError("request must be a boolean")
        checks = self.checks()
        if not checks["peekaboo"]["ok"]:
            return {"ok": False, "status": "helper_unavailable", "hint": PEEKABOO_INSTALL_HINT}
        permissions = {key: checks[key]["detail"] for key in _PANES}
        report: dict[str, Any] = {"ok": False, "permissions": permissions}
        if "unknown" in permissions.values():
            return {
                **report,
                "status": "unknown",
                "hint": "Permission data was incomplete. No dialog opened. " + _RECHECK,
            }
        missing = [key for key, value in permissions.items() if value == "missing"]
        if not missing:
            return {**report, "ok": True, "status": "ready"}
        if not request:
            return {
                **report,
                "status": "missing",
                "hint": "Ask before calling desktop_access(request=true) to show the setup dialog.",
            }
        names = {_PANES[key][0]: key for key in missing}
        try:
            reply = self.tools.run(
                "/usr/bin/osascript", "-", *names, input_bytes=_DIALOG, timeout_s=50.0
            )
            choice = reply.text.strip() if reply.ok else ""
            if choice in {"cancel", "timeout"}:
                return {
                    **report,
                    "status": "cancelled" if choice == "cancel" else "timed_out",
                    "hint": "Stop here. Wait for the user to ask for setup again.",
                }
            if choice in names:
                selected = names[choice]
                pane = _SETTINGS + _PANES[selected][1]
                opened = self.tools.run("/usr/bin/open", pane, timeout_s=5.0)
                if opened.ok:
                    return {
                        **report,
                        "status": "settings_opened",
                        "pane": selected,
                        "hint": "Let the user review access in Settings. Restart the host if macOS asks. "
                        + _RECHECK,
                    }
        except DeviceError:
            pass
        return {
            **report,
            "status": "setup_unavailable",
            "hint": "Review Privacy & Security manually on the Mac. " + _RECHECK,
        }

    def fix(self) -> dict[str, Any]:
        report = self.check(request=True)
        skipped = [
            f"{_PANES[key][0]} is already granted"
            for key, value in report.get("permissions", {}).items()
            if value == "granted"
        ]
        fixed = []
        if report["status"] == "settings_opened":
            name, pane = _PANES[report["pane"]]
            fixed.append(
                {
                    "tool": f"Opened {name} settings. Only the user can grant access.",
                    "steps": [{"command": f"open '{_SETTINGS}{pane}'", "ok": True}],
                }
            )
        elif report.get("hint"):
            skipped.append(report["hint"])
        return {"fixed": fixed, "skipped": skipped, "access": report}
