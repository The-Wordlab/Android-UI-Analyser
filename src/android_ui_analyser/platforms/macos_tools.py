"""The one seam between the macOS adapter and the host: Peekaboo plus a few macOS tools.

Peekaboo (https://github.com/openclaw/Peekaboo) reads apps through the Accessibility API and
acts in the background, the way adb serves Android and AXe serves the iOS simulator.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

from ..errors import DeviceError, InterruptedInputError, UsageError
from ..mcp_http import PUBLIC_URL_ENV, WORKSPACE_ENV
from .ios_tools import CommandResult, CommandRunner

logger = logging.getLogger(__name__)

PEEKABOO_INSTALL_HINT = (
    "Install Peekaboo: `brew install openclaw/tap/peekaboo`, or unpack peekaboo-macos-arm64.tar.gz "
    "from https://github.com/openclaw/Peekaboo/releases onto PATH."
)
ACCESS_HINT = (
    "With the user's permission, run `aua --platform macos doctor --fix`. "
    "Only the user can grant Mac access. Check `aua --platform macos doctor` afterward."
)
_INPUT = frozenset({"click", "type", "press", "scroll"})
#: Peekaboo proved the keyboard focus moved between the window read and the key, and sent none.
FOCUS_CHANGED = "macos_focus_changed"
#: Peekaboo sent no key because the middle of the focused element is outside the window. A list
#: that reports the frame of its whole content is almost always in that state.
FOCUS_OUTSIDE = "macos_focus_outside_window"
_ONLY_MOVES = frozenset({"pageup", "pagedown", "home", "end"})
_EVENTS = Path(__file__).with_name("macos_events.py")
# Command-line marks of a browser that a test tool started.
_AUTOMATION = ("--remote-debugging-pipe", "--headless", "--enable-automation")


def process_id(app: str) -> int | None:
    """The number in ``PID:1234``, which names one process instead of an app."""
    match = re.fullmatch(r"pid:([1-9]\d*)", app.strip(), re.IGNORECASE)
    return int(match[1]) if match else None


def _installed_helper() -> str | None:
    """GUI clients often start without the shell's Homebrew paths."""
    on_path = shutil.which("peekaboo")
    if on_path or sys.platform != "darwin":
        return on_path
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    for candidate in (
        Path("/opt/homebrew/bin/peekaboo"),
        Path("/usr/local/bin/peekaboo"),
        data / "android-ui-analyser/tools/peekaboo/peekaboo",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def remote_host() -> bool:
    return bool(os.environ.get(PUBLIC_URL_ENV) or os.environ.get(WORKSPACE_ENV))


def _interrupted() -> InterruptedInputError:
    return InterruptedInputError(
        "Mac input may have reached its target. The result is unconfirmed.",
        hint="Check the current window before continuing. Do not repeat the action.",
    )


def macos_fallback_hint() -> str:
    """Point at --platform macos when this Mac can already run it, else say nothing."""

    if sys.platform != "darwin" or remote_host() or _installed_helper() is None:
        return ""
    return (
        " For native Chrome controls or file pickers, check desktop_access() or "
        "`aua --platform macos doctor` locally. Ask before switching to the named app."
    )


class MacTools:
    def __init__(self, runner: CommandRunner, *, peekaboo_path: str | None = None) -> None:
        self._runner = runner
        self._peekaboo_path = peekaboo_path
        self._resolved: str | None = None

    def resolve_peekaboo(self) -> str:
        if self._resolved:
            return self._resolved
        path = self._peekaboo_path or _installed_helper()
        if not path:
            raise DeviceError(
                "Peekaboo is not installed", code="peekaboo_missing", hint=PEEKABOO_INSTALL_HINT
            )
        self._resolved = path
        return path

    def run(
        self, *argv: str, timeout_s: float = 30.0, input_bytes: bytes | None = None
    ) -> CommandResult:
        return self._runner.run(argv, timeout_s=timeout_s, input_bytes=input_bytes)

    def peekaboo(self, *args: str, timeout_s: float = 30.0) -> dict[str, Any]:
        """Run one Peekaboo command with ``--json`` and return its ``data``."""

        command = args[0]
        try:
            result = self.run(
                self.resolve_peekaboo(), *args, "--no-remote", "--json", timeout_s=timeout_s
            )
        except DeviceError as exc:
            if exc.code != "ios_tool_timeout":
                raise
            if command in _INPUT:
                raise _interrupted() from None
            raise DeviceError(
                f"The Mac helper timed out during {command}.",
                code="macos_read_timeout",
                hint="Check `aua --platform macos doctor`.",
            ) from None
        try:
            payload = json.loads(result.text)
        except json.JSONDecodeError:
            if command in _INPUT:
                raise _interrupted() from None
            raise DeviceError(
                f"Invalid Mac helper reply for {command}", code="peekaboo_failed"
            ) from None
        if not isinstance(payload, dict) or payload.get("success") is not True:
            error = payload.get("error") if isinstance(payload, dict) else None
            if (
                isinstance(error, dict)
                and command == "press"
                and args[1] in _ONLY_MOVES
                and args[2:3] in ((), ("--snapshot",))
                and error.get("mutation_dispatched") is None
                and "keyboard focus is not on the target window"
                in str(error.get("message")).casefold()
            ):
                # Peekaboo checks the focus before it sends, and its refusal carries no receipt.
                raise DeviceError(
                    "The keyboard focus is not in this window.",
                    code="peekaboo_failed",
                    hint="No key was sent. Scroll the list by its id instead: "
                    "`scroll-and-analyze page-down --from <id>`.",
                )
            if command in _INPUT and (
                not isinstance(error, dict) or error.get("mutation_dispatched") is not False
            ):
                raise _interrupted()
            message = error.get("message") if isinstance(error, dict) else None
            code = error.get("code") if isinstance(error, dict) else None
            tag = str(code or "").upper()
            if tag == "AMBIGUOUS_APP_IDENTIFIER" and "--app" in args:
                raise self.ambiguous(args[args.index("--app") + 1])
            if "PERMISSION" in tag or "NOT_AUTHORIZED" in tag:
                raise DeviceError(
                    "Mac access is required.", code="macos_access_required", hint=ACCESS_HINT
                )
            if command == "see" and (
                tag in {
                    "STALE_TARGET", "WINDOW_CHANGED", "CAPTURE_RECEIPT_MISMATCH",
                    "ACCESSIBILITY_INCOMPLETE",
                }
                or "window changed" in str(message).casefold()
            ):
                raise DeviceError(
                    "The Mac window changed during capture.", code="macos_frame_changed"
                )
            if command == "type":
                # The driver may quote typed data in its own error output.
                raise DeviceError("The Mac did not confirm text entry.", code="peekaboo_failed")
            if command == "press" and "focused-element receipt is stale" in str(message).casefold():
                raise DeviceError(
                    f"peekaboo press failed: {message}",
                    code=FOCUS_CHANGED,
                    hint="No key was sent: the keyboard focus changed first, most likely because "
                    "someone is using the app. Look at the window again before you retry.",
                )
            if command == "press" and "reports no focused element" in str(message).casefold():
                raise DeviceError(
                    "Nothing in this window has the keyboard focus, so no key was sent.",
                    code="peekaboo_failed",  # scrolling by keys knows this one as unsent
                    hint="Tap a text field of the window first, then send the key again.",
                )
            if command == "press" and str(message).startswith("Invalid chord"):
                name = str(message).removeprefix("Invalid chord").strip(" .")
                raise UsageError(
                    f"no key is called {name}", code="unknown_key",
                    hint="Nothing was sent. Keys are return, tab, escape, space, delete, up, down, left, right, "
                    "home, end, pageup, pagedown and f1 to f12, alone or like cmd+shift+n.",
                )
            if command == "press" and "element frame is outside" in str(message).casefold():
                raise DeviceError(
                    f"peekaboo press failed: {message}",
                    code=FOCUS_OUTSIDE,
                    hint="No key was sent. Page Up, Page Down, Home and End still work while a "
                    "list has the keyboard focus. For another key, focus a text field first.",
                )
            raise DeviceError(
                f"peekaboo {command} failed: {message or 'no result'}",
                code="peekaboo_failed",
                hint=f"Peekaboo error code: {code}." if code else None,
            )
        data = payload.get("data")
        if command in _INPUT and (result.returncode != 0 or not isinstance(data, dict)):
            raise _interrupted()
        if not isinstance(data, dict):
            return {}
        receipt = payload.get("target_receipt")
        if isinstance(receipt, dict):
            # Which process and window answered stands beside the data, not in it.
            data.setdefault("target_receipt", receipt)
        return data

    def processes(self, app: str) -> list[dict[str, Any]]:
        """Running apps that ``app`` names by bundle id, name or ``PID:1234``."""
        listed = self.peekaboo(
            "app", "list", "--include-background", "--include-hidden", timeout_s=10.0
        ).get("apps")
        running = [item for item in listed or [] if isinstance(item, dict) and item.get("pid")]
        pid, name = process_id(app), app.strip().casefold()
        if pid is not None:
            return [item for item in running if item["pid"] == pid]
        for key in ("bundle_id", "name"):
            if found := [item for item in running if str(item.get(key) or "").casefold() == name]:
                return found
        return []

    def process(self, app: str) -> dict[str, Any]:
        found = self.processes(app)
        if len(found) > 1:
            raise self.ambiguous(app, found)
        if not found:
            raise DeviceError(
                f"no running Mac app matches {app}", code="no_target",
                hint="Start the app first. A process id changes each time an app starts.",
            )
        return found[0]

    def own_process(self, app: str) -> int:
        """The one copy that a person started, when automation tools run others."""
        found = self.processes(app)
        own = [int(item["pid"]) for item in found if int(item["pid"]) not in self._automated(found)]
        if len(own) != 1:
            raise self.ambiguous(app, found)
        return own[0]

    def _automated(self, found: list[dict[str, Any]]) -> set[int]:
        automated: set[int] = set()
        if found:
            listed = self.run(
                "ps", "-ww", "-o", "pid=,command=", "-p",
                ",".join(str(item["pid"]) for item in found), timeout_s=5.0,
            )
            for line in listed.text.splitlines():
                number, _, command = line.strip().partition(" ")
                if number.isdigit() and any(mark in command for mark in _AUTOMATION):
                    automated.add(int(number))
        return automated

    def ambiguous(self, app: str, found: list[dict[str, Any]] | None = None) -> DeviceError:
        """Name the candidates, and tell a person's app from a copy that a test tool started."""
        found = self.processes(app) if found is None else found
        pids = [int(item["pid"]) for item in found]
        automated = self._automated(found)
        names = ", ".join(
            f"PID:{item['pid']} ({item.get('name') or app}"
            f"{', started by an automation tool' if int(item['pid']) in automated else ''})"
            for item in found
        )
        own = [pid for pid in pids if pid not in automated]
        pick = own[0] if len(own) == 1 else (pids[0] if pids else 1234)
        return DeviceError(
            f"{len(found) or 'several'} running apps match {app}" + (f": {names}" if names else ""),
            code="macos_app_ambiguous",
            hint=f"Name one process: AUA_PLATFORMS__MACOS__APP=PID:{pick}, platforms.macos.app: "
            f'"PID:{pick}", or package="PID:{pick}" in session_start with launch_app=false.',
        )

    def _post(self, gesture: str, pid: int, window_id: int, **details: Any) -> str | None:
        """Send one gesture to one window. Returns why nothing was sent, or None when it was."""

        request = {"gesture": gesture, "pid": pid, "window_id": window_id, **details}
        try:
            result = self.run(
                sys.executable, "-I", str(_EVENTS), json.dumps(request), timeout_s=10.0
            )
        except DeviceError as exc:
            if exc.code != "ios_tool_timeout":
                raise
            raise _interrupted() from None
        try:
            reply = json.loads(result.text)
            posted = int(reply["posted"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            raise _interrupted() from None
        if posted > 0:
            return None
        reason = str(reply.get("reason") or "macOS did not take it")
        logger.info("no %s was sent: %s", gesture, reason)
        return reason

    def wheel(
        self,
        *,
        pid: int,
        window_id: int,
        screen: tuple[float, float],
        window: tuple[float, float],
        dx: int,
        dy: int,
    ) -> str | None:
        return self._post(
            "wheel", pid, window_id, screen=list(screen), window=list(window), dx=dx, dy=dy
        )

    def mouse_click(
        self,
        *,
        pid: int,
        window_id: int,
        screen: tuple[float, float],
        window: tuple[float, float],
        clicks: int = 1,
    ) -> str | None:
        more = {"clicks": clicks} if clicks != 1 else {}
        return self._post("click", pid, window_id, screen=list(screen), window=list(window), **more)

    def navigation_key(
        self,
        key: str,
        *,
        pid: int,
        window_id: int,
        visible: tuple[float, float, float, float],
        focused_list: dict[str, Any] | None = None,
    ) -> str | None:
        """Page Up, Page Down, Home or End for the list that has the focus, and only for a list.

        The focus is read again right before the key is sent. ``focused_list`` names the one list
        that may take it.
        """
        return self._post(
            "key", pid, window_id, key=key, visible=list(visible), list=focused_list
        )

    def boot_session(self) -> str | None:
        """macOS's own id for the current boot."""
        try:
            result = self.run("sysctl", "-n", "kern.bootsessionuuid", timeout_s=4.0)
        except DeviceError:
            return None
        value = result.text.strip()
        return value if result.ok and len(value) == 36 and value.count("-") == 4 else None

    def version(self) -> str:
        result = self.run(self.resolve_peekaboo(), "--version", timeout_s=4.0)
        if not result.ok or not result.text.strip():
            raise DeviceError(
                "Peekaboo could not start.", code="peekaboo_failed", hint=PEEKABOO_INSTALL_HINT
            )
        return result.text.strip()

    def macos_version(self) -> str | None:
        result = self.run("sw_vers", "-productVersion", timeout_s=5.0)
        return result.text.strip() or None


__all__ = [
    "FOCUS_CHANGED",
    "FOCUS_OUTSIDE",
    "PEEKABOO_INSTALL_HINT",
    "MacTools",
    "macos_fallback_hint",
    "process_id",
]
