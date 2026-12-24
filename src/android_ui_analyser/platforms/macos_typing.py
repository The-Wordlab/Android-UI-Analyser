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

FIELD_ROLES = frozenset({"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"})
_SKYLIGHT = "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight"
_CHUNK = 16  # letters per event; macOS cuts longer ones
KEY_CODES = {
    "return": 36, "tab": 48, "space": 49, "delete": 51, "escape": 53, "forwarddelete": 117,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "home": 115, "pageup": 116, "end": 119, "pagedown": 121,
}
_LISTS = frozenset({"AXList", "AXTable", "AXOutline", "AXBrowser", "AXScrollArea"})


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

    def type(self, pid: int, window: Any, text: str, *, clear: bool) -> bool:
        """Type into the focused field. False when nothing was sent and another way must do it."""
        host = self._host
        if not text or any(ord(char) < 32 for char in text):
            return False  # A line break can send a message, so it is not AuA's to guess.
        field = self.focus(pid, window)
        if field is None or host.get(field, "AXRole") not in FIELD_ROLES:
            return False
        old = host.get(field, "AXValue")
        if old is not None and not isinstance(old, str):
            return False
        old = old or ""
        if not self._select(field, old, all_of_it=clear):
            return False
        expected = text if clear else old + text
        if not host.same(self.focus(pid, window), field):
            return False
        post = self._poster()
        for start in range(0, len(text), _CHUNK):
            part = text[start : start + _CHUNK]
            for down in (True, False):
                event = self._event(0, down)
                host._quartz.CGEventKeyboardSetUnicodeString(event, len(part.encode("utf-16-le")) // 2, part)
                post(pid, event)
        wait = 1.0 + len(text) / 1000
        if until(lambda: host.get(field, "AXValue") == expected, wait):
            return True
        if (host.get(field, "AXValue") or "") != old:
            return True  # The field shaped it its own way, such as a phone number.
        raise InterruptedInputError(
            "The text was sent, but the field does not show it.",
            hint="Look at the window before continuing. Do not type it again.",
        )

    def _select(self, field: Any, old: str, *, all_of_it: bool) -> bool:
        """Put the cursor over the whole text, or behind it, and read back that it is there."""
        host, ax = self._host, self._host.ax
        length = len(old.encode("utf-16-le")) // 2
        if not length:
            return True
        wanted = (0, length) if all_of_it else (length, 0)
        host.set(field, "AXSelectedTextRange", ax.AXValueCreate(ax.kAXValueCFRangeType, wanted))

        def there() -> bool:
            value = host.get(field, "AXSelectedTextRange")
            if value is None:
                return False
            known, found = ax.AXValueGetValue(value, ax.kAXValueCFRangeType, None)
            # pyobjc hands a range out as a pair or as a structure, depending on its version.
            return bool(known) and (int(found[0]), int(found[1])) == wanted

        return until(there, 0.4)

    def press(self, pid: int, window: Any, key: str) -> bool:
        """Press one plain key. False when it was not sent."""
        code = KEY_CODES.get(key)
        focused = self.focus(pid, window) if code is not None else None
        if code is None or focused is None:
            return False
        if key in {"home", "end", "pageup", "pagedown"}:
            role = self._host.get(focused, "AXRole")
            if role not in FIELD_ROLES | _LISTS:
                return False  # Elsewhere these can change a value instead of the view.
        post = self._poster()
        for down in (True, False):
            post(pid, self._event(code, down))
        return True


__all__ = ["FIELD_ROLES", "KEY_CODES", "Typist"]
