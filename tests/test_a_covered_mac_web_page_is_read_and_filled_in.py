"""A web page behind other windows reports late, takes no keys, and still takes a value."""

from __future__ import annotations

from typing import Any

import pytest

from android_ui_analyser.errors import DeviceError, InterruptedInputError, UsageError
from android_ui_analyser.platforms.macos_page import scroll_page
from android_ui_analyser.platforms.macos_reader import WindowReader
from android_ui_analyser.platforms.macos_typing import Typist
from test_macos_direct import PID, FakeHost, Node, host, runtime  # noqa: F401
from test_macos_platform import mac  # noqa: F401
from test_macos_typing import Keyboard, board  # noqa: F401


@pytest.fixture
def page(board: Keyboard, host: FakeHost, monkeypatch: pytest.MonkeyPatch) -> Node:  # noqa: F811
    from android_ui_analyser.platforms import macos_page

    monkeypatch.setattr(macos_page, "until", lambda check, seconds: check() or check())
    monkeypatch.setattr(macos_page.time, "sleep", lambda seconds: None)
    web = Node("AXWebArea", host.email, box=(0, 40, 400, 260), AXTitle="Paper boats", AXParent=host.window)
    host.email.values["AXParent"] = web
    host.window.kids[:] = [web]
    return web


def _late(host: FakeHost) -> None:  # noqa: F811
    """From here on the page shows a new value only when it is asked something."""
    plain = host.set

    def put(node: Node, name: str, value: Any) -> None:
        if name == "AXValue":
            host.late.append(lambda: node.values.update(AXValue=value))
        else:
            plain(node, name, value)

    host.set = put  # type: ignore[method-assign]


def test_a_change_the_page_has_not_reported_yet_is_read_at_once(page: Node, host: FakeHost) -> None:  # noqa: F811
    word = Node("AXStaticText", box=(20, 200, 90, 20), AXValue="Waiting")
    page.kids.append(word)
    for value in ("Done", "Done again"):  # the first read of an app, and a later one
        host.late.append(lambda value=value: word.values.update(AXValue=value))
        read = WindowReader(host).read(PID, host.window)
        assert value in [node["value"] for node in read.nodes]
        assert len(read.nodes) == len(read.refs) == len({node["id"] for node in read.nodes})
    assert host.pages[PID] == (200.0, 170.0)


def test_text_reaches_a_page_without_a_key_or_the_front(page: Node, board: Keyboard, host: FakeHost) -> None:  # noqa: F811
    _late(host)
    for text in ("سلام Ada", "a longer line with سلام inside it", "two\nlines"):
        if "\n" in text:
            host.email.values["AXRole"] = "AXTextArea"
        assert Typist(host).type(PID, host.window, text, clear=True) is True
        assert host.email.values["AXValue"] == text
    assert board.keys == [] and host.log == []


def _refuses(host: FakeHost) -> None:  # noqa: F811
    plain = host.set
    host.set = lambda node, name, value: None if name == "AXValue" else plain(node, name, value)  # type: ignore


def test_a_message_box_that_takes_no_value_gets_keys_in_front_for_a_moment(page, board, host) -> None:  # noqa: F811
    _refuses(host)
    before = host.front()
    assert Typist(host).type(PID, host.window, "Hello", clear=True) is True
    assert host.email.values["AXValue"] == "Hello" and board.keys == ["Hello"] and host.front() == before


def test_a_page_that_took_nothing_is_never_called_typed(page, board, host) -> None:  # noqa: F811
    _refuses(host)
    board.deaf = True
    with pytest.raises((DeviceError, InterruptedInputError, UsageError)):
        Typist(host).type(PID, host.window, "Hello", clear=False)
    assert host.email.values["AXValue"] == "a@b.test"


def test_a_covered_page_scrolls_by_asking_a_far_part_to_show_itself(page: Node, host: FakeHost) -> None:  # noqa: F811
    lines = [Node("AXStaticText", box=(20, 60 + 40 * i, 90, 20), AXValue=f"line {i}") for i in range(20)]
    page.kids[:] = lines
    plain = host.perform

    def perform(node: Node, action: str) -> int:
        if action != "AXScrollToVisible":
            return plain(node, action)
        y, down = node.box[1], 0
        if y + 20 > 300:
            down = y + 20 - 300
        elif y < 40:
            down = y - 40
        for line in lines:
            place = (20, line.box[1] - down, 90, 20)
            host.late.append(lambda line=line, place=place: setattr(line, "box", place))
        return 0

    host.perform = perform  # type: ignore[method-assign]
    turns = 0
    while scroll_page(host, PID, host.window, later=True):
        turns += 1
        assert turns < 12
    assert lines[-1].box[1] < 300 and 2 <= turns <= 8
    assert scroll_page(host, PID, host.window, later=True) is False
    while scroll_page(host, PID, host.window, later=False):
        turns += 1
        assert turns < 24
    assert lines[0].box[1] >= 40


def test_a_page_goes_on_from_a_part_where_nothing_is_in_view(page: Node, host: FakeHost) -> None:  # noqa: F811
    above = Node("AXHeading", box=(20, 40, 90, 1), AXTitle="Paper boats")
    below = Node("AXStaticText", box=(20, 299, 90, 1), AXValue="The very end")
    page.kids[:] = [above, below]
    shown: list[Node] = []

    def perform(node: Node, action: str) -> int:
        shown.append(node)
        host.late.append(lambda: setattr(node, "box", (20, 150, 90, 20)))
        return 0

    host.perform = perform  # type: ignore[method-assign]
    assert scroll_page(host, PID, host.window, later=True) is True and shown == [below]
    below.box = (20, 299, 90, 1)
    assert scroll_page(host, PID, host.window, later=False) is True and shown == [below, above]


def test_a_far_part_is_reached_in_one_jump_and_a_heading_wins(page: Node, host: FakeHost) -> None:  # noqa: F811
    from android_ui_analyser.platforms.macos_page import reveal, reveal_end

    tops = {"Skip": 40, "Sources": 60, "More Sources here": 900, "Sources, the part": 1500, "The very end": 2000}
    roles = ["AXLink", "AXLink", "AXStaticText", "AXHeading", "AXStaticText"]
    nodes = [Node(role, AXTitle=name) for role, name in zip(roles, tops, strict=True)]
    nodes[3].values["AXTitle"] = "Sources"
    page.kids[:] = nodes
    asked: list[int] = []

    def lay_out(offset: float) -> None:
        for node, top in zip(nodes, tops.values(), strict=True):
            y = top - offset
            node.box = (20, 40, 90, 1) if y < 40 else None if y > 280 else (20, y, 90, 20)  # far below: no place
        nodes[0].box = (20, nodes[0].box[1], 1, 1)  # a link nobody sees, as on many real pages

    def perform(node: Node, action: str) -> int:
        asked.append(nodes.index(node))
        top = list(tops.values())[asked[-1]]
        host.late.append(lambda: lay_out(max(0, min(top - 150, 1740))))
        return 0

    lay_out(0)
    host.perform = perform  # type: ignore[method-assign]
    assert reveal(host, PID, host.window, "sources", exact=False, ignore_case=True) and asked == [3]
    assert reveal_end(host, PID, host.window, later=True) is True and asked == [3, 4]
    assert reveal_end(host, PID, host.window, later=True) is False
    assert reveal_end(host, PID, host.window, later=False) is True and asked == [3, 4, 0]
    assert scroll_page(host, PID, host.window, later=False) is False  # only the hidden link is left
    assert reveal(host, PID, host.window, "Harbour", exact=False, ignore_case=True) is False


def test_a_header_that_stays_in_place_does_not_hide_the_way_up(page: Node, host: FakeHost) -> None:  # noqa: F811
    header = Node("AXLink", box=(20, 45, 90, 10), AXTitle="Home")
    lines = [Node("AXStaticText", box=(20, 60 + 40 * i - 400, 90, 20), AXValue=f"line {i}") for i in range(20)]
    page.kids[:] = [header, *lines]

    def perform(node: Node, action: str) -> int:
        y = node.box[1]
        down = y + 20 - 300 if y + 20 > 300 else y - 60 if y < 60 else 0
        for line in lines:
            place = (20, line.box[1] - down, 90, 20)
            host.late.append(lambda line=line, place=place: setattr(line, "box", place))
        return 0

    host.perform = perform  # type: ignore[method-assign]
    turns = 0
    while scroll_page(host, PID, host.window, later=False):
        turns += 1
        assert turns < 12
    assert lines[0].box[1] == 60 and turns


def test_text_that_arrives_late_is_not_typed_a_second_time(page, board, host, monkeypatch) -> None:  # noqa: F811
    from android_ui_analyser.platforms import macos_typing

    monkeypatch.setattr(macos_typing, "set_value", lambda *_: None)  # not shown within its second
    plain = host.activate

    def activate(pid: int) -> None:
        plain(pid)
        if pid == PID:
            host.email.values["AXValue"] = "a@b.test more"

    host.activate = activate  # type: ignore[method-assign]
    assert Typist(host).type(PID, host.window, " more", clear=False) is True
    assert board.keys == [] and host.email.values["AXValue"] == "a@b.test more"


def test_the_same_words_again_are_only_typed_when_the_field_shows_them(page, board, host) -> None:  # noqa: F811
    _refuses(host)
    host.email.values.update(AXValue="ha", AXSelectedTextRange=(2, 0))
    board.deaf = True
    with pytest.raises(InterruptedInputError):
        Typist(host).type(PID, host.window, "ha", clear=False)


def test_a_key_the_page_would_not_take_never_reports_success(page, board, host, runtime) -> None:  # noqa: F811
    link = Node("AXLink", box=(20, 60, 90, 20), AXTitle="Home", AXParent=page, AXWindow=host.window)
    host.focused = link
    hands = (Typist(host), PID, host.window)
    assert runtime._press_in_page(hands, "pagedown") is False and board.keys == [] and host.log == []


def test_the_users_own_window_of_the_same_browser_comes_back(host: FakeHost) -> None:  # noqa: F811
    host.front_pid, host.main[PID] = PID, host.other  # the user is in another window of this browser
    raised: list[Any] = []
    host.perform = lambda node, action: raised.append(node) or 0  # type: ignore[method-assign,func-returns-value]
    with host.in_front(PID, host.window) as front:
        assert front.ready and raised == [host.window]
    assert raised == [host.window, host.other] and host.main[PID] is host.other
    host.main[PID] = host.window
    with host.in_front(PID, host.window):  # already there, so nothing is given back
        pass
    assert raised[2:] == [host.window]


def test_a_list_that_keeps_only_near_rows_is_not_called_searched(page: Node, host: FakeHost) -> None:  # noqa: F811
    from android_ui_analyser.platforms.macos_page import reveal

    state = {"at": 0}

    def lay_out(at: int) -> None:
        state["at"] = at = max(0, min(at, 90))
        page.kids[:] = [
            Node("AXStaticText", AXValue=f"row {at + i}", box=(20, 60 + 40 * i, 90, 20) if i < 5 else (20, 299, 90, 1))
            for i in range(10)
        ]
        if at:
            page.kids.insert(0, Node("AXStaticText", AXValue=f"row {at - 1}", box=(20, 40, 90, 1)))

    def perform(node: Node, action: str) -> int:
        row = int(node.values["AXValue"].split()[1])
        host.late.append(lambda: lay_out(row - 4 if row > state["at"] else row))
        return 0

    lay_out(0)
    host.perform = perform  # type: ignore[method-assign]
    assert reveal(host, PID, host.window, "row 50", exact=True, ignore_case=False) is None
    assert state["at"] < 50  # back before the rows that the jump skipped
