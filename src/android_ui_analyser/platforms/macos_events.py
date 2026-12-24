"""Post one input gesture to one window of one Mac process.

Three gestures, for what Peekaboo refuses or an app ignores: a scroll wheel, a left click, and a
navigation key for a list that has the keyboard focus. The keys are a fixed table, so nothing
here can type, submit or delete.

Runs as its own short process (``python macos_events.py <json>``), so a fault inside a macOS
framework cannot take AuA down and tests can replace it through the command runner. Standard
library only. The events are addressed to the process and window: the user's pointer, the front
app and the keyboard focus stay as they are.

Prints ``{"posted": n}``. ``posted: 0`` with a ``reason`` means nothing was sent.
"""

from __future__ import annotations

import ctypes
import json
import sys
import time
from typing import Any

_FRAMEWORK = "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
_SKYLIGHT = "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight"
_HID_STATE = 1
_PIXELS = 0
_ONE_WINDOW = 8  # kCGWindowListOptionIncludingWindow
_SINT64 = 4  # kCFNumberSInt64Type
_UTF8 = 0x08000100
_AX_POINT, _AX_SIZE = 1, 2  # kAXValueCGPointType, kAXValueCGSizeType
# CGEvent fields that address an event to a process and one of its windows.
FIELD_CLICK_STATE = 1
FIELD_KEYCODE = 9
FIELD_TARGET_PID = 40
FIELD_WINDOW = 51
FIELD_WINDOW_UNDER_POINTER = 91
FIELD_WINDOW_HANDLING = 92
FIELD_DELTA_Y = 96  # kCGScrollWheelEventPointDeltaAxis1
_MOVED, _LEFT_DOWN, _LEFT_UP = 5, 1, 2
_STEP = 120  # points per event, about one flick of a wheel
_GAP_S = 0.008
_EDGE = 2.0  # points
_LEAST_VISIBLE = 8.0

NAVIGATION_KEYS = {"home": 115, "pageup": 116, "end": 119, "pagedown": 121}
#: Focus in one of these means a navigation key scrolls or moves a selection.
LIST_ROLES = frozenset({"AXList", "AXTable", "AXOutline", "AXBrowser", "AXScrollArea"})


class Point(ctypes.Structure):
    _fields_ = (("x", ctypes.c_double), ("y", ctypes.c_double))


def _library() -> Any:
    lib = ctypes.CDLL(_FRAMEWORK)
    pointer, number = ctypes.c_void_p, ctypes.c_int64
    boolean, error = ctypes.c_bool, ctypes.c_int32
    signatures: dict[str, tuple[Any, tuple[Any, ...]]] = {
        "CGPreflightPostEventAccess": (boolean, ()),
        "CGEventSourceCreate": (pointer, (ctypes.c_int32,)),
        "CGEventCreateScrollWheelEvent2": (
            pointer,
            (pointer, ctypes.c_uint32, ctypes.c_uint32, *(ctypes.c_int32,) * 3),
        ),
        "CGEventCreateMouseEvent": (pointer, (pointer, ctypes.c_uint32, Point, ctypes.c_uint32)),
        "CGEventCreateKeyboardEvent": (pointer, (pointer, ctypes.c_uint16, boolean)),
        "CGEventSetFlags": (None, (pointer, ctypes.c_uint64)),
        "CGEventSetLocation": (None, (pointer, Point)),
        "CGEventSetWindowLocation": (None, (pointer, Point)),
        "CGEventSetIntegerValueField": (None, (pointer, ctypes.c_uint32, number)),
        "CGEventGetIntegerValueField": (number, (pointer, ctypes.c_uint32)),
        "CGEventPostToPid": (None, (ctypes.c_int32, pointer)),
        "CGWindowListCopyWindowInfo": (pointer, (ctypes.c_uint32, ctypes.c_uint32)),
        "CFArrayGetCount": (ctypes.c_long, (pointer,)),
        "CFArrayGetValueAtIndex": (pointer, (pointer, ctypes.c_long)),
        "CFDictionaryGetValue": (pointer, (pointer, pointer)),
        "CFNumberGetValue": (boolean, (pointer, ctypes.c_long, pointer)),
        "CFStringCreateWithCString": (pointer, (pointer, ctypes.c_char_p, ctypes.c_uint32)),
        "CFStringGetCString": (
            boolean,
            (pointer, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32),
        ),
        "CFRelease": (None, (pointer,)),
        "AXUIElementCreateApplication": (pointer, (ctypes.c_int32,)),
        "AXUIElementSetMessagingTimeout": (error, (pointer, ctypes.c_float)),
        "AXUIElementCopyAttributeValue": (error, (pointer, pointer, pointer)),
        "_AXUIElementGetWindow": (error, (pointer, pointer)),
        "AXValueGetValue": (boolean, (pointer, ctypes.c_uint32, pointer)),
    }
    for name, (result, arguments) in signatures.items():
        function = getattr(lib, name)  # AttributeError: this macOS lacks the call
        function.restype, function.argtypes = result, arguments
    return lib


def window_owner(lib: Any, window_id: int) -> int | None:
    """The process that owns the window now."""
    windows = lib.CGWindowListCopyWindowInfo(_ONE_WINDOW, window_id)
    if not windows:
        return None
    try:
        if lib.CFArrayGetCount(windows) != 1:
            return None
        key = ctypes.c_void_p.in_dll(lib, "kCGWindowOwnerPID")
        value = lib.CFDictionaryGetValue(lib.CFArrayGetValueAtIndex(windows, 0), key)
        owner = ctypes.c_int64()
        if not value or not lib.CFNumberGetValue(value, _SINT64, ctypes.byref(owner)):
            return None
        return int(owner.value)
    finally:
        lib.CFRelease(windows)


# -- the keyboard focus -------------------------------------------------------------------------


def _attribute(lib: Any, element: Any, name: str) -> Any:
    """One accessibility attribute as a retained object, or None."""
    key = lib.CFStringCreateWithCString(None, name.encode(), _UTF8)
    value = ctypes.c_void_p()
    try:
        failed = lib.AXUIElementCopyAttributeValue(element, key, ctypes.byref(value))
    finally:
        lib.CFRelease(key)
    return value.value if not failed else None


def _string(lib: Any, value: Any) -> str | None:
    buffer = ctypes.create_string_buffer(256)
    read = value and lib.CFStringGetCString(value, buffer, len(buffer), _UTF8)
    return buffer.value.decode("utf-8", "replace") if read else None


def _pair(lib: Any, value: Any, kind: int) -> tuple[float, float] | None:
    # A CGSize is two doubles, the same as a CGPoint.
    pair = Point()
    if not value or not lib.AXValueGetValue(value, kind, ctypes.byref(pair)):
        return None
    return pair.x, pair.y


def focused_element(lib: Any, pid: int) -> dict[str, Any] | None:
    """Role, window and frame of what has this process's keyboard focus."""
    app = lib.AXUIElementCreateApplication(pid)
    if not app:
        return None
    held = [app]
    try:
        lib.AXUIElementSetMessagingTimeout(app, 1.0)
        element = _attribute(lib, app, "AXFocusedUIElement")
        if not element:
            return None
        held.append(element)
        values = {
            name: _attribute(lib, element, name)
            for name in ("AXRole", "AXPosition", "AXSize", "AXWindow")
        }
        held += [value for value in values.values() if value]
        window = ctypes.c_uint32()
        failed = lib._AXUIElementGetWindow(values["AXWindow"] or element, ctypes.byref(window))
        origin = _pair(lib, values["AXPosition"], _AX_POINT)
        size = _pair(lib, values["AXSize"], _AX_SIZE)
        return {
            "role": _string(lib, values["AXRole"]),
            "window_id": None if failed else int(window.value),
            "frame": None
            if origin is None or size is None
            else [origin[0], origin[1], origin[0] + size[0], origin[1] + size[1]],
        }
    finally:
        for value in reversed(held):
            lib.CFRelease(value)


def why_not_focused_list(focus: dict[str, Any] | None, request: dict[str, Any]) -> str | None:
    """Why a navigation key must not be sent now, or None when a visible list will take it.

    A list's frame can be its whole content, far taller than the window. What counts is that a
    part of it shows in the window the caller read.
    """
    if focus is None or not focus.get("frame"):
        return "nothing in this app reports the keyboard focus"
    if focus["window_id"] != request["window_id"]:
        return "the keyboard focus is in another window"
    if focus["role"] not in LIST_ROLES:
        return "the keyboard focus is not in a list"
    left, top, right, bottom = focus["frame"]
    x1, y1, x2, y2 = request["visible"]
    if min(right, x2) - max(left, x1) < _LEAST_VISIBLE or (
        min(bottom, y2) - max(top, y1) < _LEAST_VISIBLE
    ):
        return "the focused list is not visible in the window"
    wanted = request.get("list")
    if wanted is not None and (
        focus["role"] != wanted["role"]
        or abs(left - wanted["left"]) > _EDGE
        or abs(right - wanted["right"]) > _EDGE
    ):
        return "the keyboard focus is in another list"
    return None


# -- gestures -----------------------------------------------------------------------------------


def steps(distance: int) -> list[int]:
    """*distance* split into wheel-sized moves that add up to it exactly."""
    sign = 1 if distance > 0 else -1
    whole, rest = divmod(abs(distance), _STEP)
    return [sign * _STEP] * whole + ([sign * rest] if rest else [])


def _address(lib: Any, event: Any, request: dict[str, Any]) -> Any:
    """Stamp a pointer event with its process, window and position."""
    if not event:
        return None
    lib.CGEventSetLocation(event, Point(*request["screen"]))
    lib.CGEventSetWindowLocation(event, Point(*request["window"]))
    for field, value in (
        (FIELD_TARGET_PID, request["pid"]),
        (FIELD_WINDOW, request["window_id"]),
        (FIELD_WINDOW_UNDER_POINTER, request["window_id"]),
        (FIELD_WINDOW_HANDLING, request["window_id"]),
    ):
        lib.CGEventSetIntegerValueField(event, field, value)
    return event


def wheel_events(lib: Any, source: Any, request: dict[str, Any]) -> list[tuple[Any, float]]:
    """Each event with the pause after it. Nothing is sent here."""
    moves = [(dx, 0) for dx in steps(request["dx"])] + [(0, dy) for dy in steps(request["dy"])]
    return [
        (
            _address(
                lib, lib.CGEventCreateScrollWheelEvent2(source, _PIXELS, 2, dy, dx, 0), request
            ),
            _GAP_S,
        )
        for dx, dy in moves
    ]


def click_events(lib: Any, source: Any, request: dict[str, Any]) -> list[tuple[Any, float]]:
    """One left click, or two. The leading move only tells the window where the click will be."""
    events = []
    presses = [
        (kind, count, pause)
        for count in range(1, 1 + request.get("clicks", 1))
        for kind, pause in ((_LEFT_DOWN, 0.028), (_LEFT_UP, 0.04))
    ]
    for kind, clicks, pause in ((_MOVED, 0, 0.012), *presses):
        event = _address(
            lib, lib.CGEventCreateMouseEvent(source, kind, Point(*request["screen"]), 0), request
        )
        if event:
            lib.CGEventSetIntegerValueField(event, FIELD_CLICK_STATE, clicks)
        events.append((event, pause))
    return events


def key_events(lib: Any, source: Any, request: dict[str, Any]) -> list[tuple[Any, float]]:
    """One press of a navigation key, with no modifier even if the user holds one."""
    code = NAVIGATION_KEYS[request["key"]]
    events = []
    for down in (True, False):
        event = lib.CGEventCreateKeyboardEvent(source, code, down)
        if event:
            lib.CGEventSetFlags(event, 0)
            lib.CGEventSetIntegerValueField(event, FIELD_TARGET_PID, request["pid"])
        events.append((event, 0.001))
    return events


def _key_poster(lib: Any) -> Any:
    """Background apps take keys through SkyLight; the public call is the fallback."""
    try:
        post = ctypes.CDLL(_SKYLIGHT).SLEventPostToPid
    except (OSError, AttributeError):
        return lib.CGEventPostToPid
    post.restype, post.argtypes = None, (ctypes.c_int32, ctypes.c_void_p)
    return post


def perform(request: dict[str, Any]) -> dict[str, Any]:
    build = {"wheel": wheel_events, "click": click_events, "key": key_events}[request["gesture"]]
    try:
        lib = _library()
    except (OSError, AttributeError) as exc:
        return {"posted": 0, "reason": f"this macOS does not support it: {exc}"}
    if not lib.CGPreflightPostEventAccess():
        return {"posted": 0, "reason": "no permission to post events"}
    source = lib.CGEventSourceCreate(_HID_STATE)
    events = build(lib, source, request)
    if source:
        lib.CFRelease(source)
    if any(event is None for event, _ in events):
        return {"posted": 0, "reason": "the event could not be made"}
    post = lib.CGEventPostToPid
    if request["gesture"] == "key":
        post = _key_poster(lib)
    # The last looks before sending: the same window, and for a key the same kind of focus.
    if window_owner(lib, request["window_id"]) != request["pid"]:
        return {"posted": 0, "reason": "the window changed"}
    if request["gesture"] == "key":
        refusal = why_not_focused_list(focused_element(lib, request["pid"]), request)
        if refusal is not None:
            return {"posted": 0, "reason": refusal}
    for event, pause in events:
        post(request["pid"], event)
        lib.CFRelease(event)
        time.sleep(pause)
    return {"posted": len(events)}


if __name__ == "__main__":
    print(json.dumps(perform(json.loads(sys.argv[1]))))
