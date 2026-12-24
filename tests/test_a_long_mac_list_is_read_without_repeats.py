"""A long list is read as rows from the accessibility tree, joined page by page.

Reading a chat screen by screen cost a picture, text recognition and a full element list each
time, and the caller had to find the repeated rows by itself.
"""

from __future__ import annotations

import pytest

from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import UnsupportedPlatformCapabilityError, UsageError
from android_ui_analyser.list_rows import RowCollector, published_row
from android_ui_analyser.mcp_server import _dispatch
from android_ui_analyser.platforms import macos_runtime, macos_scroll
from android_ui_analyser.platforms.base import NormalizedTree
from android_ui_analyser.platforms.runtime import ListRow, ScrollStep
from android_ui_analyser.schema import Element
from conftest import FakeDevice, make_config
from fake_chat_mac import ChatMac, engine, node
from test_platform_runtime import _NeutralAdapter, _NeutralRuntime


@pytest.fixture(autouse=True)
def a_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("shutil.which", lambda name: f"/fake/bin/{name}")
    monkeypatch.setattr(macos_runtime.time, "sleep", lambda _s: None)


def rows(*texts: str) -> list[ListRow]:
    return [ListRow(text) for text in texts]


def joined(*pages: list[ListRow], earlier: bool) -> tuple[list[str], int]:
    collector = RowCollector()
    for page in pages:
        collector.add(page, earlier=earlier)
    return [row.text for row in collector.rows], collector.breaks


def test_pages_join_in_both_directions() -> None:
    later, sooner = rows("c", "d", "e"), rows("a", "b", "c", "d")
    assert joined(later, sooner, earlier=True) == (["a", "b", "c", "d", "e"], 0)
    assert joined(sooner, later, earlier=False) == (["a", "b", "c", "d", "e"], 0)


def test_equal_rows_are_not_merged_into_one() -> None:
    first, second = rows("ok", "b", "ok", "c"), rows("ok", "a", "ok", "b", "ok")
    assert joined(first, second, earlier=True) == (["ok", "a", "ok", "b", "ok", "c"], 0)


def test_a_row_edited_while_reading_is_kept_as_last_seen() -> None:
    assert joined(rows("a", "b", "c"), rows("a", "b, edited", "c"), earlier=True)[0] == [
        "a", "b, edited", "c",
    ]
    assert joined(rows("b", "c", "d"), rows("a", "b, edited", "c"), earlier=True)[0] == [
        "a", "b, edited", "c", "d",
    ]


def test_pages_that_share_nothing_are_a_counted_break() -> None:
    assert joined(rows("x", "y"), rows("a", "b"), earlier=True) == (["a", "b", "x", "y"], 1)
    assert joined(rows("a", "b"), rows("x", "y"), earlier=False) == (["a", "b", "x", "y"], 1)
    assert joined(rows("a"), [], earlier=False) == (["a"], 0)


def test_named_parts_replace_the_joined_text() -> None:
    row = ListRow("Rosa, hello, 10:30", (("sender", "Rosa"), ("message", "hello")))
    assert published_row(row) == {"sender": "Rosa", "message": "hello"}
    assert published_row(ListRow("Plain")) == {"text": "Plain"}


def test_one_read_returns_every_loaded_row(tmp_path) -> None:
    mac = ChatMac(rows=40)
    result = engine(tmp_path, mac).read_list()
    assert result["ok"] and result["outcome"] == "read" and result["pages"] == 0
    assert result["count"] == 40 and result["rows"][0] == {"sender": "Rosa"}
    assert not mac.wheels and not mac.keys and not mac.sent("scroll")


def test_pages_add_the_rows_that_load_and_nothing_twice(tmp_path) -> None:
    mac = ChatMac(rows=20)
    move = mac.move

    def move_and_load(later: float) -> None:
        move(later)
        if mac.rows < 60:
            mac.load_earlier(20)

    mac.move = move_and_load  # type: ignore[method-assign]
    nodes = mac.nodes
    mac.nodes = lambda: [  # type: ignore[method-assign]
        item for item in nodes() if item["ax_role"] != "AXCell"
    ]
    result = engine(tmp_path, mac, ocr={"enabled": True}).read_list("page-up", pages=3)
    texts = [row["text"] for row in result["rows"]]
    assert texts == [f"Message {number}" for number in range(-40, 20)]
    assert result["pages"] == 3 and "breaks" not in result
    # One window read finds the list, one or two follow each page. No picture is read for text.
    assert mac.sees <= 9


def test_the_end_and_a_list_that_will_not_move_are_told_apart(tmp_path) -> None:
    short = ChatMac(rows=12)
    done = engine(tmp_path / "a", short).read_list("page-up", pages=20)
    assert done["ok"] and done["outcome"] == "reached-end" and done["pages"] < 20

    stuck = ChatMac(top=1500)
    stuck.wheel_works = stuck.page_keys_work = False
    failed = engine(tmp_path / "b", stuck).read_list("page-up", pages=2)
    assert not failed["ok"] and failed["outcome"] == "movement-unverified"
    assert failed["count"] == 40 and "keyboard focus" in failed["hint"]


def test_controls_drawn_over_the_list_are_not_its_rows() -> None:
    nodes = ChatMac(rows=10, top=300).nodes()
    window = (0.0, 30.0, 800.0, 630.0)
    panel = next(
        p for p in macos_scroll.panels(nodes, window) if p.node["label"] == "Messages"
    )
    found = macos_scroll.list_rows(panel, nodes)
    assert [row.text for row in found] == [f"Message {n}" for n in range(10)]
    assert {row.fields for row in found} == {(("sender", "Rosa"),)}


def test_table_rows_without_a_name_speak_through_their_cells() -> None:
    window = (0.0, 0.0, 500.0, 400.0)
    nodes = [node("elem_1", "AXTable", (0, 0, 500, 900), "Plants")]
    for index, (name, count) in enumerate((("Fern", "3"), ("Moss", "12"))):
        y = index * 40
        nodes += [
            node(f"elem_{index}0", "AXRow", (0, y, 500, 40), "row", role_description="row"),
            node(f"elem_{index}1", "AXStaticText", (10, y + 10, 200, 20), name),
            node(f"elem_{index}2", "AXStaticText", (400, y + 10, 40, 20), count),
        ]
    (panel,) = macos_scroll.panels(nodes, window)
    assert [row.text for row in macos_scroll.list_rows(panel, nodes)] == ["Fern 3", "Moss 12"]


def test_mcp_and_cli_share_the_engine_method(tmp_path) -> None:
    from typer.testing import CliRunner

    from android_ui_analyser.cli import app

    mac = ChatMac(rows=5)
    eng = engine(tmp_path, mac)
    messages = next(el for el in eng.analyze().elements if el.text == "Messages")
    assert _dispatch(eng, "read_list", {"id": messages.handle})["count"] == 5
    with pytest.raises(UsageError):
        _dispatch(eng, "read_list", {"id": "  "})
    assert "without repeats" in CliRunner().invoke(app, ["read-list", "--help"]).output


def test_the_core_reads_lists_through_the_platform_only() -> None:
    class Runtime(_NeutralRuntime):
        def __init__(self) -> None:
            self.pages = [rows("c", "d"), rows("a", "b", "c")]

        def dump_hierarchy(self, compressed: bool = False) -> str:
            return ""

        def list_rows(self, box):
            assert box == (0, 0, 300, 600)
            return self.pages.pop(0)

        def scroll_container(self, box, direction, *, percent=70):
            return ScrollStep(True, 400, "scroll-offset", box)

    class Adapter(_NeutralAdapter):
        capabilities = frozenset({"ui.tree", "ui.input", "ui.scroll_container", "ui.list_rows"})

        def normalize_tree(self, raw_tree, screen_size, **kwargs):
            listed = Element(id=1, type="List", bounds=(0, 0, 300, 600), center=(1, 1), scrollable=True)
            return NormalizedTree([listed])

    config = make_config(memory={"enabled": False}, capture={"enabled": False})
    result = Engine(config, device=Runtime(), platform=Adapter(config)).read_list(pages=1)
    assert [row["text"] for row in result["rows"]] == ["a", "b", "c", "d"]


def test_android_says_it_cannot(tmp_path) -> None:
    eng = Engine(make_config(memory={"enabled": False}), device=FakeDevice(hierarchy_xml="<hierarchy/>"))
    with pytest.raises(UnsupportedPlatformCapabilityError, match="ui.list_rows"):
        eng.read_list()


def test_a_list_must_be_there(tmp_path) -> None:
    mac = ChatMac()
    nodes = mac.nodes
    mac.nodes = lambda: [n for n in nodes() if n["ax_role"] != "AXList"]  # type: ignore[method-assign]
    with pytest.raises(UsageError, match="no list"):
        engine(tmp_path, mac).read_list()
    with pytest.raises(UsageError, match="page-up"):
        engine(tmp_path, ChatMac()).read_list("left")
