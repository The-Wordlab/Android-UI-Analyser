"""Post one scroll-wheel gesture to one window of one Mac process.

Runs as its own short process (``python macos_wheel.py <json>``), so a fault inside a macOS
framework cannot take AuA down and tests can replace it through the command runner. Standard
library only. The events are addressed to the process and window: the user's pointer, the front
app and the keyboard focus stay as they are, and no key or button is ever sent.

Prints ``{"posted": n}``. ``posted: 0`` with a ``reason`` means nothing was sent.
"""

from __future__ import annotations

import ctypes
import json
import sys
import time
from typing import Any

_FRAMEWORK = "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
_HID_STATE = 1
_PIXELS = 0
_ONE_WINDOW = 8  # kCGWindowListOptionIncludingWindow
_SINT64 = 4  # kCFNumberSInt64Type
# CGEvent fields that address an event to a process and one of its windows.
FIELD_TARGET_PID = 40
FIELD_WINDOW = 51
FIELD_WINDOW_UNDER_POINTER = 91
FIELD_WINDOW_HANDLING = 92
FIELD_DELTA_Y = 96  # kCGScrollWheelEventPointDeltaAxis1
_STEP = 120  # points per event, about one flick of a wheel
_GAP_S = 0.008


class Point(ctypes.Structure):
    _fields_ = (("x", ctypes.c_double), ("y", ctypes.c_double))


def _library() -> Any:
    lib = ctypes.CDLL(_FRAMEWORK)
    pointer, number = ctypes.c_void_p, ctypes.c_int64
    signatures: dict[str, tuple[Any, tuple[Any, ...]]] = {
        "CGPreflightPostEventAccess": (ctypes.c_bool, ()),
        "CGEventSourceCreate": (pointer, (ctypes.c_int32,)),
        "CGEventCreateScrollWheelEvent2": (
            pointer,
            (pointer, ctypes.c_uint32, ctypes.c_uint32, *(ctypes.c_int32,) * 3),
        ),
        "CGEventSetLocation": (None, (pointer, Point)),
        "CGEventSetWindowLocation": (None, (pointer, Point)),
        "CGEventSetIntegerValueField": (None, (pointer, ctypes.c_uint32, number)),
        "CGEventGetIntegerValueField": (number, (pointer, ctypes.c_uint32)),
        "CGEventPostToPid": (None, (ctypes.c_int32, pointer)),
        "CGWindowListCopyWindowInfo": (pointer, (ctypes.c_uint32, ctypes.c_uint32)),
        "CFArrayGetCount": (ctypes.c_long, (pointer,)),
        "CFArrayGetValueAtIndex": (pointer, (pointer, ctypes.c_long)),
        "CFDictionaryGetValue": (pointer, (pointer, pointer)),
        "CFNumberGetValue": (ctypes.c_bool, (pointer, ctypes.c_long, pointer)),
        "CFRelease": (None, (pointer,)),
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


def steps(distance: int) -> list[int]:
    """*distance* split into wheel-sized moves that add up to it exactly."""
    sign = 1 if distance > 0 else -1
    whole, rest = divmod(abs(distance), _STEP)
    return [sign * _STEP] * whole + ([sign * rest] if rest else [])


def make_event(lib: Any, request: dict[str, Any], dx: int, dy: int) -> Any:
    """One wheel event stamped with its process, window and position. Not yet sent."""
    source = lib.CGEventSourceCreate(_HID_STATE)
    event = lib.CGEventCreateScrollWheelEvent2(source, _PIXELS, 2, dy, dx, 0)
    if source:
        lib.CFRelease(source)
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


def scroll(request: dict[str, Any]) -> dict[str, Any]:
    try:
        lib = _library()
    except (OSError, AttributeError) as exc:
        return {"posted": 0, "reason": f"unsupported: {exc}"}
    if not lib.CGPreflightPostEventAccess():
        return {"posted": 0, "reason": "no permission to post events"}
    if window_owner(lib, request["window_id"]) != request["pid"]:
        return {"posted": 0, "reason": "the window changed"}
    horizontal, vertical = steps(request["dx"]), steps(request["dy"])
    moves = [(dx, 0) for dx in horizontal] + [(0, dy) for dy in vertical]
    events = [make_event(lib, request, dx, dy) for dx, dy in moves]
    if None in events:
        return {"posted": 0, "reason": "the event could not be made"}
    for event in events:
        lib.CGEventPostToPid(request["pid"], event)
        lib.CFRelease(event)
        time.sleep(_GAP_S)
    return {"posted": len(events)}


if __name__ == "__main__":
    print(json.dumps(scroll(json.loads(sys.argv[1]))))
