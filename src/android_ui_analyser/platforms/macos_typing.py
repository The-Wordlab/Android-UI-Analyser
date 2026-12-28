"""Type and press plain keys in one Mac app from inside AuA, while it stays in the background.

The keys are addressed to a process, and there they go to whatever has the focus. So the focus is
read right before, it must be the very control the caller observed, and what arrived is read back
from the control itself. When something cannot be proven beforehand, nothing is sent.
"""

from __future__ import annotations

import calendar
import ctypes
import itertools
import math
import re
import time
from collections.abc import Callable
from functools import partial
from typing import Any

from ..errors import DeviceError, InterruptedInputError, UsageError
from .macos_host import MacHost, until
from .macos_page import in_page, set_value

FIELD_ROLES = frozenset({"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"})
_SKYLIGHT = "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight"
_CHUNK = 16  # letters per event; macOS cuts longer ones
_KEY_A = 0
_MARKS = "\ufeff\u200b"  # editors put these in an empty line, so that the cursor has a place
KEY_CODES = {
    "return": 36, "tab": 48, "space": 49, "delete": 51, "escape": 53, "forwarddelete": 117,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "home": 115, "pageup": 116, "end": 119, "pagedown": 121,
}


def plain_key(key: str) -> bool:
    """A key AuA can send by itself: a named one, or one letter, digit or sign."""
    return key in KEY_CODES or (len(key) == 1 and key.isprintable() and key != " ")


DATE_ROLES = frozenset({"AXDateField", "AXTimeField"})
_WHEN = re.compile(r"(?:(\d{4,6})-(\d\d?)(?:-(\d\d?))?)?(?:(?:^|[T ])(\d\d?):(\d\d)(?::(\d\d)(?:\.0+)?)?)?")
_LISTS = frozenset({"AXList", "AXTable", "AXOutline", "AXBrowser", "AXScrollArea"})


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _blank(text: str) -> bool:
    """Whether a rich text box shows nothing: only its first line, or a mark nobody can see."""
    return text.strip(_MARKS) in {"", "\n"}


def _letters(text: str) -> str:
    return "".join(char for char in text.casefold() if char.isalnum())


def _solid(text: str) -> str:
    """Everything that can be seen: without spaces, line breaks and invisible marks."""
    return "".join(char for char in text if not char.isspace() and char not in _MARKS)


def _holds(shown: str, part: str) -> bool:
    """Whether ``part`` stands in the text. An editor may change quotes and dashes, but no letters."""
    return _letters(part) in _letters(shown) if _letters(part) else _solid(part) in _solid(shown)


def _lines(text: str) -> int:
    return sum(bool(_solid(line)) for line in text.splitlines())


def _when(text: str) -> tuple[int | None, ...] | None:
    """Year, month, day, hour, minute and second of a date, a month or a time. None when it is none."""
    found = _WHEN.fullmatch(text.strip())
    if found is None or not any(found.groups()):
        return None
    year, month, day, hour, minute, second = (None if part is None else int(part) for part in found.groups())
    if year is not None and month is not None and (
        not 1 <= month <= 12 or (day is not None and not 1 <= day <= calendar.monthrange(year, month)[1])
    ):
        return None  # A page empties itself of the 31st of February without a word.
    return year, month, day, hour, minute, (second or 0) if hour is not None else None


def _date_keys(tops: list[float], when: tuple[int | None, ...]) -> list[str] | None:
    """What to type in each part of a date field, told apart by the highest number a part takes.

    Their order and names follow the user's language, and a page can allow less than a whole month
    or year. None when the parts do not fit the date, or fit it in more than one way.
    """
    names = ("year", "month", "day", "hour", "minute", "second")
    given = {name: value for name, value in zip(names, when, strict=True) if value is not None}
    halves: list[int | None] = [at for at, top in enumerate(tops) if top == 2 and "hour" in given]
    ways: list[list[str]] = []
    # Morning or afternoon also ends at 2, as a month up to February does.
    for half in halves or [None]:
        rest = [top for at, top in enumerate(tops) if at != half]
        wanted = dict(given)
        if len(rest) == len(wanted) - 1 and wanted.get("second") == 0:
            del wanted["second"]  # Most fields show no seconds.
        if len(rest) != len(wanted):
            continue
        most = {"year": math.inf, "month": 12, "day": 31, "hour": 23 if half is None else 12, "minute": 59, "second": 59}
        for order in itertools.permutations(wanted):
            clock = [name for name in order if name in names[3:]]
            if order[len(order) - len(clock):] != tuple(clock) or clock != [name for name in names if name in clock]:
                continue  # Everywhere the date comes before the time, and hours before minutes.
            keys = []
            for name, top in zip(order, rest, strict=True):
                value = wanted[name]
                if name == "hour" and half is not None:
                    value = value % 12 or (0 if top == 11 else 12)
                if value > top or top > most[name] or (name == "year") != (top > 999):
                    break
                keys.append(f"{value:04d}" if name == "year" else f"{value:02d}")
            else:
                if half is not None:
                    keys.insert(half, "a" if given["hour"] < 12 else "p")
                if keys not in ways:
                    ways.append(keys)
    return ways[0] if len(ways) == 1 else None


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

    def focus(self, pid: int, window: Any, *, bars: bool = False) -> Any:
        """The control with the keyboard focus, when it is in ``window``. Never a password.

        A browser's find bar is a small window of its own. ``bars`` counts it as part of ``window``.
        """
        host = self._host
        app = host.application(pid)
        element = host.get(app, "AXFocusedUIElement")
        if element is None:
            return None
        inside = host.get(element, "AXWindow")
        if not host.same(inside, window) and not (
            bars and inside is not None and host.get(inside, "AXSubrole") == "AXUnknown"
            and host.same(host.get(app, "AXFocusedWindow"), window)
        ):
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
        web = in_page(host, field)
        if web and self._hint_only(field):
            return True
        empty = web and _blank(old)
        if empty and not self._select(field, (0, _units(old))):
            return True  # Only the empty line that a rich text box begins with.
        chosen = self._select_all(pid, window, field, old)
        if not chosen or not host.same(self.focus(pid, window), field):
            return False
        post = self._poster()
        for down in (True, False):
            post(pid, self._event(KEY_CODES["delete"], down))
        if empty:
            # An empty rich text box shows the line it would begin with, and keeps it.
            until(lambda: not host.get(field, "AXValue"), 0.3)
            return _blank(host.get(field, "AXValue") or "")

        def gone() -> bool:
            now = host.get(field, "AXValue") or ""
            if not web:
                return not now
            return _blank(now) or self._hint_only(field) or (now != old and self._drawn(field, now))

        if chosen == "hint":
            until(gone, 0.3)
            if host.get(field, "AXValue") == old:
                return True  # Real text would have gone, and this could not even be selected.
        if until(gone, 0.4) or (web and self._drawn(field, old)) or until(gone, 0.6):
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
            if host.children(field):
                return self._type_in_front(pid, window, field, text, old, expected, place)
            # A browser takes keys only while it is the front app. A value it takes always.
            arrived = set_value(host, pid, field, expected)
            if arrived is not None and host.children(field):
                # Empty, a rich text box looks like any other. It shows the text, but its page knows nothing.
                old = str(host.get(field, "AXValue") or "")
                try:
                    if self._type_in_front(pid, window, field, expected, old, expected, (0, _units(old))):
                        return True
                except InterruptedInputError:
                    raise
                except DeviceError as error:
                    raise InterruptedInputError(
                        f"The text stands in the field, but the page does not know of it yet. {error}",
                        hint="Type the same text into this field again, with clear, before you send it.",
                    ) from error
                raise InterruptedInputError(
                    "The text stands in the field, but the page does not know of it.",
                    hint="Look at the window before continuing.",
                )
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
        """Real keys for a part of a page that takes no value, such as a message box.

        A rich text box takes a value and shows it, but its page is never told: a chat would send
        nothing. Only keys count there. Such a box has parts inside, which a plain field never has.
        """
        host = self._host
        lines = text.replace("\r\n", "\n").split("\n")
        if any(ord(char) < 32 for line in lines for char in line) or (len(lines) > 1 and not host.children(field)):
            return False

        def shown() -> str:
            return str(host.get(field, "AXValue") or "")

        def differs(before: str) -> bool:
            return shown() != before

        def doubt(message: str) -> InterruptedInputError:
            return InterruptedInputError(
                message, hint="Look at the window before continuing. Do not type it again."
            )

        def ours() -> bool:
            return bool(host.same(self.focus(pid, window), field))

        def still() -> None:
            """A part has been sent. The rest may only follow it into the same field."""
            if front.touched() or not ours():
                raise doubt("The cursor left the field, or the user came back. The rest was not typed.")

        self.await_user(pid)
        with host.in_front(pid, window) as front:
            if front.ready and until(ours, 0.5):
                # In front the page catches up, and the value it was given can arrive after all.
                if until(lambda: shown() != old, 0.3):
                    if _letters(shown()) == _letters(expected) and not host.children(field):
                        return True
                    raise doubt("The field changed while AuA was about to type. Nothing more was sent.")
                whole = place == (0, _units(old))
                empty = _blank(old) or self._hint_only(field)
                if empty or (
                    bool(self._select_all(pid, window, field, old)) if whole else self._select(field, place)
                ):
                    front.leave_to_user()
                    if not ours():
                        raise DeviceError(
                            "The cursor left the field. Nothing was typed.", code="input_not_sent",
                            hint="Look at the window, then try again.",
                        )
                    if whole and not empty and _letters(old) == _letters(expected):
                        # The same text again proves nothing, so the old one has to go first.
                        if not self.clear(pid, window):
                            raise doubt("The field did not empty itself. Nothing was typed.")
                        old = shown()
                        still()
                    for at, line in enumerate(lines):
                        if at:
                            # Return alone sends in many chats. With Shift it is only a line break.
                            typed = "".join(lines[:at])
                            if not until(lambda: _holds(shown(), typed), 1.0):  # noqa: B023
                                raise doubt("Only a part of the text arrived. The rest was not typed.")
                            before = shown()
                            still()
                            self._soft_break(pid)
                            until(partial(differs, before), 0.5)
                            now = shown()
                            if _solid(typed) and not (_holds(now, before) and _holds(now, typed)):
                                raise doubt("The text went away at a line break. The rest was not typed.")
                            still()
                        if line:
                            self.letters(pid, line)
                    if until(
                        lambda: shown() != old and _holds(shown(), "".join(lines)),
                        1.0 + len(text) / 1000,
                    ):
                        left = _solid(old) if whole else ""
                        if left and _solid(shown()).replace(_solid(text), "", 1) == left:
                            raise doubt("The new text arrived, but the old text is still there too.")
                        if not until(lambda: _lines(shown()) >= _lines(text), 0.5):
                            raise doubt("The text arrived, but its line breaks did not.")
                        return True
                    raise doubt("The text was sent, but the field shows something else.")
        raise DeviceError(
            "This part of the page did not take the text. Nothing was typed.", code="input_not_sent",
            hint="Tap into the field and try again, or use `--platform chrome` for this page.",
        )

    def fill_date(self, pid: int, window: Any, field: Any, text: str) -> None:
        """Give a date or time field of a page its value. It takes only real keys, part by part."""
        host, when = self._host, _when(text)
        parts: list[Any] = []
        look = host.children(field)
        for _ in range(3):  # the parts sit in a group or two
            parts += [each for each in look if host.get(each, "AXRole") == "AXIncrementor"]
            look = [kid for each in look for kid in host.children(each)]
        keys = None if when is None else _date_keys([float(host.get(p, "AXMaxValue") or 0) for p in parts], when)
        if not keys:
            raise UsageError(
                f"This field does not take {text!r}. Nothing was typed.",
                hint="Write a date as 2027-03-04, a time as 09:45, both as 2027-03-04T09:45.",
            )

        def shown() -> str:
            return str(host.get(field, "AXValue") or "")

        numbers = [{"a": 1, "p": 2}.get(each) or int(each) for each in keys]

        def arrived() -> bool:
            # The parts are right at once. The value of the whole field can stay behind for long.
            return [host.get(part, "AXValue") for part in parts] == numbers

        if arrived():
            return
        self.await_user(pid)
        sent = False

        def has_focus(part: Any) -> bool:
            return host.same(host.get(host.application(pid), "AXFocusedUIElement"), part)

        with host.in_front(pid, window) as front:
            for part, digits in zip(parts, keys, strict=True):
                host.set(part, "AXFocused", True)
                if not front.ready or not until(
                    partial(has_focus, part), 0.6
                ):
                    break
                if sent and front.touched():
                    break  # Half a date is there, and that has to be said.
                front.leave_to_user()
                sent = True
                for digit in digits:
                    self.letters(pid, digit)
                    time.sleep(0.02)
            else:
                if until(arrived, 1.0):
                    return
        if sent:
            raise InterruptedInputError(
                f"The date was sent, but the field shows {shown() or 'nothing'}.",
                hint="Look at the window before continuing.",
            )
        raise DeviceError(
            "The date field did not take the keyboard. Nothing was typed.", code="input_not_sent",
            hint="Try again, or use `--platform chrome` for this page.",
        )

    def await_user(self, pid: int) -> None:
        """Where the user is in this very app, nothing else waits for a pause in their typing."""
        host = self._host
        if host.front() == pid and not until(lambda: host.idle_seconds() >= 1.0, 8.0):
            raise DeviceError(
                "The user is typing in this app right now. Nothing was typed.",
                code="macos_user_busy", hint="Try again in a moment.",
            )

    def _soft_break(self, pid: int) -> None:
        self._held(pid, KEY_CODES["return"], self._host._quartz.kCGEventFlagMaskShift)

    def _held(self, pid: int, code: int, modifier: int) -> None:
        """Press a key together with a modifier."""
        for down in (True, False):
            event = self._event(code, down)
            self._host._quartz.CGEventSetFlags(event, modifier)
            self._poster()(pid, event)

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

    def to_edge(self, pid: int, window: Any, *, end: bool) -> bool:
        """Put the cursor before or after all the text of the focused field. False when it did not move there."""
        field = self.field(pid, window)
        letters = self._host.get(field, "AXNumberOfCharacters") if field is not None else None
        return isinstance(letters, int) and self._select(field, (letters if end else 0, 0))

    def _select_all(self, pid: int, window: Any, field: Any, shown: str) -> str:
        """Select the whole text and read back that it is selected. A page must be in front.

        Says what it found: "text", "hint" when there is only a drawn hint, or nothing when it failed.
        """
        host = self._host
        if self._select(field, (0, _units(shown))):
            return "text"
        if not in_page(host, field):
            return ""
        hint = self._drawn(field, shown, whole=False)
        if not host.same(self.focus(pid, window), field):
            return ""
        # Between paragraphs the text has line breaks that a browser does not count as places.
        self._held(pid, _KEY_A, host._quartz.kCGEventFlagMaskCommand)

        wanted = _solid(shown)
        if not wanted:
            return ""
        if hint:
            return "hint"
        return "text" if until(
            lambda: _solid(str(host.get(field, "AXSelectedText") or "")) == wanted, 0.5
        ) else ""

    def _drawn(self, field: Any, shown: str, *, whole: bool = True) -> bool:
        """Whether the text shown is a hint that the page only draws. None of it can be selected.

        Real text always lets its first letter be selected, even where the whole of it does not.
        """
        def none() -> bool:
            chosen = self._host.get(field, "AXSelectedText")
            return isinstance(chosen, str) and _blank(chosen)

        if not whole and not none():
            return False  # The caller has just tried the whole of it.
        for wanted in ((0, 1), (0, _units(shown)))[: 1 + whole]:
            if self._select(field, wanted) or not none():
                return False
        return True

    def _hint_only(self, field: Any) -> bool:
        """Whether the text in a rich text box is only its grey hint, such as "Type a message".

        Some editors put the hint into the box itself, right before the mark of an empty line. It
        looks like text that was written, and an editor whose hint gets selected takes no more keys.
        """
        host, look = self._host, self._host.children(field)
        while len(look) == 1:
            look = host.children(look[0])
        return (
            len(look) == 2 and all(host.get(each, "AXRole") == "AXStaticText" for each in look)
            and str(host.get(look[1], "AXValue") or "").strip("\n") in set(_MARKS)
            and not host.settable(look[0], "AXValue")  # text that was written can be changed
        )

    def takes(self, focused: Any, key: str) -> bool:
        """Whether a key does there what it says. Elsewhere Page Down can change a value."""
        if key not in {"home", "end", "pageup", "pagedown"}:
            return True
        return self._host.get(focused, "AXRole") in FIELD_ROLES | _LISTS

    def press(self, pid: int, window: Any, key: str, *, bars: bool = False) -> bool:
        """Press one plain key. False when it was not sent."""
        focused = self.focus(pid, window, bars=bars) if plain_key(key) else None
        if focused is None or not self.takes(focused, key):
            return False
        self.await_user(pid)
        code = KEY_CODES.get(key)
        if code is None:
            self.letters(pid, key)
            return True
        post = self._poster()
        for down in (True, False):
            post(pid, self._event(code, down))
        return True


__all__ = ["DATE_ROLES", "FIELD_ROLES", "KEY_CODES", "Typist", "plain_key"]
