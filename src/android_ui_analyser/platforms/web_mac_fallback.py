"""Continuity for one foreground Chrome web area when its debugger is retired.

Bind while the extension still owns the tab. A matching address alone never
establishes identity. Only the original window *and* accessibility element may
supply subsequent reads. A new input can only dismiss an identified dialog.
"""
from __future__ import annotations

import json
import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .. import read_budget
from ..errors import TargetClosedError
from ..schema import Element
from .web_mac_access import ChromeAccess, MacAccessError
from .web_tap import TapBinding, binding_for, refused
from .web_tools import UnconfirmedClick
from .web_tree import _text

Box = tuple[float, float, float, float]
_DISMISS = frozenset({"close", "cancel", "dismiss"})
_ROLES = {
    "AXButton": "button", "AXLink": "link", "AXHeading": "heading",
    "AXStaticText": "text", "AXCheckBox": "checkbox", "AXRadioButton": "radio",
    "AXTab": "tab", "AXTabGroup": "tablist", "AXDialog": "dialog",
    "AXList": "list", "AXRow": "row", "AXMenuItem": "menuitem",
    "AXPopUpButton": "combobox", "AXProgressIndicator": "progressbar",
}
_SKIP = frozenset({
    "AXWebArea", "AXToolbar", "AXTabGroup", "AXMenuBar", "AXMenu", "AXButton",
    "AXRadioButton", "AXCheckBox", "AXTextField", "AXStaticText", "AXImage",
})
_PRIVATE = frozenset({
    "AXWebArea", "AXTextField", "AXTextArea", "AXComboBox", "AXScrollBar", "AXImage",
})
_DIALOGS = frozenset({"AXApplicationDialog", "AXApplicationAlertDialog", "AXDialog"})


def _check(end: float) -> None:
    budget = read_budget.current()
    if budget:
        budget.check()
    if time.monotonic() >= end:
        raise MacAccessError


def _unavailable() -> TargetClosedError:
    return TargetClosedError(
        "AuA could not verify the original foreground Chrome page.",
        code="web_desktop_unverified",
        hint="Do not replay the click or select another tab. Check the last result before cleanup.",
    )


@dataclass
class _Control:
    button: Any
    dialog: Any


class ChromeFallback:
    def __init__(self, access: ChromeAccess) -> None:
        self._ax = access
        self._window: Any = None
        self._area: Any = None
        self._origin: tuple[str, str] | None = None
        self._bindings: list[TapBinding] = []
        self._dismissals: list[tuple[_Control, tuple[str, ...], str]] = []
        self._url = ""
        self._disabled = False

    @property
    def active(self) -> bool:
        return bool(self._url)

    @property
    def bound(self) -> bool:
        return self._area is not None and not self._disabled

    def _find(self, window: Any, url: str, end: float) -> Any:
        # Only inspect the active window. Chrome can expose an additional
        # web area for browser chrome. Never traverse its contents.
        ax = self._ax
        if ax.get(window, "AXDocument") != url:
            raise MacAccessError
        pending = deque([window])
        matched = None
        for _ in range(500):
            if not pending:
                break
            _check(end)
            current = pending.popleft()
            role = ax.get(current, "AXRole")
            if role == "AXWebArea":
                if str(ax.get(current, "AXURL")) == url:
                    if matched is not None:
                        raise MacAccessError
                    matched = current
            elif role and role not in _SKIP:
                pending.extend(ax.get(current, "AXChildren") or ())
        if pending or matched is None:
            raise MacAccessError
        return matched

    def bind(self, url: str, *, bounds: tuple[int, int, int, int] | None = None) -> bool:
        """Only called on a live, selected, top-level extension page before input."""
        self.disarm()
        target = urlsplit(url)
        if (self._disabled or target.scheme not in {"https", "http"}
                or not target.hostname or target.username is not None):
            return False
        with self._ax.pool():
            try:
                window = self._ax.window()
                if bounds is not None:
                    rect = self._ax.box(window)
                    if rect is None or any(abs(a - b) > 2 for a, b in zip(bounds, rect, strict=True)):
                        return False
                end = time.monotonic() + 0.22
                # Chrome may expose the initial blank tab briefly while
                # constructing its first accessibility tree. Never follow
                # another selected window or accept a stale address.
                if bounds is not None:
                    while self._ax.get(window, "AXDocument") in (None, "about:blank"):
                        _check(end)
                        self._ax.get(window, "AXChildren")
                        time.sleep(0.02)
                        if not self._ax.same(window, self._ax.window()):
                            return False
                area = self._find(window, url, end)
            except MacAccessError:
                return False
            self._window, self._area = window, area
            self._origin = (target.scheme, target.netloc)
            return True

    def disarm(self) -> None:
        self._area = self._window = self._origin = None
        self._bindings.clear()
        self._dismissals.clear()

    def _verify(self, end: float) -> Box:
        ax = self._ax
        try:
            if not self.bound or not self._url:
                raise MacAccessError
            window = ax.window()
            if not ax.same(window, self._window):
                raise MacAccessError
            area = self._find(window, self._url, end)
            if not ax.same(area, self._area):
                raise MacAccessError
            rect = ax.box(area)
            if rect is None:
                raise MacAccessError
            return rect
        except MacAccessError:
            self._disabled = True
            self.disarm()
            raise _unavailable() from None

    def activate(self, last_url: str, *, follow_route: bool = False) -> None:
        # The route may have changed before the driver reported retirement.
        if not self.bound or self._origin != urlsplit(last_url)[:2]:
            raise _unavailable()
        self._url = last_url
        with self._ax.pool():
            if follow_route:
                # The browser can lose the debugger before reporting a route
                # change. Both native addresses must belong to the exact
                # original window and web area. _verify also checks selection.
                current = self._ax.get(self._window, "AXDocument")
                if (isinstance(current, str) and urlsplit(current)[:2] == self._origin
                        and str(self._ax.get(self._area, "AXURL")) == current):
                    self._url = current
            self._verify(time.monotonic() + 0.3)

    def viewport(self) -> tuple[int, int]:
        with self._ax.pool():
            _, _, width, height = self._verify(time.monotonic() + 0.3)
            return round(width), round(height)

    def address(self) -> str:
        self.viewport()
        return self._url

    def clear_document(self) -> None:
        """A newly owned browser page must obtain a fresh binding before input."""
        self.disarm()
        self._url = ""

    def _nodes(self, rect: Box, end: float) -> list[TapBinding]:
        ax = self._ax
        left, top, width, height = rect
        pending: deque[tuple[Any, int | None, Any]] = deque(
            (item, None, None) for item in ax.get(self._area, "AXChildren") or ()
        )
        bindings: list[TapBinding] = []
        dialogs = 0
        # Walking every row of a virtual list can swamp the agent and starve
        # the caller's deadline. Skip invisible subtrees and embedded web areas.
        for _ in range(4500):
            if not pending:
                break
            _check(end)
            cur, parent, dialog = pending.popleft()
            role, subrole = ax.attrs(cur, ("AXRole", "AXSubrole"))
            if not role or role in _PRIVATE or subrole == "AXSecureTextField":
                continue
            kind = "dialog" if subrole in _DIALOGS else _ROLES.get(role)
            if kind is not None:
                box = ax.box(cur)
                if box is None:
                    continue
                x, y, w, h = box
                x, y = x - left, y - top
                if (kind not in {"list", "row", "tablist"}
                        and (x + w <= 0 or y + h <= 0 or x >= width or y >= height)):
                    continue
                title, desc, rid, enabled, selected = ax.attrs(
                    cur, ("AXTitle", "AXDescription", "AXDOMIdentifier", "AXEnabled", "AXSelected"),
                )
                label = _text(title) or _text(desc)
                if not label and role == "AXStaticText":
                    label = _text(ax.get(cur, "AXValue"))
                if role == "AXRadioButton" and subrole == "AXTabButton":
                    kind = "tab"
                    selected = selected or ax.get(cur, "AXValue") == 1
                if kind == "dialog":
                    dialog = cur
                    dialogs += 1
                can_press = (
                    kind == "button" and enabled is True and dialog is not None
                    and label is not None and label.casefold() in _DISMISS
                    and x >= 0 and y >= 0 and x + w <= width and y + h <= height
                )
                node: dict[str, Any] = {
                    "role": kind, "bounds": [x, y, x + w, y + h], "parent": parent,
                    "text": label, "resource_id": _text(rid), "enabled": enabled is not False,
                    "clickable": can_press,
                    "selected": bool(selected) if kind in {"tab", "radio"} else None,
                }
                parent = len(bindings)
                bindings.append(TapBinding(node, node["bounds"], _Control(cur, dialog)))
            if role not in {"AXStaticText", "AXButton", "AXHeading"}:
                pending.extend((child, parent, dialog) for child in ax.get(cur, "AXChildren") or ())
        if pending or not bindings:
            raise MacAccessError
        if dialogs != 1:
            for binding in bindings:
                binding.node["clickable"] = False
        # A modal should take precedence over controls underneath it.
        if dialogs == 1:
            indices = [i for i, item in enumerate(bindings) if item.frame.dialog is not None]
            remap = {old: new for new, old in enumerate(indices)}
            bindings = [bindings[i] for i in indices]
            for item in bindings:
                item.node["parent"] = remap.get(item.node["parent"])
        return bindings

    def _bind_dismissals(self, bindings: list[TapBinding]) -> None:
        # A dialog can fill in async rows after its heading and Close button
        # have painted. Keep that handle only if AX still reports the very
        # same button, dialog and heading. A replacement gets a fresh token.
        subject = tuple(
            item.node["text"] or "" for item in bindings
            if item.node["role"] in {"heading", "dialog"}
        )
        current: list[tuple[_Control, tuple[str, ...], str]] = []
        for item in bindings:
            if not item.node["clickable"] or not any(subject):
                continue
            control: _Control = item.frame
            token = next((
                previous for old, heading, previous in self._dismissals
                if heading == subject and self._ax.same(old.dialog, control.dialog)
                and self._ax.same(old.button, control.button)
            ), None)
            item.node["binding"] = token or secrets.token_hex(16)
            current.append((control, subject, item.node["binding"]))
        self._dismissals = current

    def _read(self) -> tuple[list[TapBinding], tuple[int, int]]:
        end = time.monotonic() + 1.1
        self._bindings.clear()
        rect = self._verify(end)
        try:
            bindings = self._nodes(rect, end)
            if self._verify(end) != rect:
                raise MacAccessError
        except MacAccessError:
            raise _unavailable() from None
        self._bind_dismissals(bindings)
        self._bindings = bindings
        return bindings, (round(rect[2]), round(rect[3]))

    def snapshot(self) -> str:
        with self._ax.pool():
            bindings, (width, height) = self._read()
            return json.dumps({
                "format": "aua-web-dom/1", "url": self._url, "title": "",
                "viewport": {"width": width, "height": height},
                "modal": bool(bindings) and all(b.frame.dialog is not None for b in bindings),
                "nodes": [b.node for b in bindings], "via": "macos-accessibility",
            }, ensure_ascii=False)

    def press(self, element: Element, x: int, y: int) -> tuple[int, int]:
        """Accept only a new semantic request against the last verified native read."""
        ax = self._ax
        with ax.pool():
            old = binding_for(self._bindings, element, self.viewport())
            if not old.node["clickable"]:
                raise refused()
            bindings, viewport = self._read()
            new = binding_for(bindings, element, viewport)
            if (not new.node["clickable"] or new.node.get("binding") != old.node.get("binding")
                    or not ax.same(new.frame.dialog, old.frame.dialog)
                    or not ax.same(new.frame.button, old.frame.button)):
                raise refused()
            self._bindings.clear()
            try:
                sent = ax.press(new.frame.button)
            except Exception:
                sent = False
            if not sent:
                raise UnconfirmedClick(
                    "The native button press is unconfirmed. Verify the dialog before continuing.",
                )
            return x, y
