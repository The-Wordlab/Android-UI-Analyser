"""Native Mac views: a page of text is one tall element, and a table shows its text in fields."""

from __future__ import annotations

from typing import Any

from android_ui_analyser.element_handles import descriptors
from android_ui_analyser.platforms import macos_scroll, macos_tree
from android_ui_analyser.platforms.geometry import DisplayGeometry
from fake_chat_mac import node

WINDOW = (0.0, 0.0, 640.0, 440.0)
GEOMETRY = DisplayGeometry.scaled(native_size=(640, 440), canonical_size=(640, 440), offset=(0, 0))


def page(top: float = 40, height: float = 4200) -> list[dict[str, Any]]:
    return [
        node("a", "AXScrollArea", (320, 40, 305, 350), "scroll area", role_description="scroll area"),
        node("b", "AXTextArea", (320, top, 300, height), "Page", value="Line 1", is_actionable=True),
    ]


def table(rows: int = 30, top: float = 60) -> list[dict[str, Any]]:
    found = [
        node("t0", "AXScrollArea", (10, 40, 300, 350), "scroll area", role_description="scroll area"),
        node("t1", "AXTable", (9, top, 302, rows * 24), "Rows"),
    ]
    for index in range(rows):
        y = top + index * 24
        found += [
            node(f"r{index}", "AXRow", (10, y, 300, 24), "table row", role_description="table row"),
            node(f"f{index}", "AXTextField", (26, y, 260, 24), f"Item {index}", is_actionable=True),
        ]
    return found


def area(nodes: list[dict[str, Any]], role: str = "AXScrollArea") -> macos_scroll.Panel:
    return next(p for p in macos_scroll.panels(nodes, WINDOW) if p.role == role)


def test_a_long_page_proves_how_far_it_moved() -> None:
    before, after = page(), page(top=-345)
    moved = macos_scroll.travelled(area(before), before, area(after), after, horizontal=False)
    assert moved == -385
    still = macos_scroll.travelled(area(before), before, area(before), before, horizontal=False)
    assert still == 0


def test_a_page_that_changed_its_length_is_no_proof() -> None:
    before, after = page(), page(top=-345, height=4300)
    assert macos_scroll.travelled(area(before), before, area(after), after, horizontal=False) == 0


def test_a_long_page_says_whether_more_follows() -> None:
    def edge(top: float, direction: str) -> bool | None:
        nodes = page(top=top)
        return macos_scroll.at_edge(area(nodes), WINDOW, direction, nodes)

    assert edge(40, "up") is False and edge(40, "down") is True
    assert edge(390 - 4200, "up") is True and edge(390 - 4200, "down") is False
    assert macos_scroll.at_edge(area(table()), WINDOW, "up") is None


def test_each_table_row_is_read_once_and_a_field_over_the_list_is_not_a_row() -> None:
    nodes = [*table(), node("c", "AXTextField", (15, 300, 280, 30), "Write here", is_actionable=True)]
    rows = macos_scroll.list_rows(area(nodes, "AXTable"), nodes)
    assert [row.text for row in rows] == [f"Item {index}" for index in range(30)]


def test_an_unnamed_scroll_area_keeps_its_identity_while_it_scrolls() -> None:
    def identity(nodes: list[dict[str, Any]]) -> set[str]:
        raw = macos_tree.envelope(nodes, app_id="com.example.Paper", window=WINDOW)
        elements = macos_tree.normalize(raw, (640, 440), geometry=GEOMETRY).elements
        found = zip(elements, descriptors(elements), strict=True)
        return {key for element, key in found if element.type == "ScrollArea"}

    first = identity([*table(), *page()])
    assert len(first) == 2
    assert identity([*table(top=-300), *page(top=-345)]) == first


def test_rows_scrolled_out_of_their_list_do_not_cover_a_button() -> None:
    button = node("ok", "AXButton", (20, 400, 120, 30), "Continue", is_actionable=True)
    nodes = [*table(), button]
    assert not macos_scroll.covered((80, 415), button, nodes)
    # A row on show, and any other control on top, still count.
    shown = node("in", "AXButton", (20, 200, 120, 30), "Below", is_actionable=True)
    assert macos_scroll.covered((80, 215), shown, [*nodes, shown])
    over = node("over", "AXButton", (60, 390, 60, 40), "Over", is_actionable=True)
    assert macos_scroll.covered((80, 415), button, [*nodes, over])


def test_a_field_named_after_its_kind_still_gives_its_value() -> None:
    nodes = table(rows=3)
    for index, item in enumerate(n for n in nodes if n["ax_role"] == "AXTextField"):
        item.update(label="text field", role_description="text field", value=f"Item {index}")
    nodes.append(node("head", "AXButton", (12, 78, 290, 12), "Name", is_actionable=True))
    nodes.append(node("col", "AXColumn", (12, 60, 290, 72), "column", role_description="column"))
    rows = macos_scroll.list_rows(area(nodes, "AXTable"), nodes)
    assert [row.text for row in rows] == ["Item 0", "Item 1", "Item 2"]


def test_a_web_page_is_read_whole_in_its_own_order() -> None:
    def part(ident: str, role: str, depth: int, text: str, y: float | None = None, x: float = 10) -> dict[str, Any]:
        frame = (0, 0, 0, 0) if y is None else (x, y, 100, 20)
        return {**node(ident, role, frame, text), "depth": depth}

    web = {**node("w", "AXWebArea", (0, 40, 600, 380), "Boats"), "depth": 3}
    nodes = [
        part("tab", "AXRadioButton", 2, "Another tab", 5),
        {**node("s", "AXScrollArea", (0, 40, 600, 380), "scroll area"), "depth": 2},
        web,
        part("h", "AXHeading", 4, "Paper boats", 50),
        part("l", "AXLink", 4, "Fold", 80),
        part("lt", "AXStaticText", 5, "Fold", 80),
        part("r", "AXStaticText", 4, "Float", 81, 200),
        part("far", "AXStaticText", 4, "The very end"),
        part("bar", "AXButton", 2, "Reload", 5),
    ]
    panel = macos_scroll.panel_at(nodes, WINDOW, GEOMETRY, (0, 40, 600, 420))
    assert panel is not None and panel.role == "AXWebArea"
    rows = macos_scroll.list_rows(panel, nodes)
    assert [row.text for row in rows] == ["Paper boats", "Fold  Float", "The very end"]
