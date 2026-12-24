"""Type and press plain keys in one Mac app from inside AuA, while it stays in the background.

The keys are addressed to a process, and there they go to whatever has the focus. So the focus is
read right before, it must be the very control the caller observed, and what arrived is read back
from the control itself. When something cannot be proven beforehand, nothing is sent.
"""

from __future__ import annotations

import ctypes
from collections.abc import Callable
from typing import Any

from ..errors import DeviceError, InterruptedInputError
from .macos_host import MacHost, until
from .macos_page import in_page, set_value

FIELD_ROLES = frozenset({"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"})
_SKYLIGHT = "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight"
_CHUNK = 16  # letters per event; macOS cuts longer ones
KEY_CODES = {
    "return": 36, "tab": 48, "space": 49, "delete": 51, "escape": 53, "forwarddelete": 117,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "home": 115, "pageup": 116, "end": 119, "pagedown": 121,
}
_LISTS = frozenset({"AXList", "AXTable", "AXOutline", "AXBrowser", "AXScrollArea"})


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _letters(text: str) -> str:
    return "".join(char for char in text.casefold() if char.isalnum())


class Typist:
    def __init__(self, host: MacHost) -> None:
        self._host = host
        self._post: Callable[[int, Any], None] | None = None

    def _poster(self) -> Callable[[int, Any], None]:
        """Apps in the background take keys through SkyLight. The public call is the fallback."""
        if self._post is None:
            quartz = self._host._quartz
            self._post = quartz.CGEventPostToPid
            try:
                import objc

                send = ctypes.CDLL(_SKYLIGHT).SLEventPostToPid
                send.restype, send.argtypes = None, (ctypes.c_int32, ctypes.c_void_p)
                self._post = lambda pid, event: send(pid, objc.pyobjc_id(event))
            except (ImportError, OSError, AttributeError):
                pass
        return self._post

    def _event(self, code: int, down: bool) -> Any:
        quartz = self._host._quartz
        event = quartz.CGEventCreateKeyboardEvent(None, code, down)
        quartz.CGEventSetFlags(event, 0)  # no modifier, even if the user holds one
        return event

    def focus(self, pid: int, window: Any) -> Any:
        """The control with the keyboard focus, when it is in ``window``. Never a password."""
        host = self._host
        element = host.get(host.application(pid), "AXFocusedUIElement")
        if element is None or not host.same(host.get(element, "AXWindow"), window):
            return None
        if "Secure" in f"{host.get(element, 'AXSubrole')}{host.get(element, 'AXRole')}":
            raise DeviceError(
                "AuA never types into a password field", code="os_password_refused",
                hint="Ask the user to enter it.",
            )
        return element

    def field(self, pid: int, window: Any) -> Any:
        """The text field with the cursor, or None."""
        found = self.focus(pid, window)
        return found if found is not None and self._host.get(found, "AXRole") in FIELD_ROLES else None

    def clear(self, pid: int, window: Any) -> bool:
        """Empty the field with the cursor. False when nothing was sent."""
        host = self._host
        field = self.field(pid, window)
        old = None if field is None else host.get(field, "AXValue")
        if field is None or not isinstance(old, str | None):
            return False
        if not old:
            return True
        if not self._select(field, (0, _units(old))) or not host.same(self.focus(pid, window), field):
            return False
        post = self._poster()
        for down in (True, False):
            post(pid, self._event(KEY_CODES["delete"], down))
        if until(lambda: not host.get(field, "AXValue"), 1.0):
            return True
        raise InterruptedInputError(
            "The field was told to empty itself, but it still shows text.",
            hint="Look at the window before continuing.",
        )

    def type(self, pid: int, window: Any, text: str, *, clear: bool) -> bool:
        """Type into the focused field. False when nothing was sent and another way must do it."""
        host = self._host
        breaks = any(ord(char) < 32 for char in text)
        field = self.field(pid, window)
        if not text or field is None or (breaks and host.get(field, "AXRole") != "AXTextArea"):
            return False
        old = host.get(field, "AXValue")
        if old is not None and not isinstance(old, str):
            return False
        old = old or ""
        place = (0, _units(old)) if clear else self._cursor(field) or (_units(old), 0)
        web = in_page(host, field)
        if not web and (clear or self._cursor(field) is None) and old and not self._select(field, place):
            return False
        raw = old.encode("utf-16-le")
        expected = (
            raw[: 2 * place[0]] + text.encode("utf-16-le") + raw[2 * (place[0] + place[1]) :]
        ).decode("utf-16-le", "replace")
        if web:
            # A browser takes keys only while it is the front app. A value it takes always.
            arrived = set_value(host, pid, field, expected)
            if arrived is None:
                return self._type_in_front(pid, window, field, text, old, expected, place)
            if arrived or _letters(str(host.get(field, "AXValue") or "")) == _letters(expected):
                return True
            raise InterruptedInputError(
                "The text was put in, but the field shows something else.",
                hint="Look at the window before continuing. Do not type it again.",
            )
        if breaks:
            # As a key a line break can send a message. Put in as text it is only a line break.
            host.set(field, "AXSelectedText", text)
            if until(lambda: host.get(field, "AXValue") == expected, 1.0):
                return True
            now = str(host.get(field, "AXValue") or "")
            if now == old:
                return False  # The field takes no text this way, and it shows that nothing arrived.
            if _letters(now) == _letters(expected):
                return True  # It writes its line breaks its own way.
            raise InterruptedInputError(
                "The text was put in, but the field shows something else.",
                hint="Look at the window before continuing. Do not type it again.",
            )
        if not host.same(self.focus(pid, window), field):
            return False
        self.letters(pid, text)
        wait = 1.0 + len(text) / 1000
        if until(lambda: host.get(field, "AXValue") == expected, wait):
            return True
        shown = str(host.get(field, "AXValue") or "")
        if shown != old and _letters(shown) == _letters(expected):
            return True  # The field shaped it its own way, such as a phone number.
        raise InterruptedInputError(
            "The text was sent, but the field shows something else.",
            hint="Look at the window before continuing. Do not type it again.",
        )

    def _type_in_front(
        self, pid: int, window: Any, field: Any, text: str, old: str, expected: str, place: tuple[int, int]
    ) -> bool:
        """Real keys for a part of a page that takes no value, such as a message box."""
        host = self._host
        if any(ord(char) < 32 for char in text):
            return False

        def shown() -> str:
            return str(host.get(field, "AXValue") or "")

        with host.in_front(pid, window) as front:
            if front.ready and until(lambda: host.same(self.focus(pid, window), field), 0.5):
                # In front the page catches up, and the value it was given can arrive after all.
                if until(lambda: shown() != old, 0.3):
                    if _letters(shown()) == _letters(expected):
                        return True
                    raise InterruptedInputError(
                        "The field changed while AuA was about to type. Nothing more was sent.",
                        hint="Look at the window before continuing. Do not type it again.",
                    )
                if not old or self._select(field, place):
                    front.leave_to_user()
                    self.letters(pid, text)

                    if until(
                        lambda: shown() != old and _letters(text) in _letters(shown()), 1.0 + len(text) / 1000
                    ):
                        return True
                    raise InterruptedInputError(
                        "The text was sent, but the field shows something else.",
                        hint="Look at the window before continuing. Do not type it again.",
                    )
        raise DeviceError(
            "This part of the page did not take the text. Nothing was typed.", code="input_not_sent",
            hint="Tap into the field and try again, or use `--platform chrome` for this page.",
        )

    def letters(self, pid: int, text: str) -> None:
        post = self._poster()
        for start in range(0, len(text), _CHUNK):
            part = text[start : start + _CHUNK]
            for down in (True, False):
                event = self._event(0, down)
                self._host._quartz.CGEventKeyboardSetUnicodeString(event, _units(part), part)
                post(pid, event)

    def _cursor(self, field: Any) -> tuple[int, int] | None:
        """Where the cursor stands and how much is selected, in UTF-16 units."""
        ax = self._host.ax
        value = self._host.get(field, "AXSelectedTextRange")
        if value is None:
            return None
        known, found = ax.AXValueGetValue(value, ax.kAXValueCFRangeType, None)
        # pyobjc hands a range out as a pair or as a structure, depending on its version.
        return (int(found[0]), int(found[1])) if known else None

    def _select(self, field: Any, wanted: tuple[int, int]) -> bool:
        """Select a part of the text and read back that it is selected."""
        ax = self._host.ax
        self._host.set(field, "AXSelectedTextRange", ax.AXValueCreate(ax.kAXValueCFRangeType, wanted))
        return until(lambda: self._cursor(field) == wanted, 0.4)

    def takes(self, focused: Any, key: str) -> bool:
        """Whether a key does there what it says. Elsewhere Page Down can change a value."""
        if key not in {"home", "end", "pageup", "pagedown"}:
            return True
        return self._host.get(focused, "AXRole") in FIELD_ROLES | _LISTS

    def press(self, pid: int, window: Any, key: str) -> bool:
        """Press one plain key. False when it was not sent."""
        code = KEY_CODES.get(key)
        focused = self.focus(pid, window) if code is not None else None
        if code is None or focused is None:
            return False
        if not self.takes(focused, key):
            return False
        post = self._poster()
        for down in (True, False):
            post(pid, self._event(code, down))
        return True


__all__ = ["FIELD_ROLES", "KEY_CODES", "Typist"]
