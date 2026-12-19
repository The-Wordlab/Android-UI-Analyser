"""Narrow Mac Accessibility operations for an explicitly foregrounded Chrome session.

No screenshots, keyboard events, Apple Events, permission prompts, or queries of other
applications. The caller must establish the same foreground tab on both transports.
"""
from __future__ import annotations

import math
from typing import Any

from ..errors import DeviceError
from .macos_access import require_local


class MacAccessError(Exception):
    """The native window or its contents could not be verified."""


class ChromeAccess:
    _bundle = "com.google.Chrome"

    def __init__(self) -> None:
        require_local()
        try:
            import AppKit
            import ApplicationServices as ax
            import objc
        except ImportError:
            raise DeviceError(
                "Missing Mac Accessibility support.", code="web_desktop_missing",
                hint="Install the web extra on this Mac, or omit desktop fallback.",
            ) from None
        if not ax.AXIsProcessTrusted():
            raise DeviceError(
                "Mac Accessibility access is unavailable.", code="web_desktop_permission",
                hint="Only the user can grant Accessibility. Omit desktop fallback to stay in Chrome.",
            )
        self.ax = ax
        self.pool = objc.autorelease_pool
        self._running = AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_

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

    def window(self) -> Any:
        apps = self._running(self._bundle)
        if len(apps) != 1:
            raise MacAccessError
        app = self.ax.AXUIElementCreateApplication(apps[0].processIdentifier())
        if self.ax.AXUIElementSetMessagingTimeout(app, 0.25):
            raise MacAccessError
        # Another app can take keyboard focus while the selected Chrome tab
        # remains unchanged. Never direct keyboard or pointer input to it.
        window = self.get(app, "AXFocusedWindow")
        main = self.get(app, "AXMainWindow")
        if window is None:
            window = main
        if (window is None or (main is not None and not self.same(main, window))
                or not self.get(window, "AXMain") or self.get(window, "AXMinimized")
                or self.get(window, "AXSheets")):
            raise MacAccessError
        return window

    def box(self, element: Any) -> tuple[float, float, float, float] | None:
        ax = self.ax
        position, size = self.attrs(element, ("AXPosition", "AXSize"))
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
