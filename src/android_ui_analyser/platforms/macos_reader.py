"""Read one app window through Accessibility, in the shape Peekaboo reports it.

Each element keeps its live reference, so an action reaches exactly what was observed.
"""

from __future__ import annotations

import struct
import time
from dataclasses import dataclass, field
from typing import Any

from .. import read_budget
from ..errors import DeviceError
from .macos_ax import MacAccessError
from .macos_host import MacHost, Rect

_READ = (
    "AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXValue", "AXIdentifier",
    "AXRoleDescription", "AXEnabled", "AXFocused", "AXSelected", "AXPosition", "AXSize",
    "AXHelp", "AXChildren",
)
_PRESSED = frozenset({
    "AXButton", "AXCheckBox", "AXRadioButton", "AXPopUpButton", "AXMenuButton", "AXLink",
    "AXDisclosureTriangle", "AXIncrementor", "AXSlider", "AXComboBox", "AXTextField", "AXTextArea",
    "AXColorWell", "AXDateField", "AXTimeField", "AXSwitch", "AXToggle", "AXMenuItem", "AXTab",
})
# Asking what an element can do costs a call, so only ask roles that vary between apps.
_ASK = frozenset({"AXGroup", "AXImage", "AXCell", "AXStaticText", "AXUnknown"})
_LISTS = frozenset({"AXOutline", "AXTable"})
_MAX_NODES = 4_000
_MAX_SECONDS = 1.5
_ALL_NODES = 40_000  # when a list is asked for whole
_ALL_SECONDS = 6.0
_MANY = 80  # rows of a list worth reading without looking for the near ones first
_MAX_TEXT = 4_000


@dataclass
class WindowRead:
    pid: int
    window: Any
    root: Any
    window_id: int | None
    rect: Rect
    title: str
    sheet: bool
    nodes: list[dict[str, Any]] = field(default_factory=list)
    refs: dict[str, Any] = field(default_factory=dict)
    partial: bool = False


class WindowReader:
    def __init__(self, host: MacHost) -> None:
        self._host = host

    def windows(self, pid: int) -> list[Any]:
        host = self._host
        return [
            window for window in host.get(host.application(pid), "AXWindows") or ()
            if host.get(window, "AXRole") == "AXWindow"
        ]

    def main_window(self, pid: int) -> Any:
        """The window the app itself would act on: focused, main, then the first one."""
        host = self._host
        app = host.application(pid)
        for name in ("AXFocusedWindow", "AXMainWindow"):
            window = host.get(app, name)
            if window is not None and host.get(window, "AXRole") == "AXWindow":
                return window
        standard = self.windows(pid)
        return next(
            (w for w in standard if host.get(w, "AXSubrole") == "AXStandardWindow"),
            standard[0] if standard else None,
        )

    def read(self, pid: int, window: Any = None, *, every_row: bool = False) -> WindowRead:
        host = self._host
        window = self.main_window(pid) if window is None else window
        rect = None if window is None else host.box(window)
        if window is None or rect is None:
            host.check_unlocked()
            raise DeviceError(
                "The app has no open window.", code="macos_no_window",
                hint="Open one, for example `aua --platform macos key-and-analyze new-window`.",
            )
        root, sheet = window, False
        while found := [c for c in host.children(root) if host.get(c, "AXRole") == "AXSheet"]:
            root, sheet = found[-1], True
            rect = host.box(root) or rect
        result = WindowRead(
            pid, window, root, host.window_id(root), rect,
            str(host.get(window, "AXTitle") or ""), sheet,
        )
        spot = host.pages.get(pid)
        if spot is not None:
            host.touch(pid, spot)
        self._collect(result, every_row)
        page = next((node for node in result.nodes if node["ax_role"] == "AXWebArea"), None)
        if page is None:
            host.pages.pop(pid, None)
            return result
        host.pages[pid] = self._middle(page["bounds"], rect)
        if spot is None:
            # Seen for the first time, so what was just read can be one change old.
            host.touch(pid, host.pages[pid])
            result.nodes.clear()
            result.refs.clear()
            self._collect(result, every_row)
        return result

    @staticmethod
    def _middle(page: dict[str, float], window: Rect) -> tuple[float, float]:
        """The middle of the part of a page that is inside the window."""
        left, top = max(page["x"], window[0]), max(page["y"], window[1])
        right = min(page["x"] + page["width"], window[0] + window[2])
        bottom = min(page["y"] + page["height"], window[1] + window[3])
        return (left + right) / 2, (top + bottom) / 2

    def _collect(self, result: WindowRead, every_row: bool) -> None:
        host = self._host
        budget = read_budget.current()
        most, seconds = (_ALL_NODES, _ALL_SECONDS) if every_row else (_MAX_NODES, _MAX_SECONDS)
        end = time.monotonic() + (min(seconds, budget.remaining()) if budget else seconds)
        pending = [(result.root, 0)]
        while pending:
            if budget:
                budget.check()
            if len(result.nodes) >= most or time.monotonic() > end:
                result.partial = True
                return
            element, depth = pending.pop()
            try:
                values = dict(zip(_READ, host.attrs(element, _READ), strict=True))
            except MacAccessError:
                continue  # Gone since its parent was read.
            children = values["AXChildren"]
            if values["AXRole"] in _LISTS and not every_row:
                # A long list holds thousands of rows. Read those on show.
                shown = host.get(element, "AXVisibleRows")
                if shown:
                    header = host.get(element, "AXHeader")
                    children = [*([header] if header is not None else []), *shown]
            elif values["AXRole"] == "AXList" and not every_row and len(children or ()) > _MANY:
                children = self._near(list(children or ()), result.rect)
            pending.extend((child, depth + 1) for child in reversed(list(children or ())))
            node = self._node(element, values, len(result.nodes), unplaced=every_row)
            if node is not None:
                node["depth"] = depth
                result.nodes.append(node)
                result.refs[node["id"]] = element

    def _near(self, rows: list[Any], window: Rect) -> list[Any]:
        """The rows of a long list that stand in the window or one window above or below it.

        Some apps list every row they ever loaded. The rows follow each other from top to bottom,
        so the few that matter are found by halving instead of asking thousands of them.
        """
        host = self._host

        def top(index: int) -> float | None:
            try:
                box = host.box(rows[index])
            except MacAccessError:
                return None
            return None if box is None else box[1]

        def first_from(line: float) -> int | None:
            low, high = 0, len(rows)
            while low < high:
                middle = (low + high) // 2
                y = top(middle)
                if y is None:
                    return None
                if y < line:
                    low = middle + 1
                else:
                    high = middle
            return low

        ends = top(0), top(len(rows) - 1)
        if None in ends or ends[0] > ends[1]:  # type: ignore[operator]
            return rows  # Not from top to bottom, so nothing may be left out.
        start = first_from(window[1] - window[3])
        stop = first_from(window[1] + 2 * window[3])
        if start is None or stop is None:
            return rows
        return rows[max(0, start - 3) : stop + 1]  # a tall row can begin far above

    def _node(
        self, element: Any, values: dict[str, Any], index: int, *, unplaced: bool = False
    ) -> dict[str, Any] | None:
        host = self._host
        role = str(values["AXRole"] or "")
        box = host.rect(values["AXPosition"], values["AXSize"])
        if not role or (box is None and not unplaced):
            return None
        box = box or (0.0, 0.0, 0.0, 0.0)  # no size, so it has words and no place
        title, description = _words(values["AXTitle"]), _words(values["AXDescription"])
        kind, value = _words(values["AXRoleDescription"]), _words(values["AXValue"])
        subrole = str(values["AXSubrole"] or "")
        text = value if role in {"AXStaticText", "AXTextField", "AXTextArea", "AXLink"} else None
        node: dict[str, Any] = {
            "id": f"ax_{index}", "ax_role": role, "role": role.removeprefix("AX").lower(),
            "label": title or description or (text if role == "AXStaticText" else None) or kind,
            "role_description": kind, "description": description, "value": value,
            "identifier": _words(values["AXIdentifier"]), "help": _words(values["AXHelp"]),
            "is_enabled": values["AXEnabled"] is not False,
            "is_focused": values["AXFocused"] is True,
            "is_actionable": values["AXEnabled"] is not False and (
                role in _PRESSED or (role in _ASK and "AXPress" in host.actions(element))
            ),
            "bounds": {"x": box[0], "y": box[1], "width": box[2], "height": box[3]},
        }
        if subrole:
            node["ax_subrole"] = subrole
        if values["AXSelected"] is not None:
            node["is_selected"] = values["AXSelected"] is True
        return node


def single(value: float) -> float:
    """The number as a browser reports it, which keeps 32 bits of it."""
    return float(struct.unpack("f", struct.pack("f", value))[0])


def _words(value: Any) -> str | None:
    if value is None or isinstance(value, (bytes, bytearray)):
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, float) and abs(value) < 1e30 and value == single(value):
        # Browsers keep a slider's number in 32 bits, so 0.2 arrives as 0.20000000298023224.
        return next(short for digits in range(1, 10) if single(float(short := f"{value:.{digits}g}")) == value)
    if not isinstance(value, (str, int, float)):
        return None
    text = str(value).strip()
    return text[:_MAX_TEXT] or None


__all__ = ["WindowRead", "WindowReader", "single"]
