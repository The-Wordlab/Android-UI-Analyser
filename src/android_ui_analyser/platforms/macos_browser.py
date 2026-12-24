"""Open an address in a browser window of its own, under the profile the caller names.

The user may be using the same browser. So AuA never borrows one of their tabs: it opens a new
window, works only there, and stops when they are typing in that browser right now.
"""

from __future__ import annotations

from typing import Any

from ..errors import DeviceError, InterruptedInputError, UsageError
from .macos_host import MacHost, loose, matches, until
from .macos_menu import MenuBar
from .macos_reader import WindowReader

_RETURN = 36
_PROFILES = frozenset({"profiles", "people"})


class BrowserWindows:
    """The windows of one running Chromium browser."""

    def __init__(self, host: MacHost, pid: int) -> None:
        self._host, self._pid = host, pid
        self._reader = WindowReader(host)

    def _windows(self) -> list[Any]:
        return self._reader.windows(self._pid)

    def _title(self, window: Any) -> str:
        return str(self._host.get(window, "AXTitle") or "")

    def _under(self, name: str) -> list[Any]:
        """Windows of that profile. A browser with several names it at the end of the title."""
        return [w for w in self._windows() if self._title(w).rsplit(" - ", 1)[-1] == name]

    def _profile(self, wanted: str) -> tuple[str, Any]:
        """The one profile that ``wanted`` names, and its item in the browser's menu if it has one.

        The menu lists every profile, also those without a window. A near name must never win
        over a better one there, because it would open the address under another account.
        """
        items = {item.path[-1]: item for item in self._profile_items()}
        names = [*items] or list({self._title(w).rsplit(" - ", 1)[-1] for w in self._windows()})
        scored = [(matches(wanted, [name]), name) for name in names]
        best = max((score for score, _ in scored), default=0)
        chosen = [name for score, name in scored if score == best and best >= 2]
        if len(chosen) != 1:
            raise UsageError(
                f"{len(chosen) or 'no'} browser profiles match {wanted!r}",
                code="selector_ambiguous" if chosen else "macos_profile_missing",
                hint="This browser has: " + ", ".join(names[:20]),
            )
        return chosen[0], items.get(chosen[0])

    def _profile_items(self) -> list[Any]:
        items = MenuBar(self._host, self._pid).items()
        return [
            i for i in items
            if loose(i.path[0]) in _PROFILES and len(i.path) == 2 and not i.key
            and not i.path[-1].endswith(("…", "..."))  # Edit… and Add Profile… are commands
        ]

    def open(self, address: str, profile: str) -> tuple[Any, str]:
        """The new window and what it was opened under."""
        host = self._host
        if host.front() == self._pid and host.idle_seconds() < 3.0:
            raise DeviceError(
                "The user is working in this browser right now. Nothing was opened.",
                code="macos_user_busy", hint="Try again in a moment.",
            )
        before = self._windows()
        name, item = self._profile(profile)
        base = self._under(name)
        if not base and before and len(self._profile_items()) == 1:
            base = before  # With a single profile the title does not name it.
        if not base:
            MenuBar(host, self._pid).press(item)
            window = until(lambda: self._fresh(before), 3.0)
            if window is None:
                # It brought up a window that was there, and whose title names no profile.
                main = self._reader.main_window(self._pid)
                base = [main] if main is not None else []
        if base:
            window = self._added(before, lambda: self._menu("new-window", base[0]))
        self._visit(window, address)
        return window, name

    def _menu(self, command: str, window: Any) -> None:
        menu = MenuBar(self._host, self._pid)
        menu.press(menu.command(command), window)

    def _fresh(self, before: list[Any]) -> Any:
        return next(
            (w for w in self._windows() if not any(self._host.same(w, old) for old in before)), None
        )

    def _added(self, before: list[Any], act: Any) -> Any:
        act()
        window = until(lambda: self._fresh(before), 6.0)
        if window is None:
            raise InterruptedInputError(
                "The browser was asked for a new window, but none has appeared.",
                hint="Look at the browser before you try again.",
            )
        return window

    def _address_bar(self, window: Any) -> Any:
        host = self._host
        read = self._reader.read(self._pid, window)
        page = next((n["bounds"] for n in read.nodes if n["ax_role"] == "AXWebArea"), None)
        fields = [
            read.refs[node["id"]] for node in read.nodes
            if node["ax_role"] == "AXTextField" and node.get("ax_subrole") != "AXSecureTextField"
            and (page is None or node["bounds"]["y"] + node["bounds"]["height"] <= page["y"] + 2)
        ]
        # The browser's own field stands above the page. A field in the page never counts.
        return fields[0] if len(fields) == 1 and host.box(fields[0]) else None

    def _visit(self, window: Any, address: str) -> None:
        host = self._host
        field = until(lambda: self._address_bar(window), 3.0)
        if field is None:
            raise DeviceError("The new window shows no address bar.", code="open_link_failed")
        app = host.application(self._pid)
        host.set(field, "AXFocused", True)
        host.set(field, "AXValue", address)

        def ready() -> bool:
            return (
                host.get(field, "AXValue") == address
                and host.same(host.get(app, "AXFocusedUIElement"), field)
                and host.same(host.get(app, "AXFocusedWindow"), window)
            )

        # The key goes to whatever has the focus, so it is only sent when that is this very field.
        if not until(ready, 1.5):
            raise DeviceError(
                "The new window did not take the address. Nothing was opened in it.",
                code="open_link_failed", hint="It is still open and empty.",
            )
        was = self._title(window)
        host.key(self._pid, _RETURN)
        until(lambda: self._title(window) != was, 8.0)


__all__ = ["BrowserWindows"]
