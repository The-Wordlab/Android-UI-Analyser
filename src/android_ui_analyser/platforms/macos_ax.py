"""Direct reads and presses through the Mac Accessibility API. No prompts, no screenshots."""

from __future__ import annotations

import math
import threading
from typing import Any

# pyobjc looks a name up when it is first used, and two threads that do so at once break it
# ("KeyError: 'AXIsProcessTrusted'"). So every name AuA needs is looked up here, one at a time.
_LOADING = threading.Lock()
_AX_NAMES = (
    "AXIsProcessTrusted", "AXUIElementCopyActionNames", "AXUIElementCopyAttributeValue",
    "AXUIElementCopyElementAtPosition",
    "AXUIElementCopyMultipleAttributeValues", "AXUIElementCreateApplication",
    "AXUIElementGetPid", "AXUIElementIsAttributeSettable", "AXUIElementPerformAction", "AXUIElementSetAttributeValue",
    "AXUIElementSetMessagingTimeout", "AXValueCreate", "AXValueGetType", "AXValueGetTypeID", "AXValueGetValue",
    "CFEqual", "CFGetTypeID", "kAXPressAction", "kAXValueAXErrorType", "kAXValueCFRangeType", "kAXValueCGPointType",
    "kAXValueCGSizeType",
)
_APPKIT_NAMES = (
    "NSApplicationActivateIgnoringOtherApps", "NSFileManager", "NSRunningApplication", "NSURL",
    "NSWorkspace",
)


def load_names(module: Any, names: tuple[str, ...]) -> None:
    with _LOADING:
        for name in names:
            getattr(module, name, None)


class MacAccessError(Exception):
    """The native window or its contents could not be verified."""


class Accessibility:
    """Raises ``ImportError`` where the pyobjc bridge is not installed."""

    def __init__(self) -> None:
        import AppKit
        import ApplicationServices as ax
        import objc

        load_names(ax, _AX_NAMES)
        load_names(AppKit, _APPKIT_NAMES)
        self.appkit = AppKit
        self.ax = ax
        self.pool = objc.autorelease_pool

    def trusted(self) -> bool:
        return bool(self.ax.AXIsProcessTrusted())

    def get(self, element: Any, name: str) -> Any:
        error, item = self.ax.AXUIElementCopyAttributeValue(element, name, None)
        return item if not error else None

    def attrs(self, element: Any, keys: tuple[str, ...]) -> tuple[Any, ...]:
        ax = self.ax
        error, items = ax.AXUIElementCopyMultipleAttributeValues(element, keys, 0, None)
        if error or items is None or len(items) != len(keys):
            raise MacAccessError
        # Unsupported attributes in a successful batch are AXValue error objects.
        return tuple(
            None if item is None or (
                ax.CFGetTypeID(item) == ax.AXValueGetTypeID()
                and ax.AXValueGetType(item) == ax.kAXValueAXErrorType
            ) else item for item in items
        )

    def same(self, a: Any, b: Any) -> bool:
        return bool(a is not None and b is not None and self.ax.CFEqual(a, b))

    def box(self, element: Any) -> tuple[float, float, float, float] | None:
        return self.rect(*self.attrs(element, ("AXPosition", "AXSize")))

    def rect(self, position: Any, size: Any) -> tuple[float, float, float, float] | None:
        ax = self.ax
        if position is None or size is None:
            return None
        point_ok, point = ax.AXValueGetValue(position, ax.kAXValueCGPointType, None)
        size_ok, extent = ax.AXValueGetValue(size, ax.kAXValueCGSizeType, None)
        if not point_ok or not size_ok:
            return None
        rect = point.x, point.y, extent.width, extent.height
        if not all(map(math.isfinite, rect)) or rect[2] <= 0 or rect[3] <= 0:
            return None
        return rect

    def press(self, element: Any) -> bool:
        return not self.ax.AXUIElementPerformAction(element, self.ax.kAXPressAction)
