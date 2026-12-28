"""Run a command from an app's own menu bar, by path, by loose name or by a common meaning.

Pressing a menu item through Accessibility opens no menu and needs no focus. The app switches
off commands that act on its current text or window while it is in the background. Only those
need the front, for about a tenth of a second.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from ..consequences import consequence
from ..errors import DeviceError, InterruptedInputError, UsageError
from .macos_ax import MacAccessError
from .macos_host import MacHost, loose, matches, read_plist, until

_READ = (
    "AXTitle", "AXIdentifier", "AXEnabled", "AXMenuItemCmdChar", "AXMenuItemCmdModifiers",
    "AXMenuItemCmdVirtualKey", "AXMenuItemMarkChar", "AXChildren",
)
_CANNOT_COMPLETE = -25204
_MAX_ITEMS = 6_000
_VIRTUAL = {
    36: "return", 48: "tab", 49: "space", 51: "delete", 53: "escape", 117: "forwarddelete",
    123: "left", 124: "right", 125: "down", 126: "up",
}


@dataclass(frozen=True)
class Command:
    """A command that means the same in every app, although its title and key vary."""

    titles: tuple[str, ...]
    selectors: tuple[str, ...] = ()
    keys: tuple[str, ...] = ()
    # Apps keep these keys for this meaning, whatever language the title is in.
    fixed_key: bool = False


COMMANDS: dict[str, Command] = {
    "copy": Command(("Copy",), ("copy:",), ("cmd+c",), True),
    "cut": Command(("Cut",), ("cut:",), ("cmd+x",), True),
    "paste": Command(("Paste",), ("paste:",), ("cmd+v",), True),
    "select-all": Command(("Select All",), ("selectAll:",), ("cmd+a",), True),
    "undo": Command(("Undo",), ("undo:",), ("cmd+z",), True),
    "redo": Command(("Redo",), ("redo:",), ("cmd+shift+z", "cmd+y")),
    "find": Command(("Find", "Find…", "Find in Page", "Search"), (), ("cmd+f",), True),
    "find-next": Command(("Find Next",), (), ("cmd+g",)),
    "new-tab": Command(("New Tab",), ("newWindowForTab:",), ("cmd+t",)),
    "close-tab": Command(("Close Tab",), (), ("cmd+w",)),
    "next-tab": Command(("Show Next Tab", "Select Next Tab", "Next Tab"), ("selectNextTab:",)),
    "previous-tab": Command(
        ("Show Previous Tab", "Select Previous Tab", "Previous Tab"), ("selectPreviousTab:",)
    ),
    "reopen-tab": Command(("Reopen Closed Tab", "Reopen Last Closed Tab"), (), ("cmd+shift+t",)),
    "new-window": Command(
        ("New Window", "New Finder Window", "New Viewer Window", "New"), ("newDocument:",), ("cmd+n",)
    ),
    "close-window": Command(("Close Window", "Close"), ("performClose:",), ("cmd+w", "cmd+shift+w")),
    "minimize": Command(("Minimize",), ("performMiniaturize:",), ("cmd+m",)),
    "full-screen": Command(("Enter Full Screen", "Exit Full Screen"), ("toggleFullScreen:",)),
    "open": Command(("Open…", "Open File…", "Open"), ("openDocument:",), ("cmd+o",), True),
    "save": Command(("Save", "Save…"), ("saveDocument:",), ("cmd+s",), True),
    "print": Command(("Print…", "Print"), ("printDocument:", "print:"), ("cmd+p",), True),
    "settings": Command(("Settings…", "Preferences…"), (), ("cmd+,",), True),
    "go-back": Command(("Back",), ("goBack:",), ("cmd+[", "cmd+left")),
    "go-forward": Command(("Forward",), ("goForward:",), ("cmd+]", "cmd+right")),
    "reload": Command(("Reload", "Reload Page", "Reload This Page", "Refresh"), ("reload:",), ("cmd+r",)),
    "zoom-in": Command(("Zoom In",), ("zoomIn:",)),
    "zoom-out": Command(("Zoom Out",), ("zoomOut:",)),
    "quit": Command(("Quit",), ("terminate:",), ("cmd+q",), True),
}
ALIASES = {
    "selectall": "select-all", "newtab": "new-tab", "closetab": "close-tab", "refresh": "reload",
    "newwindow": "new-window", "closewindow": "close-window", "close": "close-window",
    "preferences": "settings", "forward": "go-forward",
}
# Accessibility says that the item has no such action, so nothing can have happened.
_NOT_OFFERED = frozenset({-25205, -25206})
_CONSEQUENTIAL = ("clear", "close all")  # in a menu these act on everything
# What an item does is the same in every language, where the app names it.
_ENDING_SELECTORS = frozenset({
    "terminate:", "delete:", "deleteBackward:", "deleteForward:", "moveToTrash:", "revertDocumentToSaved:",
    "performDelete:", "emptyTrash:", "logOut:",
})
_KEY_WORDS = {
    "\x08": "delete", "\x7f": "delete", "\uf728": "forward delete",
    "backspace": "delete", "del": "delete", "⌫": "delete", "enter": "return", "↩": "return", "esc": "escape",
    "forwarddelete": "forward delete", "forward_delete": "forward delete", "page_up": "pageup", "page_down": "pagedown",
}


@dataclass(frozen=True)
class MenuItem:
    path: tuple[str, ...]
    element: Any
    enabled: bool
    key: str | None
    selector: str
    checked: bool
    has_menu: bool

    @property
    def name(self) -> str:
        return " > ".join(self.path)

    def public(self) -> dict[str, Any]:
        row: dict[str, Any] = {"path": self.name, "enabled": self.enabled}
        if self.key:
            row["key"] = self.key
        if self.checked:
            row["checked"] = True
        return row


def shortcut(char: Any, modifiers: Any, virtual: Any) -> str | None:
    """The app's own key for an item, spelled like ``cmd+shift+n``."""
    key = _VIRTUAL.get(virtual) if isinstance(virtual, int) else None
    if key is None and isinstance(char, str) and char.strip():
        key = char.strip().casefold()
    if key is None:
        return None
    bits = int(modifiers) if isinstance(modifiers, (int, float)) else 0
    held = [] if bits & 8 else ["cmd"]
    held += [name for bit, name in ((1, "shift"), (2, "opt"), (4, "ctrl"), (16, "fn")) if bits & bit]
    return "+".join([*held, key])


@cache
def _translations() -> dict[str, frozenset[str]]:
    """macOS's own names for common commands, in every language it ships."""
    names: dict[str, set[str]] = {}
    folder = Path("/System/Library/Frameworks/AppKit.framework/Resources")
    for table in ("MenuCommands", "WindowTabs"):
        languages = read_plist(folder / f"{table}.loctable")
        english = languages.get("en") or {}
        for words in languages.values():
            if not isinstance(words, dict):
                continue
            for key, title in words.items():
                source = english.get(key)
                if isinstance(title, str) and isinstance(source, str):
                    names.setdefault(loose(source), set()).add(loose(title))
    return {key: frozenset(titles) for key, titles in names.items()}


def command_name(name: str) -> str | None:
    key = re.sub(r"[\s_]+", "-", name.strip().casefold())
    key = ALIASES.get(key.replace("-", ""), key)
    return key if key in COMMANDS else None


class MenuBar:
    """One process's menu bar, read as it is right now."""

    def __init__(self, host: MacHost, pid: int) -> None:
        self._host = host
        self._pid = pid
        self._bar = host.get(host.application(pid), "AXMenuBar")
        if self._bar is None:
            raise DeviceError("This app has no menu bar.", code="macos_no_menu")

    def _entries(self, menu: Any, path: tuple[str, ...]) -> Iterator[MenuItem]:
        host = self._host
        for element in host.children(menu):
            try:
                title, selector, enabled, char, modifiers, virtual, mark, children = host.attrs(
                    element, _READ
                )
            except MacAccessError:
                continue
            title = str(title or "").strip()
            if title:
                yield MenuItem(
                    (*path, title), element, bool(enabled), shortcut(char, modifiers, virtual),
                    str(selector or ""), bool(mark), bool(children),
                )

    def _top(self) -> list[MenuItem]:
        # The first menu belongs to macOS: sleep, restart, log out and System Settings.
        return list(self._entries(self._bar, ()))[1:]

    def _below(self, item: MenuItem) -> list[MenuItem]:
        return [
            entry for menu in self._host.children(item.element)
            for entry in self._entries(menu, item.path)
        ]

    def items(self) -> list[MenuItem]:
        found: list[MenuItem] = []
        pending = self._top()[::-1]
        while pending and len(found) < _MAX_ITEMS:
            item = pending.pop()
            if len(item.path) > 1 and not item.has_menu:
                found.append(item)
            pending.extend(self._below(item)[::-1])
        return found

    def find(self, path: str) -> MenuItem:
        """The item at ``File > Export…``. Case, dots and a unique beginning do not matter."""
        parts = [part.strip() for part in re.split(r"\s*(?:>|→|▸)\s*", path) if part.strip()]
        if not parts:
            raise UsageError("name a menu item, for example 'File > Export…'")
        if len(parts) == 1:
            return self._search_one(parts[0])
        level, item = self._top(), None
        for part in parts:
            item = _pick(part, level)
            level = self._below(item) if part is not parts[-1] else []
        assert item is not None
        if item.has_menu:
            inside = ", ".join(entry.path[-1] for entry in self._below(item)[:12])
            raise UsageError(f"{item.name} is a submenu", hint=f"It holds: {inside}")
        return item

    def _search_one(self, name: str) -> MenuItem:
        scored = [(matches(name, [item.path[-1]]), item) for item in self.items()]
        best = max((score for score, _ in scored), default=0)
        chosen = [item for score, item in scored if score == best and best]
        if len(chosen) == 1:
            return chosen[0]
        if not chosen:
            raise UsageError(
                f"no menu item matches {name!r}", code="macos_menu_missing",
                hint="Search with `menu-and-analyze --find WORD`.",
            )
        raise UsageError(
            f"{len(chosen)} menu items match {name!r}", code="selector_ambiguous",
            hint="Use one full path: " + " | ".join(item.name for item in chosen[:8]),
        )

    def search(self, words: str) -> list[MenuItem]:
        """Items that match ``words``, the closest ones first."""
        ranked = [(matches(words, [item.path[-1], item.name.replace(" > ", " ")]), item) for item in self.items()]
        ranked = [entry for entry in ranked if entry[0]]
        return [item for _, item in sorted(ranked, key=lambda entry: -entry[0])]

    def command(self, name: str) -> MenuItem:
        """The app's own item for a common meaning such as ``new-tab``."""
        wanted = COMMANDS[name]
        titles = {loose(title) for title in wanted.titles}
        order = {loose(title): index for index, title in enumerate(wanted.titles)}
        for title in list(titles):
            titles |= _translations().get(title, frozenset())
        best: tuple[int, MenuItem] | None = None
        for item in self.items():
            title = loose(item.path[-1])
            score = 0
            if item.selector in wanted.selectors:
                score = 40
            elif title in titles:
                score = 30 - order.get(title, 0)
            elif item.key in wanted.keys and (
                wanted.fixed_key or any(word and word in title for word in titles)
            ):
                score = 10
            if score and item.key in wanted.keys:
                score += 50 - wanted.keys.index(item.key)
            if score and (best is None or score > best[0]):
                best = score, item
        if best is None:
            raise UsageError(
                f"this app has no {name.replace('-', ' ')} command in its menus",
                code="macos_menu_missing", hint="Search with `menu-and-analyze --find WORD`.",
            )
        return best[1]

    def by_key(self, chord: str) -> MenuItem | None:
        """The item that a raw key such as ``cmd+q`` would trigger."""
        wanted = split_chord(chord)
        return next((item for item in self.items() if item.key and split_chord(item.key) == wanted), None)

    def press(self, item: MenuItem, window: Any = None) -> float:
        """Run the item. Returns the seconds the app had to be in front."""
        host = self._host
        if window is not None:
            # Within its own app a window can come forward without taking the user's focus.
            host.set(window, "AXMain", True)
            host.perform(window, "AXRaise")
        # Close works on the window with the keyboard focus, and an app behind has none. Its menu can
        # still say "on" from the last time it was in front.
        behind = item.key == "cmd+w" and host.front() != self._pid
        if host.get(item.element, "AXEnabled") and not behind:
            self._press(item)
            return 0.0
        beside = self._siblings(item)
        stale = [bool(host.get(element, "AXEnabled")) for element in beside]

        def decided() -> bool:
            """On, or still off although the app has clearly updated this menu by now."""
            return bool(host.get(item.element, "AXEnabled")) or stale != [
                bool(host.get(element, "AXEnabled")) for element in beside
            ]

        with host.in_front(self._pid, window) as front:
            # Most apps update their menus at once. Finder takes about a second.
            if front.ready:
                front.wait(decided, 1.5)
            if not (front.ready and host.get(item.element, "AXEnabled")):
                raise DeviceError(
                    f"{item.name} is switched off right now. Nothing was done.",
                    code="macos_menu_disabled",
                    hint="It may need a selection, an open document or another window first.",
                )
            focused = host.get(host.application(self._pid), "AXFocusedWindow")
            if window is not None and not host.same(focused, window):
                raise DeviceError(
                    "Another window of the app is active. Nothing was done.",
                    code="unsafe_action_target",
                )
            front.leave_to_user()
            self._press(item)
        return front.seconds

    def _siblings(self, item: MenuItem) -> list[Any]:
        parent = self._host.get(item.element, "AXParent")
        return self._host.children(parent)[:40] if parent is not None else []

    def _press(self, item: MenuItem) -> None:
        host = self._host
        app = host.application(self._pid)

        def open_windows() -> int | None:
            windows = host.get(app, "AXWindows")
            return None if windows is None else sum(1 + len(host.children(w)) for w in windows)

        before = open_windows()
        error = host.perform(item.element, "AXPress")
        if error == 0:
            return
        # A command that opens a dialog can keep the app too busy to answer. The dialog is proof.
        if error == _CANNOT_COMPLETE and before is not None and until(
            lambda: open_windows() not in (before, None), 1.0
        ):
            return
        if error == _CANNOT_COMPLETE:
            raise InterruptedInputError(
                f"{item.name} was sent, but the app did not confirm it.",
                hint="Check the current window before continuing. Do not repeat the command.",
            )
        if error in _NOT_OFFERED:
            raise DeviceError(
                f"The app did not accept {item.name}. Nothing was done.", code="macos_menu_refused"
            )
        # Apps report errors for things they do perform, so this proves nothing either way.
        raise InterruptedInputError(
            f"{item.name} was sent, but the app reported an error ({error}).",
            hint="Check the current window before continuing. Do not repeat the command.",
        )


def split_chord(value: str) -> tuple[frozenset[str], str]:
    names = {"command": "cmd", "option": "opt", "alt": "opt", "control": "ctrl"}
    *held, key = [part.strip() for part in value.casefold().split("+")] or [""]
    return frozenset(names.get(part, part) for part in held), _KEY_WORDS.get(key, key)


def _pick(name: str, level: Sequence[MenuItem]) -> MenuItem:
    scored = [(matches(name, [item.path[-1]]), item) for item in level]
    best = max((score for score, _ in scored), default=0)
    found = [item for score, item in scored if score == best and best]
    if len(found) == 1:
        return found[0]
    where = " > ".join(level[0].path[:-1]) if level else ""
    raise UsageError(
        f"{'no' if not found else len(found)} items match {name!r} in {where or 'the menu bar'}",
        code="selector_ambiguous" if found else "macos_menu_missing",
        hint="It holds: " + ", ".join(item.path[-1] for item in (found or level)[:20]),
    )


@cache
def _consequential_titles() -> frozenset[str]:
    """macOS's own words for such commands, in every language it ships."""
    return frozenset(
        title for english, titles in _translations().items() if consequence([english]) for title in titles
    )


def consequential(item: MenuItem) -> bool:
    """Whether the item ends work, deletes, sends or pays, at any level of its path."""
    titles = [re.sub(r"[^\w\s'’-]", " ", title) for title in item.path[1:] or item.path]
    return (
        item.selector in _ENDING_SELECTORS
        or consequence(titles, _CONSEQUENTIAL) is not None
        or any(loose(title) in _consequential_titles() for title in item.path[1:])
    )


__all__ = ["ALIASES", "COMMANDS", "MenuBar", "MenuItem", "command_name", "consequential", "shortcut",
           "split_chord"]
