"""In-process access to this Mac: Accessibility, windows, pictures and the front app.

One warm AuA helper answers from here in milliseconds. Peekaboo starts a process for each
question, so it is kept for typed text, raw keys and coordinate clicks.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import plistlib
import time
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar
from xml.parsers.expat import ExpatError

from ..errors import DeviceError
from .macos_access import require_local
from .macos_ax import Accessibility, load_names
from .macos_tools import ACCESS_HINT

Rect = tuple[float, float, float, float]
_T = TypeVar("_T")
_QUARTZ_NAMES = (
    "CGEventCreateKeyboardEvent", "CGEventKeyboardSetUnicodeString", "CGEventPostToPid", "CGEventSetFlags",
    "CGEventSourceSecondsSinceLastEventType", "CGSessionCopyCurrentDictionary", "CGWindowListCopyWindowInfo",
    "kCGEventFlagMaskCommand", "kCGEventFlagMaskShift",
    "kCGEventFlagsChanged", "kCGEventLeftMouseDown", "kCGEventSourceStateHIDSystemState", "kCGNullWindowID",
    "kCGWindowListExcludeDesktopElements", "kCGWindowListOptionOnScreenOnly",
)


def until(check: Callable[[], _T], seconds: float) -> _T:
    end = time.monotonic() + seconds
    while not (found := check()) and time.monotonic() < end:
        time.sleep(0.01)
    return found


@dataclass
class Front:
    """One short spell in front. ``ready`` is false when the app never got there."""

    ready: bool = False
    seconds: float = 0.0
    touched: Callable[[], bool] = lambda: False
    """Whether the user has pressed a key or moved the mouse since the spell began."""

    def wait(self, check: Callable[[], _T], seconds: float) -> _T:
        """Wait for ``check``, but never hold the front against the user."""
        found = until(lambda: check() or self.touched(), seconds)
        self.leave_to_user()
        return found  # type: ignore[return-value]

    def leave_to_user(self) -> None:
        if self.touched():
            raise DeviceError(
                "The user started typing or moved the mouse, so AuA gave the front back.",
                code="macos_user_busy",
                hint="The step was not done. Look at the window, and try again when the Mac is free.",
            )


_INPUT_KINDS = range(1, 32)  # keys, buttons, moves, scrolling, gestures and media keys
_QUIET_S = 3.0  # a pause between two words is shorter
_LAUNCHERS = frozenset({"Spotlight", "Raycast", "Alfred"})  # they show a window only while the user is in it
_LAUNCH_S = 2.0  # from Return in a launcher until the app it opens is in front


@dataclass(frozen=True)
class ScreenWindow:
    window_id: int
    pid: int
    owner: str
    title: str
    layer: int
    rect: Rect  # x, y, width, height


class MacHost(Accessibility):
    """The host calls that need no helper process."""

    borrowing = False  # AuA itself has the front for a moment

    def __init__(self) -> None:
        require_local()
        try:
            super().__init__()
            import Quartz
        except ImportError:
            raise DeviceError(
                "Missing Mac Accessibility support.", code="macos_accessibility_missing",
                hint="Install android-ui-analyser[apple] on this Mac.",
            ) from None
        load_names(Quartz, _QUARTZ_NAMES)
        if not self.trusted():
            raise DeviceError("Mac access is required.", code="macos_access_required", hint=ACCESS_HINT)
        self._quartz = Quartz
        self._launcher_seen = float("-inf")
        self._window_number: Any = None
        self.pages: dict[int, tuple[float, float]] = {}  # a point in the web page an app showed last

    # -- elements ------------------------------------------------------------------------

    def application(self, pid: int) -> Any:
        app = self.ax.AXUIElementCreateApplication(pid)
        self.ax.AXUIElementSetMessagingTimeout(app, 2.0)
        return app

    def children(self, element: Any) -> list[Any]:
        return list(self.get(element, "AXChildren") or ())

    def actions(self, element: Any) -> tuple[str, ...]:
        error, names = self.ax.AXUIElementCopyActionNames(element, None)
        return () if error else tuple(str(name) for name in names or ())

    def owner(self, element: Any) -> int | None:
        error, pid = self.ax.AXUIElementGetPid(element, None)
        return None if error else int(pid)

    def set(self, element: Any, name: str, value: Any) -> None:
        # Some views report an error for a change they do make. Callers read the result back.
        self.ax.AXUIElementSetAttributeValue(element, name, value)

    def settable(self, element: Any, name: str) -> bool:
        error, found = self.ax.AXUIElementIsAttributeSettable(element, name, None)
        return not error and bool(found)

    def touch(self, pid: int, point: tuple[float, float]) -> None:
        """Ask an app what is at a point. Nothing changes, but a covered web page catches up.

        A page behind other windows reports each change only when it is asked something next.
        """
        self.ax.AXUIElementCopyElementAtPosition(self.application(pid), *point, None)

    def at(self, pid: int, point: tuple[float, float]) -> Any:
        """What the app itself says is on top at a point, or None when it does not say."""
        error, found = self.ax.AXUIElementCopyElementAtPosition(self.application(pid), *point, None)
        return None if error else found

    def perform(self, element: Any, action: str) -> int:
        """The Accessibility error code: 0 when the app confirmed the action."""
        return int(self.ax.AXUIElementPerformAction(element, action))

    def window_id(self, window: Any) -> int | None:
        """The window server's number for an Accessibility window."""
        if self._window_number is None:
            try:
                library = ctypes.CDLL(
                    "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
                )
                call = library._AXUIElementGetWindow
                call.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
                call.restype = ctypes.c_int32
                self._window_number = call
            except (OSError, AttributeError):
                self._window_number = False
        if not self._window_number:
            return None
        import objc

        number = ctypes.c_uint32()
        failed = self._window_number(objc.pyobjc_id(window), ctypes.byref(number))
        return None if failed or not number.value else int(number.value)

    # -- files ---------------------------------------------------------------------------

    def path(self, url: Any) -> str | None:
        """The real path behind a file URL, or behind the file id that a panel hands out."""
        try:
            found = url.filePathURL() if url.isFileURL() else None
        except AttributeError:
            return None
        return None if found is None else unicodedata.normalize("NFC", str(found.path()))

    def canonical(self, file: str) -> str:
        # Spelled the way the panel spells it: links resolved, letter case as on disk.
        real = os.path.realpath(file)
        url = self.appkit.NSURL.fileURLWithPath_(real).fileReferenceURL()
        return self.path(url) or unicodedata.normalize("NFC", real)

    def display_name(self, path: str) -> str:
        return str(self.appkit.NSFileManager.defaultManager().displayNameAtPath_(path))

    # -- screen --------------------------------------------------------------------------

    def screen_windows(self) -> list[ScreenWindow]:
        """Windows on this Space from front to back. Titles need Screen Recording."""
        q = self._quartz
        options = q.kCGWindowListOptionOnScreenOnly | q.kCGWindowListExcludeDesktopElements
        found = []
        for window in q.CGWindowListCopyWindowInfo(options, q.kCGNullWindowID) or ():
            box = window.get("kCGWindowBounds") or {}
            found.append(ScreenWindow(
                int(window["kCGWindowNumber"]), int(window["kCGWindowOwnerPID"]),
                str(window.get("kCGWindowOwnerName") or ""), str(window.get("kCGWindowName") or ""),
                int(window.get("kCGWindowLayer") or 0),
                (float(box.get("X", 0)), float(box.get("Y", 0)),
                 float(box.get("Width", 0)), float(box.get("Height", 0))),
            ))
        return found

    def bundle_id(self, pid: int) -> str:
        app = self.appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        return "" if app is None else str(app.bundleIdentifier() or "")

    def app_name(self, pid: int) -> str:
        app = self.appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        return "" if app is None else str(app.localizedName() or "")

    # -- keyboard and front app ----------------------------------------------------------

    def key(self, pid: int, code: int, *, command_shift: bool = False) -> None:
        q = self._quartz
        flags = q.kCGEventFlagMaskCommand | q.kCGEventFlagMaskShift if command_shift else 0
        for down in (True, False):
            event = q.CGEventCreateKeyboardEvent(None, code, down)
            q.CGEventSetFlags(event, flags)
            q.CGEventPostToPid(pid, event)

    def locked(self) -> bool:
        return bool((self._quartz.CGSessionCopyCurrentDictionary() or {}).get("CGSSessionScreenIsLocked"))

    def check_unlocked(self) -> None:
        """Behind the lock screen apps show no windows, which looks like a fault of the app."""
        if self.locked():
            raise DeviceError(
                "The Mac is locked, so its windows cannot be used. Nothing was sent.", code="macos_locked",
                hint="Ask the user to unlock it, then try again. AuA never unlocks a Mac.",
            )

    def idle_seconds(self) -> float:
        """Since the user last used the keyboard, mouse or trackpad.

        The clock for any input is no good here: macOS winds it back for keys that AuA sends too,
        as an event of kind 0. AuA would wait for itself, or take itself for the user.
        """
        q = self._quartz
        return min(
            float(q.CGEventSourceSecondsSinceLastEventType(q.kCGEventSourceStateHIDSystemState, kind))
            for kind in _INPUT_KINDS
        )

    def switched(self, seconds: float = 1.5) -> bool:
        """Whether the user may just have changed apps: by a click, a shortcut or a launcher."""
        if time.monotonic() - self._launcher_seen < _LAUNCH_S:
            return True
        q = self._quartz
        return any(
            q.CGEventSourceSecondsSinceLastEventType(q.kCGEventSourceStateHIDSystemState, kind) < seconds
            for kind in (q.kCGEventLeftMouseDown, q.kCGEventFlagsChanged)
        )

    def front(self) -> int | None:
        # NSWorkspace answers from a cache that only a running event loop refreshes.
        windows = self.screen_windows()
        # An app opened from Spotlight takes no click, and Command may be long up. Its icon in the
        # menu bar is a window too, but a small one.
        if any(w.owner in _LAUNCHERS and w.rect[2] > 200 and w.rect[3] > 40 for w in windows):
            self._launcher_seen = time.monotonic()
        return next((window.pid for window in windows if window.layer == 0), None)

    def activate(self, pid: int) -> None:
        # macOS lets only the active app hand the front to another one. Accessibility may do it.
        self.set(self.application(pid), "AXFrontmost", True)
        if until(lambda: self.front() == pid, 0.3):
            return
        app = self.appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app is not None:
            app.activateWithOptions_(self.appkit.NSApplicationActivateIgnoringOtherApps)

    @contextlib.contextmanager
    def in_front(self, pid: int, window: Any = None) -> Iterator[Front]:
        """Borrow the front for one app, after a pause in typing, then give it back.

        The user's first key or mouse move ends the spell: what they type belongs elsewhere.
        """
        self.check_unlocked()
        previous, started, spell = self.front(), time.monotonic(), Front()

        def users_window() -> Any:
            """The window of this same app that the user is in, when it is another one."""
            if window is None or self.front() != pid:
                return None
            theirs = self.get(self.application(pid), "AXFocusedWindow")
            return None if theirs is None or self.same(theirs, window) else theirs

        if (previous != pid or users_window() is not None) and not until(lambda: self.idle_seconds() >= _QUIET_S, 12.0):
            raise DeviceError(
                "The user is busy at the keyboard or mouse, so AuA did not take the front window.",
                code="macos_user_busy", hint="Nothing was sent. Try again in a moment.",
            )
        previous, started, theirs = self.front(), time.monotonic(), users_window()
        self.borrowing = True
        if previous != pid or theirs is not None:
            # Only real keys and mouse moves count, not what AuA sends to one process.
            spell.touched = lambda: self.idle_seconds() < time.monotonic() - started
        try:
            if previous != pid:
                self.activate(pid)
            if window is not None:
                self.perform(window, "AXRaise")
            spell.ready = spell.wait(lambda: self.front() == pid, 1.5)
            yield spell
        finally:
            # The user may have moved on to another app meanwhile. That choice stands.
            if previous is not None and previous != pid and self.front() == pid:
                self.activate(previous)
            elif theirs is not None and self.front() == pid:
                self.perform(theirs, "AXRaise")
                self.set(theirs, "AXMain", True)
            self.borrowing = False
            spell.seconds = 0.0 if previous == pid and theirs is None else time.monotonic() - started


def read_plist(path: str | Path) -> dict[str, Any]:
    """A property list, or nothing when the file is missing or malformed."""
    try:
        found = plistlib.loads(Path(path).read_bytes())
    except (OSError, ValueError, ExpatError):
        return {}
    return found if isinstance(found, dict) else {}


def loose(text: str) -> str:
    """A name without case, accents, dots at the end or odd spaces."""
    plain = unicodedata.normalize("NFKD", text).casefold()
    plain = "".join(char for char in plain if not unicodedata.combining(char))
    return " ".join(plain.replace("…", " ").replace("...", " ").split()).rstrip(" .:")


def _spelled(letters: str, words: Sequence[str]) -> bool:
    """Whether ``letters`` run through the starts of the words in order: vscode, act mon."""
    if not letters:
        return True
    if not words:
        return False
    first = words[0]
    return any(
        first.startswith(letters[:size]) and _spelled(letters[size:], words[1:])
        for size in range(min(len(first), len(letters)), 0, -1)
    )


def matches(query: str, names: Sequence[str]) -> int:
    """How well ``query`` names one of ``names``: 0 is no match, higher is closer."""
    wanted, best = loose(query), 0
    for name in map(loose, names):
        if not wanted or not name:
            continue
        words = name.replace("-", " ").split()
        if name == wanted:
            score = 6
        elif wanted in words or wanted.replace(" ", "") == name.replace(" ", ""):
            score = 5
        elif name.startswith(wanted):
            score = 4
        elif all(any(word.startswith(part) for word in words) for part in wanted.split()):
            score = 3
        elif len(wanted) > 2 and wanted in name:
            score = 2
        else:
            score = 1 if len(wanted) > 1 and _spelled(wanted.replace(" ", ""), words) else 0
        best = max(best, score)
    return best


__all__ = ["Front", "MacHost", "ScreenWindow", "loose", "matches", "read_plist", "until"]
