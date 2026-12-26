"""Peekaboo ``see`` JSON -> AUA's canonical element list.

Pure: JSON in, elements out. Peekaboo already flattens the Accessibility tree to the elements an
agent can name or act on, with frames in global display points; the runtime wraps them with the
observed window so every published bound lands in that window's screenshot pixels.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Sequence
from typing import Any

from ..errors import UsageError
from ..identity import attach_stable_keys
from ..schema import Bounds, Element, MatchMode, Source, center_of
from .base import NormalizedTree
from .geometry import DisplayGeometry

TREE_FORMAT = "aua-macos-ax/1"

# A page in a browser scrolls as a whole. Its frame is the part you see.
SCROLL_ROLES = frozenset(
    {"AXScrollArea", "AXTable", "AXOutline", "AXList", "AXBrowser", "AXWebArea"}
)
_TOGGLE_ROLES = frozenset(
    {"AXCheckBox", "AXRadioButton", "AXSwitch", "AXToggle", "AXDisclosureTriangle"}
)
_FIELDS = frozenset({"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField", "AXDateField", "AXTimeField"})
_HOLDS_VALUE = frozenset({"AXPopUpButton", "AXSlider", "AXIncrementor", "AXStepper", "AXMenuButton"})
_BAR_PARTS = frozenset({"AXIncrementPage", "AXDecrementPage", "AXIncrementArrow", "AXDecrementArrow"})
# Window chrome whose only text is a number: rulers and scroll bar positions.
CHROME_ROLES = frozenset(
    {"AXWindow", "AXRuler", "AXRulerMarker", "AXScrollBar", "AXValueIndicator", "AXSplitter"}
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


def focus_rect(focus: Any) -> tuple[float, float, float, float] | None:
    """Peekaboo gives the focused control's frame as ``[[x, y], [width, height]]``."""
    try:
        (x, y), (width, height) = focus["frame"]
        rect = (float(x), float(y), float(x) + float(width), float(y) + float(height))
    except (KeyError, TypeError, ValueError):
        return None
    return rect if all(map(math.isfinite, rect)) else None


def canonical_bounds(node: dict[str, Any], geometry: DisplayGeometry) -> Bounds | None:
    """Where the node is on the window picture.

    A list often reports the frame of its whole content, thousands of points above and below
    the window, and that frame moves with every scroll or new message. Its visible slice is
    what an agent can use, and it holds still.
    """
    rect = native_rect(node)
    if rect is None:
        return None
    bounds = geometry.bounds_to_canonical(rect)
    if node.get("ax_role") not in SCROLL_ROLES:
        return bounds
    width, height = geometry.canonical_size
    visible = (
        max(0, bounds[0]),
        max(0, bounds[1]),
        min(width, bounds[2]),
        min(height, bounds[3]),
    )
    return visible if visible[0] < visible[2] and visible[1] < visible[3] else bounds


def _text(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def is_helper_ocr(node: dict[str, Any]) -> bool:
    """Text Peekaboo read off the picture itself; the app never published it.

    Peekaboo reads English only, so other scripts come out as junk letters. AuA reads the same
    picture with the right languages and labels those readings ``source=ocr``.
    """
    return not node.get("ax_role") and (
        str(node.get("description") or "").casefold() == "ocr"
        or str(node.get("id") or "").startswith("ocr_")
    )


def _squashed(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def _named_after_its_class(node: dict[str, Any]) -> bool:
    """Whether Peekaboo spelled out the identifier because the control has no name.

    Qt apps get their class path as an identifier (``Window.Body.TopBar.IconButton``), which
    reads as a label of a hundred letters and says nothing.
    """
    identifier = str(node.get("identifier") or "")
    spelled = identifier.replace("-button", "").replace("-", " ")
    return identifier.count(".") >= 2 and _squashed(spelled).casefold() == _squashed(
        node.get("label")
    ).casefold()


def app_nodes(nodes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the app itself published, without the text Peekaboo read off the picture.

    Peekaboo also writes such a reading into an unnamed button's label. The readings are listed
    beside the button, so a label made only of the ones inside it is not the app's own.
    """
    readings = [
        (rect, _squashed(node.get("label")))
        for node in nodes
        if is_helper_ocr(node) and (rect := native_rect(node)) is not None
    ]
    published: list[dict[str, Any]] = []
    for node in nodes:
        if is_helper_ocr(node):
            continue
        rect = native_rect(node)
        label = _squashed(node.get("label"))
        if (
            readings
            and rect is not None
            and label
            and node.get("ax_role") == "AXButton"
            and not any(_text(node.get(key)) for key in ("title", "value", "description", "help"))
        ):
            inside = [
                text
                for box, text in readings
                if text
                and rect[0] - 2 <= (box[0] + box[2]) / 2 <= rect[2] + 2
                and rect[1] - 2 <= (box[1] + box[3]) / 2 <= rect[3] + 2
            ]
            if inside and sorted("".join(inside)) == sorted(label):
                node = dict(node, label=None)
        if _named_after_its_class(node):
            node = dict(node, label=None)
        published.append(node)
    return published


def scroll_identity(node: dict[str, Any]) -> tuple[str, str, str] | None:
    """The app's own name for a scroll container, independent of where its content is."""
    role = str(node.get("ax_role") or "")
    if role not in SCROLL_ROLES:
        return None
    identifier = _text(node.get("identifier"))
    if identifier is not None and not identifier.startswith("_NS:"):
        return (role, "id", identifier)
    label = _text(node.get("label"))
    described = _text(node.get("role_description"))
    if label is None or (described is not None and label.casefold() == described.casefold()):
        return None
    return (role, "label", label)


def _scroll_binding(node: dict[str, Any]) -> tuple[str, str, str] | None:
    """What tells this container apart in its window: its name, or else its place.

    A scroll area reports only the part you see, so its frame holds still while it scrolls.
    """
    name = scroll_identity(node)
    if name is None and node.get("ax_role") == "AXScrollArea" and (rect := native_rect(node)):
        return ("AXScrollArea", "place", ",".join(str(round(edge)) for edge in rect))
    return name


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
        **({"depth": node["depth"]} if "depth" in node else {}),
        "ax_role": "AXSecureTextField",
        "bounds": node.get("bounds"),
        "label": "Secure field",
        "is_actionable": False,
        "is_enabled": False,
        "is_focused": node.get("is_focused") is True,
    }


def is_open_panel(nodes: Sequence[dict[str, Any]]) -> bool:
    return any(node.get("identifier") == "open-panel" for node in nodes)


def name_rows(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Lists select whole rows, so publish each row under the first name inside it."""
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


def _element(
    node: dict[str, Any], bounds: Bounds, window: str, *, binding: str | None = None
) -> Element | None:
    """One projection shared by display and exact target resolution."""
    node = public_node(node)
    ax_role = str(node.get("ax_role") or "")
    if ax_role in CHROME_ROLES or node.get("ax_subrole") in _BAR_PARTS:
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
    toggle, holds = ax_role in _TOGGLE_ROLES, False
    actionable = bool(node.get("is_actionable"))
    scrollable = ax_role in SCROLL_ROLES
    text = label or (None if toggle else value)
    if ax_role == "AXWebArea" and text is None:
        text = "page"  # keeps the page's place known when it has no title
    if ax_role in _FIELDS and label is not None:
        # What is in the field, and what the field is called.
        text, description = value if value != label else None, label
    elif ax_role in _HOLDS_VALUE and label is not None and value not in (None, label):
        description, holds = value, True
    elif ax_role == "AXStaticText" and label is not None and value not in (None, label):
        # What is written there, and what the app calls it: "42", "Result".
        text, description = value, label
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
        desc_is_value=holds,
        bounds=bounds,
        center=center_of(bounds),
        clickable=actionable,
        enabled=bool(node.get("is_enabled", True)),
        source=Source.hierarchy,
        window=window,
        runtime_binding=binding,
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
        if canonical_bounds(node, geometry) != element.bounds:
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
    nodes = [node for node in tree.get("elements") or [] if isinstance(node, dict)]
    names = Counter(name for node in nodes if (name := _scroll_binding(node)) is not None)
    # The element beside the frame the app reported for it.
    collected: list[tuple[Element, Bounds]] = []
    known = _known_owners(nodes)
    places: list[int] = []
    for place, node in enumerate(nodes):
        native = native_rect(node)
        bounds = canonical_bounds(node, geometry)
        if native is None or bounds is None:
            continue
        if bounds[2] <= 0 or bounds[3] <= 0 or bounds[0] >= width or bounds[1] >= height:
            continue
        # A container's place in this flat tree is only guessed from geometry, which moves with
        # its content. A name no other container in the window has identifies it instead.
        name = _scroll_binding(node)
        binding = "|".join(name) if name is not None and names[name] == 1 else None
        item = _element(node, bounds, window, binding=binding)
        if item is not None:
            frame = geometry.bounds_to_canonical(native)
            if frame != bounds:
                item = item.model_copy(update={"clipped": True})
            collected.append((item, frame))
            places.append(place)
    order = sorted(range(len(collected)), key=lambda at: (
        collected[at][0].bounds[1], collected[at][0].bounds[0]
    ))
    numbered = [
        (collected[at][0].model_copy(update={"id": index}), collected[at][1])
        for index, at in enumerate(order)
    ]
    containers = [(element, frame) for element, frame in numbered if element.scrollable]
    number_of = {places[at]: index for index, at in enumerate(order)}

    def owner(index: int) -> int | None:
        element, frame = numbered[index]
        if known is None:
            return _scroll_parent(element, frame, containers)
        above = known[places[order[index]]]
        while above is not None and above not in number_of:
            above = known[above]
        return None if above is None else number_of[above]

    elements = attach_stable_keys(
        [
            element.model_copy(update={"parent": owner(index)})
            for index, (element, _) in enumerate(numbered)
        ]
    )
    window_id = tree.get("window_id")
    return NormalizedTree(
        elements=elements,
        app_id=_text(tree.get("app_id")),
        surface_id=f"{window}:{window_id}" if isinstance(window_id, int) else None,
    )


def _known_owners(nodes: Sequence[dict[str, Any]]) -> list[int | None] | None:
    """The scroll container each node really stands in, when the reader kept the tree's depth."""
    if not nodes or not all(isinstance(node.get("depth"), int) for node in nodes):
        return None
    owners: list[int | None] = []
    open_containers: list[tuple[int, int]] = []  # depth and place
    for place, node in enumerate(nodes):
        while open_containers and open_containers[-1][0] >= node["depth"]:
            open_containers.pop()
        owners.append(open_containers[-1][1] if open_containers else None)
        if node.get("ax_role") in SCROLL_ROLES:
            open_containers.append((node["depth"], place))
    return owners


def _area(bounds: Bounds) -> int:
    return (bounds[2] - bounds[0]) * (bounds[3] - bounds[1])


def _scroll_parent(
    element: Element, frame: Bounds, containers: Sequence[tuple[Element, Bounds]]
) -> int | None:
    """The smallest scroll container whose column the element shares.

    Peekaboo's elements are flat, and macOS reports list rows even where the list clips them,
    such as under a toolbar, so a row's position cannot tell content from chrome. Scroll checks
    only sample elements inside the container, so claiming chrome in the same column is harmless.
    """

    ex1, _, ex2, _ = frame
    best: tuple[int, Element] | None = None
    for candidate, content in containers:
        if candidate.id == element.id:
            continue
        x1, _, x2, _ = content
        area = _area(content)
        if not (ex1 < x2 and x1 < ex2) or area <= _area(frame):
            continue
        if best is None or area < best[0]:
            best = (area, candidate)
    return int(best[1].id) if best is not None else None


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
    "app_nodes",
    "canonical_bounds",
    "envelope",
    "find_bounds",
    "focus_rect",
    "native_rect",
    "normalize",
    "parse_envelope",
    "scroll_identity",
]
