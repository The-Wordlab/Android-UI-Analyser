"""Which Mac list to scroll, how far it moved, and whether it is at its end.

Pure: Peekaboo nodes in, answers out. The runtime sends the input and reads the window again.

A Mac list tells where it is in one of two ways. Some report the frame of their whole content,
which slides past the window. Others report only the part you see. Rows are the common ground:
a row that is listed before and after has moved by exactly what the list scrolled, even when
the app loaded more rows in between and the content's own frame jumped.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ..schema import Bounds
from .geometry import DisplayGeometry
from .macos_tree import CHROME_ROLES, SCROLL_ROLES, canonical_bounds, native_rect, scroll_identity
from .runtime import ListRow

Rect = tuple[float, float, float, float]

_JITTER = 2.0  # points
_BAR_REACH = 24.0  # how far beside its list a scroll bar may stand
# A focused control in which Page Up and Page Down only move the view or the text cursor.
PAGE_KEY_ROLES = SCROLL_ROLES | {
    "AXTextArea",
    "AXTextField",
    "AXSearchField",
    "AXWebArea",
    "AXWindow",
    "AXGroup",
}
# A focused control, or one under the pointer, whose value a key or a wheel can change.
VALUE_ROLES = frozenset(
    {
        "AXSlider",
        "AXIncrementor",
        "AXStepper",
        "AXComboBox",
        "AXPopUpButton",
        "AXMenuButton",
        "AXMenu",
        "AXMenuItem",
        "AXRadioButton",
        "AXRadioGroup",
        "AXTabGroup",
        "AXDateField",
        "AXDateTimeArea",
        "AXTimeField",
        "AXLevelIndicator",
        "AXColorWell",
    }
)


@dataclass(frozen=True)
class Panel:
    """One scroll container in one frame, in display points."""

    node: dict[str, Any]
    frame: Rect
    visible: Rect

    @property
    def role(self) -> str:
        return str(self.node.get("ax_role") or "")


def _clip(rect: Rect, window: Rect) -> Rect:
    return (
        max(rect[0], window[0]),
        max(rect[1], window[1]),
        min(rect[2], window[2]),
        min(rect[3], window[3]),
    )


def panels(nodes: Sequence[dict[str, Any]], window: Rect) -> list[Panel]:
    found = []
    for node in nodes:
        frame = native_rect(node)
        if node.get("ax_role") not in SCROLL_ROLES or frame is None:
            continue
        visible = _clip(frame, window)
        if visible[0] < visible[2] and visible[1] < visible[3]:
            found.append(Panel(node, frame, visible))
    return found


def panel_at(
    nodes: Sequence[dict[str, Any]], window: Rect, geometry: DisplayGeometry, box: Bounds
) -> Panel | None:
    """The container published with these bounds. A scroll area and its list can share them."""
    matches = [p for p in panels(nodes, window) if canonical_bounds(p.node, geometry) == box]
    pages = [p for p in matches if p.role == "AXWebArea"]
    areas = [p for p in matches if p.role == "AXScrollArea"]
    for group in (pages, areas, matches):
        if len(group) == 1:
            return group[0]
    return None


def same_panel(before: Panel, nodes: Sequence[dict[str, Any]], window: Rect) -> Panel | None:
    """The same container in a later frame, or None when that cannot be told."""
    name = scroll_identity(before.node)
    column = [
        p
        for p in panels(nodes, window)
        if p.role == before.role
        and scroll_identity(p.node) == name
        and abs(p.frame[0] - before.frame[0]) <= _JITTER
        and abs(p.frame[2] - before.frame[2]) <= _JITTER
    ]
    if name is None:
        # Nothing names it, so only a container that did not move or resize is surely the same,
        # unless the column holds just one.
        still = [p for p in column if p.frame == before.frame]
        column = still or column
    return column[0] if len(column) == 1 else None


def _rows(panel: Panel, nodes: Sequence[dict[str, Any]]) -> dict[tuple[Any, ...], Rect]:
    """Where each item that can be recognised again stands. Look-alikes are left out."""
    seen: Counter[tuple[Any, ...]] = Counter()
    places: dict[tuple[Any, ...], Rect] = {}
    for node in nodes:
        rect = native_rect(node)
        text = _spoken(node) or str(node.get("description") or "")
        if rect is None or node.get("ax_role") in SCROLL_ROLES | CHROME_ROLES or not text:
            continue
        # Rows clipped out of a scroll area keep their place above and below it.
        if not panel.frame[0] <= (rect[0] + rect[2]) / 2 <= panel.frame[2]:
            continue
        key = (
            node.get("ax_role"),
            node.get("identifier"),
            text,
            round(rect[2] - rect[0]),
            round(rect[3] - rect[1]),
        )
        seen[key] += 1
        places[key] = rect
    return {key: place for key, place in places.items() if seen[key] == 1}


_FIELD_ROLES = frozenset({"AXTextField", "AXTextArea"})
_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{1,23}")


def _content(panel: Panel, nodes: Sequence[dict[str, Any]]) -> tuple[Any, Rect] | None:
    """The one item that fills this container and is longer than it, such as a page of text.

    The app reports its whole frame, which slides under the container and so tells where it is.
    """
    left, top, right, bottom = panel.frame
    long = [
        (node, rect)
        for node in nodes
        if node is not panel.node
        and node.get("ax_role") not in CHROME_ROLES
        and (rect := native_rect(node)) is not None
        and left - _BAR_REACH <= rect[0]
        and rect[2] <= right + _BAR_REACH
        and rect[2] - rect[0] >= 0.6 * (right - left)
        and rect[3] - rect[1] > bottom - top + _JITTER
        and rect[1] < bottom
        and rect[3] > top
    ]
    if len(long) != 1:
        return None
    node, rect = long[0]
    return (node.get("ax_role"), node.get("identifier")), rect


def list_rows(panel: Panel, nodes: Sequence[dict[str, Any]]) -> list[ListRow]:
    """The rows of this container from top to bottom, whether or not they are on screen.

    A row is what the app lists across the container's width. What it holds is told apart from
    a toolbar or text field drawn over the list by being the row's own part, not a control.
    """
    if panel.role == "AXWebArea":
        return _page_lines(panel, nodes)
    left, top, right, bottom = panel.frame
    width = right - left
    items: list[tuple[Rect, dict[str, Any]]] = []
    # Tables often show the text of a row in a field. A field outside every row is a composer,
    # and where the app names its rows, anything else in the list is a header.
    lines = [
        rect
        for node in nodes
        if node.get("ax_role") == "AXRow"
        and (rect := native_rect(node)) is not None
        and left - _BAR_REACH <= rect[0]
        and rect[2] <= right + _BAR_REACH
        and top - _JITTER <= (rect[1] + rect[3]) / 2 <= bottom + _JITTER
    ]

    def in_row(rect: Rect) -> bool:
        return any(
            line[0] - _JITTER <= rect[0]
            and line[1] - _JITTER <= rect[1]
            and rect[2] <= line[2] + _JITTER
            and rect[3] <= line[3] + _JITTER
            for line in lines
        )

    for node in nodes:
        rect = native_rect(node)
        if (
            rect is None
            or node is panel.node
            or node.get("ax_role") in SCROLL_ROLES | CHROME_ROLES | {"AXColumn"}
            or ((lines or node.get("ax_role") in _FIELD_ROLES) and not in_row(rect))
            or rect[0] < left - _BAR_REACH
            or rect[2] > right + _BAR_REACH
            or not top - _JITTER <= (rect[1] + rect[3]) / 2 <= bottom + _JITTER
        ):
            continue
        items.append((rect, node))
    items.sort(key=lambda item: (item[0][1], item[0][1] - item[0][3], item[0][0]))
    rows: list[ListRow] = []
    index = 0
    while index < len(items):
        cover, node = items[index]
        index += 1
        if cover[2] - cover[0] < 0.6 * width:
            continue
        parts = []
        # Sorted by top edge, so everything inside this row follows it.
        for rect, part in items[index:]:
            if rect[1] >= cover[3] - _JITTER:
                break
            if rect[3] <= cover[3] + _JITTER and (
                rect == cover
                or not part.get("is_actionable")
                or part.get("ax_role") in _FIELD_ROLES
            ):
                parts.append((rect, part))
        while index < len(items) and items[index][0] == cover:
            index += 1
        if node.get("ax_role") == "AXRow":
            # Its cells are its parts, not more rows.
            own = {id(part) for _, part in parts}
            while index < len(items) and id(items[index][1]) in own:
                index += 1
        text = _spoken(node)
        fields = tuple(
            (name, said)
            for rect, part in parts
            if rect == cover
            and _FIELD_NAME.fullmatch(name := str(part.get("identifier") or ""))
            and (said := _spoken(part))
        )
        if not text:
            text = " ".join(said for _, part in parts if (said := _spoken(part)))
        if text or fields:
            rows.append(ListRow(text, fields))
    return rows


def _page_lines(panel: Panel, nodes: Sequence[dict[str, Any]]) -> list[ListRow]:
    """The words of a page in the page's own order, whether or not they are on screen.

    A browser gives far-away text no usable place, so the order of the tree counts here. What
    stands side by side becomes one line, and a link and the words inside it are one entry.
    """
    start = next((at for at, node in enumerate(nodes) if node is panel.node), None)
    depth = panel.node.get("depth")
    if start is None or depth is None:
        return []
    lines: list[tuple[float | None, list[str]]] = []
    said: list[str] = []
    for node in nodes[start + 1 :]:
        if node.get("depth", 0) <= depth:
            break
        text = " ".join(_spoken(node).split())
        if not text or node.get("ax_role") in SCROLL_ROLES | CHROME_ROLES:
            continue
        if any(text.casefold() in other for other in said[-4:]):
            continue
        said.append(text.casefold())
        rect = native_rect(node)
        top = None if rect is None else rect[1]
        if lines and top is not None and lines[-1][0] is not None and abs(lines[-1][0] - top) <= 6:
            lines[-1][1].append(text)
        else:
            lines.append((top, [text]))
    return [ListRow("  ".join(line)) for _, line in lines]


def _spoken(node: dict[str, Any]) -> str:
    kind = str(node.get("role_description") or "").casefold()
    for name in ("label", "value"):
        text = str(node.get(name) or "").strip()
        if text and text.casefold() != kind:
            return text
    return ""


def _shown(panel: Panel, rect: Rect) -> bool:
    x, y = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2
    left, top, right, bottom = panel.visible
    return left <= x <= right and top <= y <= bottom


def travelled(
    before: Panel,
    before_nodes: Sequence[dict[str, Any]],
    after: Panel,
    after_nodes: Sequence[dict[str, Any]],
    *,
    horizontal: bool,
) -> float:
    """How far the content moved on screen, in points. Negative is up or left, 0 is not at all."""
    axis = 0 if horizontal else 1
    old, new = _rows(before, before_nodes), _rows(after, after_nodes)
    shared = old.keys() & new.keys()
    # A toolbar over the list stays put and says nothing about the list.
    moving = sorted(
        shift for key in shared if abs(shift := new[key][axis] - old[key][axis]) > _JITTER
    )
    if moving:
        typical = moving[len(moving) // 2]
        agreeing = sum(abs(shift - typical) <= _JITTER for shift in moving)
        if agreeing >= 2 and agreeing * 2 > len(moving):
            return typical
        if len(moving) == 1 and sum(_shown(before, old[key]) for key in shared) == 1:
            return typical
    if not horizontal:
        page, page_now = _content(before, before_nodes), _content(after, after_nodes)
        if page is not None and page_now is not None and page[0] == page_now[0]:
            same_length = abs(
                (page[1][3] - page[1][1]) - (page_now[1][3] - page_now[1][1])
            ) <= _JITTER
            shift = page_now[1][1] - page[1][1]
            if same_length and abs(shift) > _JITTER:
                return shift
    size = before.frame[axis + 2] - before.frame[axis]
    resized = abs(size - (after.frame[axis + 2] - after.frame[axis])) > _JITTER
    if resized or before.frame == before.visible:
        return 0.0
    moved = after.frame[axis] - before.frame[axis]
    return moved if abs(moved) > _JITTER else 0.0


def turned_over(
    before: Panel,
    before_nodes: Sequence[dict[str, Any]],
    after: Panel,
    after_nodes: Sequence[dict[str, Any]],
) -> bool:
    """Whether the rows on screen were replaced without any row staying to measure by."""
    old = {key for key, rect in _rows(before, before_nodes).items() if _shown(before, rect)}
    new = {key for key, rect in _rows(after, after_nodes).items() if _shown(after, rect)}
    return len(old - new) >= 2 and len(new - old) >= 2


def at_edge(
    panel: Panel, window: Rect, direction: str, nodes: Sequence[dict[str, Any]] = ()
) -> bool | None:
    """Is there nothing more this way? None when the container shows only its own window.

    ``direction`` is the finger's: ``up`` asks for later items. The far end must stick out of
    the window, or the frame may be a plain viewport that always fits.
    """
    if panel.role == "AXScrollArea":
        page = _content(panel, nodes)
        if page is None or direction in ("left", "right"):
            return None
        if direction == "up":
            return page[1][3] <= panel.frame[3] + _JITTER
        return page[1][1] >= panel.frame[1] - _JITTER
    low, high = (0, 2) if direction in ("left", "right") else (1, 3)
    before_window = panel.frame[low] < window[low] - _JITTER
    after_window = panel.frame[high] > window[high] + _JITTER
    if not before_window and not after_window:
        return None
    return not after_window if direction in ("up", "left") else not before_window


def scroll_bar(
    panel: Panel, nodes: Sequence[dict[str, Any]], *, horizontal: bool
) -> dict[str, Any] | None:
    """The one enabled scroll bar standing at this container's side."""
    bars = []
    left, top, right, bottom = panel.visible
    for node in nodes:
        rect = native_rect(node)
        if node.get("ax_role") != "AXScrollBar" or rect is None or not node.get("id"):
            continue
        wide = rect[2] - rect[0] > rect[3] - rect[1]
        if wide != horizontal or node.get("is_enabled") is False:
            continue
        if horizontal:
            beside = top <= rect[1] <= bottom + _BAR_REACH
            shared = min(right, rect[2]) - max(left, rect[0])
            enough = shared >= 0.5 * (right - left)
        else:
            beside = left <= rect[0] <= right + _BAR_REACH
            shared = min(bottom, rect[3]) - max(top, rect[1])
            enough = shared >= 0.5 * (bottom - top)
        if beside and enough:
            bars.append(node)
    return bars[0] if len(bars) == 1 else None


def changes_value_at(point: tuple[float, float], nodes: Sequence[dict[str, Any]]) -> bool:
    """Whether a wheel at this point could change a control's value instead of scrolling."""
    x, y = point
    return any(
        rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3]
        for node in nodes
        if node.get("ax_role") in VALUE_ROLES and (rect := native_rect(node)) is not None
    )


def _overlaps(a: Rect, b: Rect) -> bool:
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def covered(
    point: tuple[float, float], button: dict[str, Any], nodes: Sequence[dict[str, Any]]
) -> bool:
    """Whether another control, one that does not hold this button, lies at the point too."""
    own = native_rect(button)
    x, y = point
    # Rows that scrolled out of their list keep a frame, often under the buttons beside it.
    views = [
        rect
        for node in nodes
        if node.get("ax_role") == "AXScrollArea" and (rect := native_rect(node)) is not None
    ]
    lines = [
        rect
        for node in nodes
        if node.get("ax_role") == "AXRow"
        and (rect := native_rect(node)) is not None
        and any(view[0] - _JITTER <= rect[0] and rect[2] <= view[2] + _JITTER for view in views)
        and not any(_overlaps(rect, view) for view in views)
    ]
    return own is not None and any(
        not (
            rect[0] <= own[0] and rect[1] <= own[1] and rect[2] >= own[2] and rect[3] >= own[3]
        )
        for node in nodes
        if node is not button
        and node.get("is_actionable")
        and (rect := native_rect(node)) is not None
        and rect[0] <= x <= rect[2]
        and rect[1] <= y <= rect[3]
        and not any(
            line[0] - _JITTER <= rect[0]
            and line[1] - _JITTER <= rect[1]
            and rect[2] <= line[2] + _JITTER
            and rect[3] <= line[3] + _JITTER
            for line in lines
        )
    )


def wheel_point(panel: Panel, nodes: Sequence[dict[str, Any]]) -> tuple[float, float] | None:
    """A visible point of the container with no control under it that a wheel would change."""
    left, top, right, bottom = panel.visible
    nested = [
        other.visible
        for other in panels(nodes, panel.visible)
        if other.node is not panel.node
        and (other.frame[2] - other.frame[0]) * (other.frame[3] - other.frame[1])
        < (panel.frame[2] - panel.frame[0]) * (panel.frame[3] - panel.frame[1])
        and other.frame[2] - other.frame[0] < 0.9 * (panel.frame[2] - panel.frame[0])
    ]
    for across, down in ((0.5, 0.5), (0.5, 0.35), (0.5, 0.65), (0.25, 0.5), (0.75, 0.5)):
        x, y = left + (right - left) * across, top + (bottom - top) * down
        if not changes_value_at((x, y), nodes) and not any(
            box[0] <= x <= box[2] and box[1] <= y <= box[3] for box in nested
        ):
            return x, y
    return None


def page_key_reaches(
    panel: Panel,
    nodes: Sequence[dict[str, Any]],
    window: Rect,
    focus_role: str | None,
    focus: Rect | None,
) -> bool:
    """May Page Up or Page Down stand in for scrolling this container?

    The key goes to whatever has the keyboard focus. It is used only when that is a plain text
    field or a list in this container's own column, and no other list there could take the key.
    """
    if focus_role not in PAGE_KEY_ROLES or focus is None:
        return False
    middle = (focus[0] + focus[2]) / 2
    if not panel.frame[0] <= middle <= panel.frame[2]:
        return False
    rivals = [
        other
        for other in panels(nodes, window)
        if other.node is not panel.node
        and other.frame[0] <= middle <= other.frame[2]
        and abs((other.frame[2] - other.frame[0]) - (panel.frame[2] - panel.frame[0])) > _BAR_REACH
    ]
    return not rivals


__all__ = [
    "PAGE_KEY_ROLES",
    "VALUE_ROLES",
    "Panel",
    "at_edge",
    "changes_value_at",
    "covered",
    "list_rows",
    "page_key_reaches",
    "panel_at",
    "panels",
    "same_panel",
    "scroll_bar",
    "travelled",
    "turned_over",
    "wheel_point",
]
