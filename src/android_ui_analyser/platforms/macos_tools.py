"""The one seam between the macOS adapter and the host: Peekaboo plus a few macOS tools.

Peekaboo (https://github.com/openclaw/Peekaboo) reads apps through the Accessibility API and
acts in the background, the way adb serves Android and AXe serves the iOS simulator.
"""

from __future__ import annotations

import json
import shutil
import sys
from typing import Any

from ..errors import DeviceError, InterruptedInputError
from .ios_tools import CommandResult, CommandRunner

PEEKABOO_INSTALL_HINT = (
    "Install Peekaboo: `brew install openclaw/tap/peekaboo`, or unpack peekaboo-macos-arm64.tar.gz "
    "from https://github.com/openclaw/Peekaboo/releases onto PATH."
)
ACCESS_HINT = (
    "With the user's permission, run `aua --platform macos doctor --fix`. "
    "Only the user can grant Mac access. Check `aua --platform macos doctor` afterward."
)
_INPUT = frozenset({"click", "type", "press", "scroll"})


def _interrupted() -> InterruptedInputError:
    return InterruptedInputError(
        "Mac input may have reached its target. The result is unconfirmed.",
        hint="Check the current window before continuing. Do not repeat the action.",
    )


def macos_fallback_hint() -> str:
    """Point at --platform macos when this Mac can already run it, else say nothing."""

    if sys.platform != "darwin" or shutil.which("peekaboo") is None:
        return ""
    return (
        " Chrome's own pages, system dialogs and file pickers are reachable through "
        "`aua --platform macos` (set platforms.macos.app: com.google.Chrome)."
    )


class MacTools:
    def __init__(self, runner: CommandRunner, *, peekaboo_path: str | None = None) -> None:
        self._runner = runner
        self._peekaboo_path = peekaboo_path
        self._resolved: str | None = None

    def resolve_peekaboo(self) -> str:
        if self._resolved:
            return self._resolved
        path = self._peekaboo_path or shutil.which("peekaboo")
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
            result = self.run(self.resolve_peekaboo(), *args, "--json", timeout_s=timeout_s)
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
            if command in _INPUT and (
                not isinstance(error, dict) or error.get("mutation_dispatched") is not False
            ):
                raise _interrupted()
            message = error.get("message") if isinstance(error, dict) else None
            code = error.get("code") if isinstance(error, dict) else None
            tag = str(code or "").upper()
            if "PERMISSION" in tag or "NOT_AUTHORIZED" in tag:
                raise DeviceError(
                    "Mac access is required.", code="macos_access_required", hint=ACCESS_HINT
                )
            if command == "see" and (
                tag in {"STALE_TARGET", "WINDOW_CHANGED", "CAPTURE_RECEIPT_MISMATCH"}
                or "window changed" in str(message).casefold()
            ):
                raise DeviceError(
                    "The Mac window changed during capture.", code="macos_frame_changed"
                )
            if command == "type":
                # The driver may quote typed data in its own error output.
                raise DeviceError("The Mac did not confirm text entry.", code="peekaboo_failed")
            raise DeviceError(
                f"peekaboo {command} failed: {message or 'no result'}",
                code="peekaboo_failed",
                hint=f"Peekaboo error code: {code}." if code else None,
            )
        data = payload.get("data")
        if command in _INPUT and (result.returncode != 0 or not isinstance(data, dict)):
            raise _interrupted()
        return data if isinstance(data, dict) else {}

    def version(self) -> str:
        return self.run(self.resolve_peekaboo(), "--version", timeout_s=10.0).text.strip()

    def macos_version(self) -> str | None:
        result = self.run("sw_vers", "-productVersion", timeout_s=5.0)
        return result.text.strip() or None


__all__ = ["PEEKABOO_INSTALL_HINT", "MacTools", "macos_fallback_hint"]
