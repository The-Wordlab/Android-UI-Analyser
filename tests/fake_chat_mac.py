"""A made-up chat app on a scripted Mac, shaped like the ones that draw their own widgets.

Its message list reports the frame of all its content, which slides past the window as it is
scrolled. Its rows repeat the list's identifier. A folded call panel stays in the tree on top of
the chat header without being drawn. Every host command is answered from memory, so no test can
reach a real app.
"""

from __future__ import annotations

import io
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from android_ui_analyser.config import Config
from android_ui_analyser.engine import Engine
from android_ui_analyser.platforms import macos_events
from android_ui_analyser.platforms.ios_tools import CommandResult
from android_ui_analyser.platforms.macos import MacPlatform
from android_ui_analyser.platforms.macos_runtime import MacRuntime

APP_ID = "com.example.Parrot"
PID = 640
WINDOW_ID = 88
WINDOW = (0, 30, 800, 600)  # x, y, width, height in display points
LIST_LEFT = 200
HEADER = 50
COMPOSER = 40
ROW = 100
BODY = "Window.Body.ChatPage"
LIST_ID = f"{BODY}.Scroll.MessageList"
CALL = f"{BODY}.FoldingPanel.CallPanel"
UNSUPPORTED = {
    "code": "INTERACTION_FAILED",
    "message": "Background scroll has no supported route for the observed target.",
    "mutation_dispatched": False,
}
STALE_FOCUS = {
    "code": "INTERACTION_FAILED",
    "message": "Exact focused-element receipt is stale: The focused element role changed.",
    "mutation_dispatched": False,
}
FOCUS_OUTSIDE = {
    "code": "INVALID_INPUT",
    "message": "Invalid input: Invalid target: The focused element frame is outside the exact "
    "target window bounds.",
    "mutation_dispatched": False,
}
FOCUS_ELSEWHERE = {
    "code": "INVALID_INPUT",
    "message": "Invalid input: Invalid target: Exact-window keyboard focus is not on the target "
    "window at dispatch. Background keystrokes follow the application's own keyboard focus.",
}
MAYBE_SENT = {"code": "INTERACTION_FAILED", "message": "Lost the reply", "mutation_dispatched": True}


def node(
    ident: str, role: str, frame: tuple[float, float, float, float], label: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    x, y, width, height = frame
    return {
        "id": ident,
        "ax_role": role,
        "role": role.removeprefix("AX").lower(),
        "label": label,
        "bounds": {"x": x, "y": y, "width": width, "height": height},
        **extra,
    }


class ChatMac:
    """``top`` is how many points of content are above the visible part of the message list."""

    def __init__(self, *, rows: int = 40, top: float | None = None) -> None:
        self.rows = rows
        self.first_row = 0
        self.top = self.limit if top is None else top
        self.calls: list[tuple[str, ...]] = []
        self.wheels: list[dict[str, Any]] = []
        self.keys: list[str] = []
        self.key_errors: list[dict[str, Any]] = []
        self.scroll_error: dict[str, Any] | None = UNSUPPORTED
        self.wheel_works = True
        self.gestures: list[dict[str, Any]] = []
        self.wheel_reply: bytes | None = None
        self.presses: list[str] = []
        self.press_works = True
        self.click_works = True
        self.list_focused = False
        self.page_keys_work = True
        self.focus: dict[str, Any] | None = self.composer_focus()
        self.call_running = False
        self.header_text = "Garden club"
        self.extra: list[dict[str, Any]] = []
        self.boot = "00000000-0000-4000-8000-000000000001"
        self.sees = 0

    # -- the chat ------------------------------------------------------------------------------

    @property
    def view(self) -> int:
        return WINDOW[3] - HEADER - COMPOSER

    @property
    def limit(self) -> float:
        return max(0, self.rows * ROW - self.view)

    def move(self, later: float) -> None:
        self.top = min(self.limit, max(0, self.top + later))

    def load_earlier(self, rows: int) -> None:
        """Older messages arrive above. What is on screen stays where it is."""
        self.rows += rows
        self.first_row -= rows
        self.top += rows * ROW

    def focus_list(self) -> None:
        """Focus on the message list. Peekaboo then reports no focus and refuses every key."""
        self.list_focused = True
        self.focus = None

    def jump_to_end(self) -> None:
        self.top = self.limit

    def composer_focus(self) -> dict[str, Any]:
        return {
            "role": "AXTextArea",
            "frame": [[LIST_LEFT + 40, WINDOW[1] + WINDOW[3] - COMPOSER], [400, 30]],
            "processIdentifier": PID,
            "windowID": WINDOW_ID,
        }

    def nodes(self) -> list[dict[str, Any]]:
        left, top, width, height = WINDOW
        right = left + width
        list_width = width - LIST_LEFT
        content = top + HEADER - self.top
        found = [
            node("elem_0", "AXWindow", WINDOW, "Parrot"),
            node(
                "elem_1", "AXList", (LIST_LEFT, content, list_width, self.rows * ROW), "Messages",
                identifier=LIST_ID,
            ),
            node(
                "elem_2", "AXList", (left, top + HEADER, LIST_LEFT, height - HEADER), "Chats",
                identifier="Window.Body.ChatIndex",
            ),
            node(
                "elem_3", "AXStaticText", (left, top + HEADER, LIST_LEFT, 60), "Garden club, new",
                identifier="Window.Body.ChatIndex",
            ),
        ]
        for index in range(self.rows):
            number = self.first_row + index
            frame = (LIST_LEFT, content + index * ROW, list_width, ROW)
            found += [
                node(f"elem_{100 + 2 * index}", "AXStaticText", frame, f"Message {number}",
                     identifier=LIST_ID),
                node(f"elem_{101 + 2 * index}", "AXCell", frame, "Rosa", identifier="sender"),
            ]
        found += [
            node("elem_10", "AXButton", (right - 90, top, 45, HEADER), "Find",
                 title="Find", identifier=f"{BODY}.Header.IconButton", is_actionable=True),
            node("elem_11", "AXButton", (right - 45, top, 45, HEADER), "Chat menu",
                 title="Chat menu", identifier=f"{BODY}.Header.IconButton", is_actionable=True),
            node("elem_12", "AXTextArea",
                 (LIST_LEFT + 40, top + height - COMPOSER, 400, 30), "Write a message",
                 identifier=f"{BODY}.Composer.Field.Inner", is_actionable=True),
            node("elem_13", "AXButton", (right - 45, top + height - COMPOSER, 40, 30), "Send",
                 title="Send", identifier=f"{BODY}.Composer.PostIcon", is_actionable=True),
            node("elem_30", "AXButton", (right - 60, top + height - 110, 50, 50), "Go to newest",
                 title="Go to newest", identifier=f"{BODY}.Scroll.CornerButton", is_actionable=True),
            # The folded panel: full size, never drawn unless a call is running.
            node("elem_20", "AXStaticText", (right - 80, top + 12, 60, 16), "End call",
                 value="End call", identifier=f"{CALL}.Caption"),
            node("elem_21", "AXButton", (LIST_LEFT, top, 60, 40), None,
                 identifier=f"{CALL}.MuteButton", is_actionable=True),
            node("elem_22", "AXButton", (right - 110, top, 110, 40),
                 f"{CALL}.HangUpButton", identifier=f"{CALL}.HangUpButton", is_actionable=True),
        ]
        return found + self.extra

    def picture(self) -> bytes:
        left, top, width, height = WINDOW
        image = Image.new("RGB", (width, height), "white")
        draw = ImageDraw.Draw(image)
        if self.call_running:
            draw.rectangle((LIST_LEFT, 0, width, 40), fill=(40, 160, 90))
            draw.text((width - 80, 14), "End call", fill="white", font_size=15)
        else:
            draw.text((LIST_LEFT + 20, 16), self.header_text, fill="black", font_size=15)
            draw.ellipse((width - 75, 17, width - 60, 32), outline="grey", width=2)
            for dot in range(3):
                draw.ellipse((width - 24, 16 + 7 * dot, width - 21, 19 + 7 * dot), fill="grey")
        offset = int(self.top) % ROW
        for index in range(self.view // ROW + 1):
            y = HEADER + index * ROW - offset + 40
            draw.text((LIST_LEFT + 20, y), f"row {int(self.top) // ROW + index}", fill="black")
        buffer = io.BytesIO()
        image.save(buffer, "PNG")
        return buffer.getvalue()

    # -- the host seam -------------------------------------------------------------------------

    def run(
        self, argv: Sequence[str], *, timeout_s: float, input_bytes: bytes | None = None
    ) -> CommandResult:
        argv = tuple(argv)
        self.calls.append(argv)
        tool = Path(argv[0]).name
        if tool == "sysctl":
            return self._ok(argv, self.boot.encode())
        if tool == "sw_vers":
            return self._ok(argv, b"27.2\n")
        if tool.startswith("python"):
            assert Path(argv[2]).name == "macos_events.py"
            return self._ok(argv, self._gesture(json.loads(argv[3])))
        assert tool == "peekaboo", argv
        return self._peekaboo(argv, argv[1:])

    def _gesture(self, request: dict[str, Any]) -> bytes:
        self.gestures.append(request)
        if self.wheel_reply is not None:
            self.wheels += [request] if request["gesture"] == "wheel" else []
            return self.wheel_reply
        if request["gesture"] == "wheel":
            self.wheels.append(request)
            if self.wheel_works:
                self.move(-request["dy"])
        elif request["gesture"] == "click":
            if self.click_works:
                self.jump_to_end()
        else:
            top = WINDOW[1] + HEADER - self.top
            frame = [LIST_LEFT, top, WINDOW[2], top + self.rows * ROW]
            focus = {"role": "AXList", "window_id": WINDOW_ID, "frame": frame}
            if not self.list_focused:
                focus = {**focus, "role": (self.focus or {}).get("role", "AXTextArea")}
            refusal = macos_events.why_not_focused_list(focus, request)
            if refusal is not None:
                return json.dumps({"posted": 0, "reason": refusal}).encode()
            self.keys.append(request["key"])
            self._page(request["key"])
        return b'{"posted": 2}'

    def _page(self, key: str) -> None:
        if self.page_keys_work and key in {"pageup", "pagedown"}:
            self.move((1 if key == "pagedown" else -1) * self.view * 0.9)

    @staticmethod
    def _ok(argv: tuple[str, ...], stdout: bytes) -> CommandResult:
        return CommandResult(argv, 0, stdout, b"")

    def _data(self, argv: tuple[str, ...], data: dict[str, Any]) -> CommandResult:
        # Peekaboo puts the receipt beside the data.
        receipt = {key: data.pop(key) for key in ("target_receipt",) if key in data}
        return self._ok(argv, json.dumps({"success": True, "data": data, **receipt}).encode())

    def _error(self, argv: tuple[str, ...], error: dict[str, Any]) -> CommandResult:
        body = json.dumps({"success": False, "error": error}).encode()
        return CommandResult(argv, 1, body, b"")

    def _peekaboo(self, argv: tuple[str, ...], args: tuple[str, ...]) -> CommandResult:
        command = args[0]
        if command == "dialog":
            return self._error(argv, {"code": "UNKNOWN_ERROR", "message": "No active dialog"})
        if command == "scroll":
            if self.scroll_error is not None:
                return self._error(argv, self.scroll_error)
            later = 1 if args[args.index("--direction") + 1] == "down" else -1
            self.move(later * self.view * 0.8)
            return self._data(argv, {})
        if command == "press":
            if self.key_errors:
                return self._error(argv, self.key_errors.pop(0))
            if self.list_focused:
                return self._error(argv, FOCUS_OUTSIDE)
            self.keys.append(args[1])
            self._page(args[1])
            return self._data(argv, {})
        if command == "click":
            self.presses.append(args[args.index("--on") + 1])
            if self.press_works and self.presses[-1] == "elem_30":
                self.jump_to_end()
            return self._data(argv, {})
        if args[:2] == ("app", "list"):
            running = {"pid": PID, "bundle_id": APP_ID, "name": "Parrot"}
            return self._data(argv, {"apps": [running]})
        assert command == "see", f"unexpected Peekaboo command {args!r}"
        self.sees += 1
        Path(args[args.index("--path") + 1]).write_bytes(self.picture())
        return self._data(
            argv,
            {
                "snapshot_id": f"ps1_{self.sees}",
                "coordinate_context": {
                    "logical_bounds": [list(WINDOW[:2]), list(WINDOW[2:])],
                    "window": {"window_id": WINDOW_ID},
                },
                "target_receipt": {"pid": PID, "window_id": WINDOW_ID},
                "ui_elements": self.nodes(),
                "focused_element": self.focus,
            },
        )

    def sent(self, command: str) -> list[tuple[str, ...]]:
        return [call[1:] for call in self.calls if len(call) > 1 and call[1] == command]


def config(tmp_path: Path, **sections: Any) -> Config:
    return Config.model_validate(
        {
            "device": {"platform": "macos"},
            "platforms": {"macos": {"app": APP_ID}},
            "cache": {"dir": str(tmp_path / "cache")},
            "memory": {"enabled": False, "dir": str(tmp_path / "memory")},
            "lease": {"enabled": False, "registry_dir": str(tmp_path / "leases")},
            "teardown": {"enabled": False},
            "ocr": {"enabled": False},
            "icon_names": {"enabled": False},
            "perf": {"prefetch": False, "predictive_prefetch": False, "auto_daemon": False},
            **sections,
        }
    )


def adapter(tmp_path: Path, mac: ChatMac, **sections: Any) -> MacPlatform:
    platform = MacPlatform(config(tmp_path, **sections), runner=mac)
    platform.options = platform.validate_options(platform.config.platform_options("macos"))
    return platform


def engine(tmp_path: Path, mac: ChatMac, **sections: Any) -> Engine:
    platform = adapter(tmp_path, mac, **sections)
    return Engine(platform.config, platform=platform)


def runtime(tmp_path: Path, mac: ChatMac) -> MacRuntime:
    connected = adapter(tmp_path, mac).connect("mac")
    assert isinstance(connected, MacRuntime)
    return connected
