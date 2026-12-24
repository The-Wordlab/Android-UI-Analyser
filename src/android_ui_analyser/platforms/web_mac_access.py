"""Narrow Mac Accessibility operations for an explicitly foregrounded Chrome session.

No screenshots, keyboard events, Apple Events, permission prompts, or queries of other
applications. The caller must establish the same foreground tab on both transports.
"""
from __future__ import annotations

from typing import Any

from ..errors import DeviceError
from .macos_access import require_local
from .macos_ax import Accessibility, MacAccessError


class ChromeAccess(Accessibility):
    _bundle = "com.google.Chrome"

    def __init__(self) -> None:
        require_local()
        try:
            super().__init__()
        except ImportError:
            raise DeviceError(
                "Missing Mac Accessibility support.", code="web_desktop_missing",
                hint="Install the web extra on this Mac, or omit desktop fallback.",
            ) from None
        if not self.trusted():
            raise DeviceError(
                "Mac Accessibility access is unavailable.", code="web_desktop_permission",
                hint="Only the user can grant Accessibility. Omit desktop fallback to stay in Chrome.",
            )
        self._running = self.appkit.NSRunningApplication.runningApplicationsWithBundleIdentifier_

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


__all__ = ["ChromeAccess", "MacAccessError"]
