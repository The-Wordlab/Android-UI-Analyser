"""Peekaboo ``see`` JSON -> AUA's canonical element list.

Pure: JSON in, elements out. Peekaboo already flattens the Accessibility tree to the elements an
agent can name or act on, with frames in global display points; the runtime wraps them with the
observed window so every published bound lands in that window's screenshot pixels.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from typing import Any

from ..errors import UsageError
from ..identity import attach_stable_keys
from ..schema import Bounds, Element, MatchMode, Source, center_of
from .base import NormalizedTree
from .geometry import DisplayGeometry

TREE_FORMAT = "aua-macos-ax/1"

SCROLL_ROLES = frozenset({"AXScrollArea", "AXTable", "AXOutline", "AXList", "AXBrowser"})
_TOGGLE_ROLES = frozenset({"AXCheckBox", "AXRadioButton", "AXSwitch", "AXToggle"})
# Window chrome whose only text is a number: rulers and scroll bar positions.
_SKIPPED_ROLES = frozenset(
    {"AXWindow", "AXRuler", "AXRulerMarker", "AXScrollBar", "AXValueIndicator"}
)


def envelope(
    elements: Sequence[dict[str, Any]],
    *,
    app_id: str | None,
    window: tuple[float, float, float, float],
    system: bool = False,
    sheet: bool = False,
    window_id: int | None = None,
) -> str:
    return json.dumps(
        {
            "format": TREE_FORMAT,
            "app_id": app_id,
            "system": system,
            "sheet": sheet,
            "window_id": window_id,
            "window": list(window),
            "elements": [public_node(node) for node in elements],
        }
    )


def parse_envelope(raw_tree: str) -> dict[str, Any]:
    try:
        value = json.loads(raw_tree)
    except json.JSONDecodeError:
        raise UsageError("macOS tree is not JSON") from None
    if not isinstance(value, dict) or value.get("format") != TREE_FORMAT:
        raise UsageError(f"macOS tree must be {TREE_FORMAT}")
    return value


def native_rect(element: dict[str, Any]) -> tuple[float, float, float, float] | None:
    frame = element.get("bounds")
    if not isinstance(frame, dict):
        return None
    try:
        x, y = float(frame["x"]), float(frame["y"])
        width, height = float(frame["width"]), float(frame["height"])
    except (KeyError, TypeError, ValueError):
        return None
    if (
        width <= 0
        or height <= 0
        or not all(math.isfinite(v) for v in (x, y, x + width, y + height))
    ):
        return None
    return (x, y, x + width, y + height)


def _text(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def is_secure(node: dict[str, Any]) -> bool:
    """Some apps expose AXSecureTextField as the subrole of AXTextField."""
    for key in ("ax_role", "ax_subrole", "subrole", "role", "role_description"):
        role = str(node.get(key, "")).casefold().replace(" ", "").replace("_", "")
        if role in {"axsecuretextfield", "securetextfield", "passwordfield", "securetextentry"}:
            return True
    return node.get("is_secure") is True or node.get("is_password") is True


def public_node(node: dict[str, Any]) -> dict[str, Any]:
    if not is_secure(node):
        return node
    # Strip values, free text and computed identifiers before building a cacheable tree.
    return {
        "ax_role": "AXSecureTextField",
        "bounds": node.get("bounds"),
        "label": "Secure field",
        "is_actionable": False,
        "is_enabled": False,
        "is_focused": node.get("is_focused") is True,
    }


def is_open_panel(nodes: Sequence[dict[str, Any]]) -> bool:
    return any(node.get("identifier") == "open-panel" for node in nodes)


def name_panel_rows(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """In a file window only the whole row can be selected, so publish it under its own name."""
    if not is_open_panel(nodes):
        return nodes
    texts = [
        (rect, index) for index, node in enumerate(nodes)
        if node.get("ax_role") in {"AXStaticText", "AXTextField"} and (rect := native_rect(node))
    ]
    named = list(nodes)
    for row, node in enumerate(nodes):
        rect = native_rect(node) if node.get("ax_role") == "AXRow" else None
        inside = [
            (box[0], index) for box, index in texts
            if rect and rect[0] <= box[0] < rect[2] and rect[1] <= (box[1] + box[3]) / 2 < rect[3]
        ]
        if not inside:
            continue
        index = min(inside)[1]
        name = _text(nodes[index].get("value")) or _text(nodes[index].get("label"))
        if name and nodes[index].get("identifier") != "xSidebarHeader":
            named[row] = dict(node, label=name, is_actionable=True)
            named[index] = dict(nodes[index], is_actionable=False)
    return named


def _element(node: dict[str, Any], bounds: Bounds, window: str) -> Element | None:
    """One projection shared by display and exact target resolution."""
    node = public_node(node)
    ax_role = str(node.get("ax_role") or "")
    if ax_role in _SKIPPED_ROLES:
        return None
    role_description = _text(node.get("role_description"))
    label = _text(node.get("label"))
    # Peekaboo falls back to the role's name ("group", "cell") when an element has none.
    if (
        label is not None
        and role_description is not None
        and label.casefold() == role_description.casefold()
    ):
        label = None
    value = _text(node.get("value"))
    description = _text(node.get("description"))
    toggle = ax_role in _TOGGLE_ROLES
    actionable = bool(node.get("is_actionable"))
    scrollable = ax_role in SCROLL_ROLES
    text = label or (None if toggle else value)
    if text is None and description is None and not actionable and not scrollable:
        return None
    if description is None and text is None and actionable:
        description = role_description
    identifier = _text(node.get("identifier"))
    if identifier is not None and identifier.startswith("_NS:"):
        identifier = None
    return Element(
        id=-1,
        type=ax_role.removeprefix("AX") or str(node.get("role") or "Element"),
        text=text,
        resource_id=identifier,
        content_desc=description if description != text else None,
        bounds=bounds,
        center=center_of(bounds),
        clickable=actionable,
        enabled=bool(node.get("is_enabled", True)),
        source=Source.hierarchy,
        window=window,
        checkable=True if toggle else None,
        checked=(value == "1") if toggle and value in {"0", "1"} else None,
        indeterminate=True if toggle and value == "2" else None,
        focused=node.get("is_focused") is True,
        selected=True if node.get("is_selected") else None,
        scrollable=True if scrollable else None,
        password=True if ax_role == "AXSecureTextField" else None,
    )


def resolve_target(
    nodes: Sequence[dict[str, Any]],
    element: Element,
    geometry: DisplayGeometry,
    *,
    system: bool,
    sheet: bool = False,
) -> dict[str, Any] | None:
    """Never infer an accessibility action from the smallest rectangle under a point."""
    window = "system" if system else "sheet" if sheet else "app"
    if not element.enabled or not element.clickable or element.window != window:
        return None
    match = None
    for node in nodes:
        rect = native_rect(node)
        if rect is None or geometry.bounds_to_canonical(rect) != element.bounds:
            continue
        actual = _element(node, element.bounds, window)
        if (
            actual is None
            or actual.type != element.type
            or actual.resource_id != element.resource_id
            or actual.text != element.text
            or (not element.named_by and actual.content_desc != element.content_desc)
        ):
            continue
        if match is not None or not actual.enabled or not actual.clickable or not node.get("id"):
            return None
        match = node
    if match is None or sum(n.get("id") == match["id"] for n in nodes) != 1:
        return None
    return match


def normalize(
    raw_tree: str,
    screen_size: tuple[int, int],
    *,
    geometry: DisplayGeometry,
    ignored_app_ids: Sequence[str] = (),
) -> NormalizedTree:
    del ignored_app_ids  # one app's window is observed at a time
    tree = parse_envelope(raw_tree)
    window = "system" if tree.get("system") else "sheet" if tree.get("sheet") else "app"
    width, height = screen_size
    collected: list[Element] = []
    for node in tree.get("elements") or []:
        if not isinstance(node, dict):
            continue
        native = native_rect(node)
        if native is None:
            continue
        bounds: Bounds = geometry.bounds_to_canonical(native)
        if bounds[2] <= 0 or bounds[3] <= 0 or bounds[0] >= width or bounds[1] >= height:
            continue
        item = _element(node, bounds, window)
        if item is not None:
            collected.append(item)
    collected.sort(key=lambda element: (element.bounds[1], element.bounds[0]))
    numbered = [element.model_copy(update={"id": index}) for index, element in enumerate(collected)]
    containers = [el for el in numbered if el.scrollable]
    elements = attach_stable_keys(
        [
            element.model_copy(update={"parent": _scroll_parent(element, containers)})
            for element in numbered
        ]
    )
    window_id = tree.get("window_id")
    return NormalizedTree(
        elements=elements,
        app_id=_text(tree.get("app_id")),
        surface_id=f"{window}:{window_id}" if isinstance(window_id, int) else None,
    )


def _area(bounds: Bounds) -> int:
    return (bounds[2] - bounds[0]) * (bounds[3] - bounds[1])


def _scroll_parent(element: Element, elements: Sequence[Element]) -> int | None:
    """The smallest scroll container whose column the element shares.

    Peekaboo's elements are flat, and macOS reports list rows even where the list clips them,
    such as under a toolbar, so a row's position cannot tell content from chrome. Scroll checks
    only sample elements inside the container, so claiming chrome in the same column is harmless.
    """

    ex1, _, ex2, _ = element.bounds
    best: Element | None = None
    for candidate in elements:
        if candidate.id == element.id or not candidate.scrollable:
            continue
        x1, _, x2, _ = candidate.bounds
        if not (ex1 < x2 and x1 < ex2) or _area(candidate.bounds) <= _area(element.bounds):
            continue
        if best is None or _area(candidate.bounds) < _area(best.bounds):
            best = candidate
    return int(best.id) if best is not None else None


_BY_TOKENS = frozenset({"text", "id", "rid", "desc"})


def find_bounds(
    raw_tree: str,
    screen_size: tuple[int, int],
    *,
    geometry: DisplayGeometry,
    query: str,
    match: MatchMode | str = MatchMode.contains,
    ignore_case: bool = False,
    by: str = "text",
) -> Bounds | None:
    """Bounds of the first visible element whose text, identifier or description matches."""

    by = (by or "text").lower()
    if by not in _BY_TOKENS:
        raise UsageError(
            f"unknown selector field 'by={by}'",
            hint="Choose one of: " + ", ".join(sorted(_BY_TOKENS)) + ".",
        )
    mode = MatchMode(match)
    pattern = (
        re.compile(query, re.IGNORECASE if ignore_case else 0) if mode is MatchMode.regex else None
    )
    wanted = query.casefold() if ignore_case else query

    def matches(candidate: str | None) -> bool:
        if candidate is None:
            return False
        if pattern is not None:
            return pattern.search(candidate) is not None
        subject = candidate.casefold() if ignore_case else candidate
        return subject == wanted if mode is MatchMode.exact else wanted in subject

    for element in normalize(raw_tree, screen_size, geometry=geometry).elements:
        if by in ("id", "rid"):
            candidates: tuple[str | None, ...] = (element.resource_id,)
        elif by == "desc":
            candidates = (element.content_desc,)
        else:
            candidates = (element.text, element.content_desc)
        if any(matches(candidate) for candidate in candidates):
            return element.bounds
    return None


__all__ = [
    "SCROLL_ROLES",
    "TREE_FORMAT",
    "envelope",
    "find_bounds",
    "native_rect",
    "normalize",
    "parse_envelope",
]
