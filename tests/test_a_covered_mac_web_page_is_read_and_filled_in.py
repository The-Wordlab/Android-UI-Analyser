"""A web page behind other windows reports late, takes no keys, and still takes a value."""

from __future__ import annotations

import time
from typing import Any

import pytest

from android_ui_analyser.errors import DeviceError, InterruptedInputError, UsageError
from android_ui_analyser.platforms.macos_page import scroll_page
from android_ui_analyser.platforms.macos_reader import WindowReader
from android_ui_analyser.platforms.macos_typing import Typist, _date_keys, _when
from test_macos_direct import PID, FakeHost, Node, _elements, engine, host, runtime  # noqa: F401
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


def _steps(host: FakeHost, control: Node, size: float) -> list[str]:  # noqa: F811
    """A control that moves one step at a time and is seen to move only when asked."""
    asked: list[str] = []
    state = {"now": control.values["AXValue"]}

    def perform(node: Node, action: str) -> int:
        asked.append(action)
        low, high = control.values["AXMinValue"], control.values["AXMaxValue"]
        state["now"] = min(high, max(low, state["now"] + (size if action == "AXIncrement" else -size)))
        host.late.append(lambda now=state["now"]: control.values.update(AXValue=now))
        return 0

    host.perform = perform  # type: ignore[method-assign]
    return asked


def test_a_covered_slider_walks_to_its_number(page: Node, host: FakeHost) -> None:  # noqa: F811
    from android_ui_analyser.platforms.macos_page import set_number

    _refuses(host)
    speed = Node("AXSlider", box=(20, 60, 90, 20), AXValue=3.0, AXMinValue=0.0, AXMaxValue=10.0, AXParent=page)
    asked = _steps(host, speed, 1.0)
    assert set_number(host, PID, speed, 7.0) == 7.0 and asked == ["AXIncrement"] * 4
    assert set_number(host, PID, speed, 2.0) == 2.0 and asked[4:] == ["AXDecrement"] * 5
    assert set_number(host, PID, speed, 2.0) == 2.0 and len(asked) == 9  # already there
    _steps(host, speed, 4.0)
    assert set_number(host, PID, speed, 5.0) == 6.0  # the nearest stop, and it says so


def test_a_number_box_of_a_page_gets_text_because_a_number_empties_it(page, host) -> None:  # noqa: F811
    from android_ui_analyser.platforms.macos_page import set_number

    crew = Node("AXIncrementor", box=(20, 60, 30, 20), AXValue=2.0, AXMinValue=0.0, AXMaxValue=9.0, AXParent=page)
    plain = host.set

    def put(node: Node, name: str, value: Any) -> None:
        taken = float(value) if isinstance(value, str) else ""
        host.late.append(lambda: plain(node, name, taken))

    host.set = put
    asked = _steps(host, crew, 1.0)
    assert set_number(host, PID, crew, 5.0) == 5.0 and asked == []


def test_a_list_the_page_drew_itself_opens_when_it_is_tapped(page, board, host, runtime, tmp_path, mac) -> None:  # noqa: F811
    port = Node("AXComboBox", box=(20, 60, 90, 20), AXTitle="Port", AXValue="Choose", AXEnabled=True,
                actions=("AXPress",), AXParent=page)
    page.kids.append(port)
    found = next(el for el in _elements(runtime, tmp_path, mac) if el.content_desc == "Port")
    runtime.click_element(found, *found.center)
    assert port.presses == 1
    port.values["AXParent"] = host.window  # an app's own combo box only gets the cursor
    runtime.dump_hierarchy()
    runtime.click_element(found, *found.center)
    assert port.presses == 1


def _date_field(page: Node, host: FakeHost, board: Keyboard, tops: dict[str, float], shape: str) -> Node:  # noqa: F811
    """A date field as Chromium builds it: parts in a group, and one value made of all of them."""
    parts = {
        name: Node("AXIncrementor", box=(20 + 30 * i, 62, 20, 16), AXDescription=f"{name} Leaves on", AXValue=0.0,
                   AXMaxValue=top, AXEnabled=True)
        for i, (name, top) in enumerate(tops.items())
    }
    middle = Node("AXGroup", *parts.values(), box=(20, 61, 100, 18), AXParent=page)
    field = Node("AXDateField", Node("AXGroup", middle, box=(20, 61, 100, 18)), box=(20, 60, 100, 20),
                 AXDescription="Leaves on", AXValue="", AXEnabled=True, AXParent=page)
    page.kids.append(field)

    def post(pid: int, event: dict[str, Any]) -> None:
        if event["down"] and not board.deaf:
            assert host.front() == PID
            board.keys.append(event["text"])
            part = host.focused.values
            part["AXValue"] = part["AXValue"] * 10 + int(event["text"])
            if all(each.values["AXValue"] for each in parts.values()):
                field.values["AXValue"] = shape.format(**{n: int(e.values["AXValue"]) for n, e in parts.items()})

    board.post = post  # type: ignore[method-assign]
    return field


@pytest.mark.parametrize("order", [("d", "m", "y"), ("m", "d", "y"), ("y", "m", "d")])
def test_a_date_is_typed_part_by_part_in_the_order_of_the_page(  # noqa: PLR0913
    page, board, host, runtime, tmp_path, mac, monkeypatch, order,  # noqa: F811
) -> None:
    tops = {"d": 31.0, "m": 12.0, "y": 275760.0}
    field = _date_field(page, host, board, {name: tops[name] for name in order}, "{y:04d}-{m:02d}-{d:02d}")
    monkeypatch.setattr(Typist, "_poster", lambda self: board.post)
    before = host.front()
    seen = next(el for el in _elements(runtime, tmp_path, mac) if el.type == "DateField")
    assert seen.content_desc == "Leaves on"
    runtime.input_text(*seen.center, "2027-03-04")
    assert field.values["AXValue"] == "2027-03-04" and host.front() == before
    typed = len(board.keys)
    runtime.dump_hierarchy()
    runtime.input_text(*seen.center, "2027-03-04")  # it is there already
    assert len(board.keys) == typed
    for wrong in ("tomorrow", "09:45", "2027-03", "2027-02-31", "2027-13-01"):
        runtime.dump_hierarchy()
        with pytest.raises(UsageError, match="Nothing was typed"):
            runtime.input_text(*seen.center, wrong)
    board.deaf = True
    runtime.dump_hierarchy()
    with pytest.raises(InterruptedInputError):
        runtime.input_text(*seen.center, "2028-01-02")
    assert len(board.keys) == typed and host.front() == before


def test_the_parts_of_a_date_or_time_are_told_apart() -> None:
    day, month, year, hour, minute = 31.0, 12.0, 275760.0, 23.0, 59.0
    both = _when("2027-03-04T09:45")
    assert both == _when("2027-03-04 9:45:00") and both is not None
    assert _date_keys([month, day, year, hour, minute], both) == ["03", "04", "2027", "09", "45"]
    evening = _when("21:05")
    assert evening is not None and _date_keys([12.0, minute, 2.0], evening) == ["09", "05", "p"]
    midnight = _when("00:00")
    assert midnight is not None and _date_keys([hour, minute], midnight) == ["00", "00"]
    assert _date_keys([12.0, minute, 2.0], midnight) == ["12", "00", "a"]
    assert _date_keys([11.0, minute, 2.0], midnight) == ["00", "00", "a"]
    assert _date_keys([day, month, year], both) is None  # the time would be lost
    whole_day = _when("2027-03-04T00:00")
    assert whole_day is not None and _date_keys([day, month, year], whole_day) is None
    assert _when("2027-3") == (2027, 3, None, None, None, None)
    assert _when("") is None and _when("4 March") is None and _when("2027-03-0409:45") is None


def test_a_number_goes_into_the_number_box_that_was_named(page, board, host, runtime, tmp_path, mac) -> None:  # noqa: F811
    crew = Node("AXIncrementor", box=(20, 60, 30, 20), AXDescription="Crew", AXValue=2.0, AXMinValue=0.0,
                AXMaxValue=900.0, AXEnabled=True, AXParent=page)
    page.kids.append(crew)
    plain = host.set
    host.set = lambda node, name, value: plain(node, name, float(value) if name == "AXValue" else value)
    seen = next(el for el in _elements(runtime, tmp_path, mac) if el.type == "Incrementor")
    runtime.input_text(*seen.center, "5")
    assert crew.values["AXValue"] == 5.0 and board.keys == []
    for wrong in ("many", "901", "nan"):
        runtime.dump_hierarchy()
        with pytest.raises(UsageError):
            runtime.input_text(*seen.center, wrong)
    host.set = lambda node, name, value: None
    runtime.dump_hierarchy()
    with pytest.raises(DeviceError, match="stands at 5"):  # close is not good enough for a number box
        runtime.input_text(*seen.center, "6")


def test_a_date_and_a_number_box_count_as_fields_when_text_is_typed_into_them() -> None:
    from types import SimpleNamespace

    from android_ui_analyser.engine_support import is_field
    from android_ui_analyser.screen_text import _kind

    kinds = [_kind({"type": name, "clickable": True}) for name in ("DateField", "TimeField", "Incrementor")]
    assert kinds == ["date", "time", "number"]
    known = {name: is_field(SimpleNamespace(type=name)) for name in ("DateField", "TimeField", "Incrementor", "Slider")}
    assert known == {"DateField": True, "TimeField": True, "Incrementor": True, "Slider": False}


@pytest.mark.parametrize("value,words", [
    (0.20000000298023224, "0.2"), (7.0, "7"), (0.5, "0.5"), (0.1, "0.1"), (1234567.891, "1234567.891"), (-2.5, "-2.5"),
])
def test_a_number_is_read_the_way_the_page_wrote_it(value: float, words: str) -> None:
    from android_ui_analyser.platforms.macos_reader import _words

    assert _words(value) == words


def test_a_real_second_window_never_gets_that_escape(page, board, host) -> None:  # noqa: F811
    host.focused = Node("AXTextField", AXWindow=host.other)
    typist = Typist(host)
    assert typist.press(PID, host.window, "escape", bars=True) is False  # a normal window, not a bar
    host.focused = Node("AXTextField", AXWindow=Node("AXWindow", AXSubrole="AXUnknown"))
    assert typist.press(PID, host.window, "escape") is False
    host.main[PID] = host.other  # a bar, but over another window
    assert typist.press(PID, host.window, "escape", bars=True) is False and board.keys == []


@pytest.mark.parametrize("key", ["escape", "return"])
def test_a_covered_browser_that_lost_its_cursor_still_takes_escape(page, board, host, runtime, key) -> None:  # noqa: F811
    bar = Node("AXWindow", AXSubrole="AXUnknown", AXTitle="Find in page")
    find_bar = Node("AXTextField", box=(200, 10, 90, 20), AXParent=bar, AXWindow=bar)
    host.focused, host.pages[PID] = None, (200.0, 170.0)
    plain, before = host.activate, host.front()

    def activate(pid: int) -> None:
        plain(pid)
        host.focused = find_bar if pid == PID else None

    host.activate = activate  # type: ignore[method-assign]
    took = runtime._press_in_page((Typist(host), PID, host.window), key)
    assert took is (key == "escape") and bool(board.keys) is took and host.front() == before
    assert bool(host.log) is took  # Return could send something, so it does not even come forward


@pytest.mark.parametrize("value", [149.99, 100.1, 123456789.0])
def test_a_number_box_that_reports_32_bits_is_right_and_stays_right(page, host, value) -> None:  # noqa: F811
    from android_ui_analyser.platforms.macos_page import set_number
    from android_ui_analyser.platforms.macos_reader import single

    price = Node("AXIncrementor", box=(20, 60, 30, 20), AXValue=2.0, AXMinValue=0.0, AXMaxValue=1e9, AXParent=page)
    asked = _steps(host, price, 1.0)
    plain, written = host.set, []

    def put(node: Node, name: str, text: Any) -> None:
        written.append(text)
        host.late.append(lambda: plain(node, name, single(float(text))))

    host.set = put
    for _ in range(2):  # the second time it is there already
        assert set_number(host, PID, price, value) == single(value)
    assert asked == [] and [float(text) for text in written] == [value, value]


def test_a_slider_that_lags_gets_no_second_burst(page, host) -> None:  # noqa: F811
    from android_ui_analyser.platforms.macos_page import set_number

    speed = Node("AXSlider", box=(20, 60, 90, 20), AXValue=0.0, AXMinValue=0.0, AXMaxValue=100.0, AXParent=page)
    asked: list[str] = []

    def perform(node: Node, action: str) -> int:
        asked.append(action)
        if len(asked) == 1:
            host.late.append(lambda: node.values.update(AXValue=1.0))
        return 0  # the rest is taken and not shown yet

    host.perform = perform
    with pytest.raises(InterruptedInputError):
        set_number(host, PID, speed, 50.0)
    assert len(asked) == 50


def test_two_number_boxes_with_one_value_are_told_apart_by_name(page, engine, host) -> None:  # noqa: F811
    from android_ui_analyser.identity import stable_key

    boxes = [
        Node("AXIncrementor", box=(20, 60 + 40 * at, 60, 20), AXTitle=name, AXValue=2.0, AXMinValue=0.0,
             AXMaxValue=1e9, AXEnabled=True, AXParent=page)
        for at, name in enumerate(("Price", "Count"))
    ]
    page.kids.extend(boxes)
    plain = host.set
    host.set = lambda node, name, value: plain(node, name, float(value) if name == "AXValue" else value)

    def seen() -> dict[str, Any]:
        return {str(el.text): el for el in engine.analyze().elements if el.type == "Incrementor"}

    first = seen()
    assert first["Price"].id_reusable is not False and first["Price"].handle != first["Count"].handle
    done = engine.do_steps(["type 149.99 into Price", "type 7 into Count"])
    assert done.ok and [box.values["AXValue"] for box in boxes] == [149.99, 7.0], done.detail
    after = seen()
    for name in ("Price", "Count"):  # a new value is still the same control
        assert after[name].handle == first[name].handle and stable_key(after[name]) == stable_key(first[name])


def test_a_page_that_allows_only_some_days_still_gets_a_certain_date() -> None:
    early, year = _when("2027-03-04"), 2027.0
    assert _date_keys([6.0, 31.0, year], early) == ["03", "04", "2027"]  # months up to June
    assert _date_keys([20.0, 12.0, year], early) == ["04", "03", "2027"]  # days up to the 20th
    assert _date_keys([4.0, 3.0, year], early) == ["04", "03", "2027"]  # 4 fits only the day
    for unclear in ([12.0, 6.0, year], [6.0, 12.0, year]):
        assert _date_keys(unclear, early) is None  # either could be the month, so nothing is typed
    assert _date_keys([12.0, 6.0, year], _when("2027-03-03")) == ["03", "03", "2027"]  # the same both ways
    both = _when("2027-03-04T21:05")
    assert _date_keys([12.0, 31.0, 275760.0, 12.0, 59.0, 2.0], both) == ["03", "04", "2027", "09", "05", "p"]
    assert _date_keys([2.0, 12.0, 59.0], _when("21:05:00")) == ["p", "09", "05"]  # some languages put it first
    assert _date_keys([23.0, 59.0, 59.0], _when("21:05:07")) == ["21", "05", "07"]
    assert _date_keys([18.0, 59.0], _when("09:45")) == ["09", "45"]  # opening hours
    assert _date_keys([23.0, 59.0], _when("21:05:07")) is None  # the seconds would be lost


def _rich(host: FakeHost, board: Keyboard, *, sends: bool = False) -> list[str]:  # noqa: F811
    """A rich text box: it shows a value it was given, and only keys tell its page. Returns what the page knows."""
    box, told, plain, post = host.email, [], host.set, board.post
    box.values.update(AXRole="AXTextArea", AXValue="")

    def parts() -> None:
        value = box.values["AXValue"]
        box.kids[:] = [Node("AXStaticText", AXValue=value)] if value.strip("\n") else []

    def put(node: Node, name: str, value: Any) -> None:
        if name == "AXSelectedTextRange" and sum(value) > len(box.values["AXValue"].replace("\n", "")):
            return  # The breaks between paragraphs are no places to a browser.
        plain(node, name, value)
        parts()

    def key(pid: int, event: dict[str, Any]) -> None:
        shift, event["flags"] = event["flags"], 0
        if "text" in event and box.values["AXValue"] == "\n":
            box.values.update(AXValue="", AXSelectedTextRange=(0, 0))
        if event["down"] and event["code"] == 0 and "text" not in event:
            assert shift == 9, "without Command this is a letter"
            text = box.values["AXValue"]
            box.values.update(AXSelectedTextRange=(0, len(text)), AXSelectedText=text.replace("\n", ""))
            return
        post(pid, event)
        if event["down"] and event["code"] == 36:
            assert shift == 7, "Return alone sends"
            text = "" if sends else box.values["AXValue"] + "\n"
            box.values.update(AXValue=text, AXSelectedTextRange=(len(text), 0))
        elif event["down"] and event["code"] == 51:
            box.values["AXValue"] = "\n"
        parts()
        if event["down"]:
            told.append(box.values["AXValue"])

    host._quartz.kCGEventFlagMaskShift, host._quartz.kCGEventFlagMaskCommand = 7, 9
    host.set, board.post = put, key  # type: ignore[method-assign]
    return told


def test_the_page_of_a_rich_text_box_is_told_what_was_typed(page, board, host) -> None:  # noqa: F811
    told, front = _rich(host, board), host.front()
    typist = Typist(host)
    # Empty it looks like a plain field, then it is known, and the same words again are typed too.
    for text in ("Calm sea today", "Wind later", "Wind later", "one\ntwo", "a\n\nb"):
        told.clear()
        assert typist.type(PID, host.window, text, clear=True) is True
        assert told[-1] == host.email.values["AXValue"] == text
    assert typist.type(PID, host.window, " more", clear=False) is True and told[-1] == "a\n\nb more"
    assert host.front() == front


def test_text_that_cannot_be_selected_is_not_typed_over(page, board, host, monkeypatch) -> None:  # noqa: F811
    _rich(host, board)
    host.set(host.email, "AXValue", "one\ntwo")
    monkeypatch.setattr(Typist, "_held", lambda *_: None)
    with pytest.raises(DeviceError, match="Nothing was typed"):
        Typist(host).type(PID, host.window, "Calm", clear=True)
    assert board.keys == [] and host.email.values["AXValue"] == "one\ntwo"


def test_an_emptied_rich_text_box_still_shows_one_line_and_is_empty(page, board, host) -> None:  # noqa: F811
    told = _rich(host, board)
    typist = Typist(host)
    assert typist.type(PID, host.window, "Calm", clear=True) is True
    for _ in range(2):  # and emptying it once more is no failure
        assert typist.clear(PID, host.window) is True and told[-1] == "\n"
    assert typist.type(PID, host.window, "Wind", clear=True) is True and told[-1] == "Wind"


def test_an_invisible_mark_in_an_empty_box_is_not_text(page, board, host) -> None:  # noqa: F811
    told, typist = _rich(host, board), Typist(host)
    host.set(host.email, "AXValue", "\ufeff\n")
    assert typist.clear(PID, host.window) is True and 51 not in board.keys
    assert typist.type(PID, host.window, "Calm", clear=True) is True and "Calm" in told[-1]
    host.set(host.email, "AXValue", "می\u200cروم")  # the mark inside a Persian word is text
    assert typist.clear(PID, host.window) is True and told[-1] == "\n"


def test_a_hint_inside_the_box_is_never_selected_and_counts_as_empty(page, board, host) -> None:  # noqa: F811
    box, typist = host.email, Typist(host)
    box.values.update(AXRole="AXTextArea", AXValue="Write here\n\ufeff\n", AXSelectedTextRange=(0, 0))
    hint, mark = Node("AXStaticText", AXValue="Write here", fixed=("AXValue",)), Node("AXStaticText", AXValue="\ufeff")
    box.kids[:] = [Node("AXGroup", hint, mark)]
    assert typist.clear(PID, host.window) is True and board.keys == []
    chosen, post = [], board.post
    typist._select = lambda field, wanted: chosen.append(wanted) or True  # type: ignore[method-assign]

    def key(pid: int, event: dict[str, Any]) -> None:
        if event["down"]:
            box.values.update(AXValue="", AXSelectedTextRange=(0, 0))  # the first letter takes the hint away
            box.kids[:] = [Node("AXStaticText", AXValue=event["text"])]
        post(pid, event)

    board.post = key  # type: ignore[method-assign]
    assert typist.type(PID, host.window, "Calm", clear=True) is True
    assert box.values["AXValue"] == "Calm" and chosen == []
    for kids in ([hint], [hint, Node("AXLink"), mark], [hint, Node("AXStaticText", AXValue="more")]):
        box.kids[:] = [Node("AXGroup", *kids)]
        assert typist._hint_only(box) is False
    # The same shape with text that somebody wrote.
    box.kids[:] = [Node("AXGroup", Node("AXStaticText", AXValue="Write here"), mark)]
    assert typist._hint_only(box) is False


def test_a_box_that_fills_a_clickable_frame_gets_the_cursor(page, board, host, runtime) -> None:  # noqa: F811
    box = host.email
    frame = Node("AXGroup", box, box=box.box, actions=("AXPress",), AXEnabled=True, AXTitle="frame", AXParent=page)
    page.kids[:], box.values["AXParent"], host.focused = [frame], frame, None
    x, y, width, height = box.box
    runtime.input_text(int(x + width / 2), int(y + height / 2), "Calm", clear=True)
    assert host.focused is box and frame.presses == 0 and box.values["AXValue"] == "Calm"


@pytest.mark.parametrize("reach", ["", "Write here"])
def test_a_hint_the_page_only_draws_counts_as_empty(page, board, host, reach) -> None:  # noqa: F811
    """Some editors draw the hint with a style rule. The Mac reports it as text, but nobody can select it."""
    told, typist, box = _rich(host, board), Typist(host), host.email
    put, key, hint = host.set, board.post, "Write here\n"

    def draw() -> None:
        box.values.update(AXValue=hint, AXSelectedTextRange=(0, 0), AXSelectedText="")
        box.kids[:] = [Node("AXStaticText", AXValue="Write here")]

    def choose(node: Node, name: str, value: Any) -> None:
        if name == "AXSelectedTextRange" and box.values["AXValue"] == hint:
            box.values["AXSelectedText"] = ""
        else:
            put(node, name, value)

    def press(pid: int, event: dict[str, Any]) -> None:
        drawn, letters = box.values["AXValue"] == hint, "text" in event
        if drawn and letters and event["down"]:
            box.values.update(AXValue="", AXSelectedTextRange=(0, 0))
        elif drawn and not letters:
            if event["down"] and event["code"] == 0:
                box.values["AXSelectedText"] = reach  # one editor says it is selected, another one does not
            return
        key(pid, event)
        if box.values["AXValue"] == "\n":
            draw()

    host.set, board.post = choose, press  # type: ignore[method-assign]
    draw()
    began = time.monotonic()
    assert typist.clear(PID, host.window) is True and told == []
    assert time.monotonic() - began < 2.5, "the browser is in front all this time"
    for _ in range(2):
        assert typist.type(PID, host.window, "Calm", clear=True) is True and told[-1] == "Calm"
    assert typist.clear(PID, host.window) is True and box.values["AXValue"] == hint


def test_old_text_that_stays_beside_the_new_one_is_reported(page, board, host, monkeypatch) -> None:  # noqa: F811
    _rich(host, board)
    monkeypatch.setattr(Typist, "_select_all", lambda *_: "hint")  # it looked like a hint and was none
    for place in (4, 2, 0):
        host.set(host.email, "AXValue", "Wind")
        host.set(host.email, "AXSelectedTextRange", (place, 0))
        with pytest.raises(InterruptedInputError, match="old text is still there"):
            Typist(host).type(PID, host.window, "Calm", clear=True)


def test_text_that_stays_after_clearing_is_not_called_a_hint(page, board, host) -> None:  # noqa: F811
    _rich(host, board)
    host.set(host.email, "AXValue", "one\ntwo")
    key = board.post
    board.post = lambda pid, event: None if event["code"] == 51 else key(pid, event)  # type: ignore[method-assign]
    with pytest.raises(InterruptedInputError, match="still shows text"):
        Typist(host).clear(PID, host.window)


def test_a_chat_that_sends_at_a_line_break_does_not_get_the_rest(page, board, host) -> None:  # noqa: F811
    _rich(host, board, sends=True)
    with pytest.raises(InterruptedInputError, match="went away"):
        Typist(host).type(PID, host.window, "one\ntwo", clear=True)
    assert "two" not in board.keys


def test_text_the_page_does_not_know_of_is_never_called_typed(page, board, host, monkeypatch) -> None:  # noqa: F811
    _rich(host, board)

    def busy(*_: Any) -> Any:
        raise DeviceError("The user is busy.", code="macos_user_busy")

    monkeypatch.setattr(host, "in_front", busy)
    with pytest.raises(InterruptedInputError, match="does not know"):
        Typist(host).type(PID, host.window, "Calm", clear=True)
    assert board.keys == []


def test_typing_never_presses_a_link_in_the_middle_of_the_box(page, board, host, runtime, tmp_path, mac) -> None:  # noqa: F811
    x, y, width, height = host.email.box
    link = Node("AXLink", box=(x + width / 2 - 20, y + 4, 40, height - 8), actions=("AXPress",), AXEnabled=True,
                AXTitle="our site", AXParent=host.email)
    page.kids.append(link)
    host.focused = None
    middle = (int(x + width / 2), int(y + height / 2))
    runtime.input_text(*middle, "Calm", clear=True)
    assert host.focused is host.email and link.presses == 0 and host.email.values["AXValue"] == "Calm"
    runtime.click(*middle)
    runtime.clear_text()
    assert link.presses == 0 and host.email.values["AXValue"] == ""
    runtime.click(middle[0] - 10, middle[1])  # a tap beside the middle still means the link
    assert link.presses == 1


def _after(board: Keyboard, wanted: Any, act: Any) -> None:  # noqa: F811
    """Let something happen right after one key has arrived."""
    post = board.post

    def key(pid: int, event: dict[str, Any]) -> None:
        post(pid, event)
        if event["down"] and wanted in (event.get("text"), event["code"] if "text" not in event else None):
            act()

    board.post = key  # type: ignore[method-assign]


def test_the_next_line_never_follows_the_cursor_into_another_field(page, board, host) -> None:  # noqa: F811
    for moment in ("one", 36):
        host.focused = host.email
        _rich(host, board)
        host.set(host.email, "AXValue", "old")
        board.keys.clear()
        _after(board, moment, lambda: setattr(host, "focused", host.go))
        with pytest.raises(InterruptedInputError, match="cursor left"):
            Typist(host).type(PID, host.window, "one\ntwo", clear=True)
        assert "two" not in board.keys
        board.__dict__.pop("post")


def test_a_user_who_types_in_the_same_browser_is_waited_for(page, board, host, runtime) -> None:  # noqa: F811
    _rich(host, board)
    host.set(host.email, "AXValue", "their own words")
    host.front_pid, host.idle = PID, 0.0
    with pytest.raises(DeviceError) as caught:
        Typist(host).type(PID, host.window, "Calm", clear=True)
    assert caught.value.code == "macos_user_busy"
    with pytest.raises(DeviceError) as caught:
        runtime.clear_text()
    assert caught.value.code == "macos_user_busy"
    assert board.keys == [] and host.email.values["AXValue"] == "their own words"


@pytest.mark.parametrize("first", ["\U0001f44d", "---"])
def test_a_line_without_letters_that_was_sent_is_noticed(page, board, host, first) -> None:  # noqa: F811
    _rich(host, board, sends=True)
    host.set(host.email, "AXValue", "old")
    with pytest.raises(InterruptedInputError, match="went away"):
        Typist(host).type(PID, host.window, f"{first}\ntwo", clear=True)
    assert "two" not in board.keys


def test_a_line_break_the_page_swallows_is_reported(page, board, host) -> None:  # noqa: F811
    _rich(host, board)
    host.set(host.email, "AXValue", "old")
    key = board.post
    board.post = lambda pid, event: None if event["code"] == 36 else key(pid, event)  # type: ignore[method-assign]
    with pytest.raises(InterruptedInputError, match="line breaks did not"):
        Typist(host).type(PID, host.window, "one\ntwo", clear=True)


def test_a_field_that_takes_no_cursor_gets_no_click_in_its_middle(page, board, host, runtime) -> None:  # noqa: F811
    x, y, width, height = host.email.box
    link = Node("AXLink", box=(x + width / 2 - 20, y + 4, 40, height - 8), actions=("AXPress",), AXEnabled=True,
                AXTitle="our site", AXParent=host.email)
    page.kids.append(link)
    put, middle = host.set, (int(x + width / 2), int(y + height / 2))
    host.set = lambda node, name, value: None if name == "AXFocused" else put(node, name, value)
    with pytest.raises(DeviceError, match="did not take the cursor"):
        runtime.click(*middle)
    host.set = put
    link.values["AXParent"] = page  # the same place, but it lies over the field, as in a dialog
    runtime.click(*middle)
    assert link.presses == 1


def test_a_covered_page_that_reports_its_cursor_late_is_asked_for_it(page, board, host, runtime, mac) -> None:  # noqa: F811
    # Measured on 2026-12-28: twelve seconds behind other windows, and every tap was called missed.
    host.focused, host.email.values["AXFocused"] = None, False
    runtime._observe()
    plain, asked = host.set, []

    def put(node: Node, name: str, value: Any) -> None:
        if node is host.email and name == "AXFocused":
            asked.append(value)
            host.late.append(lambda: plain(node, name, value))
        else:
            plain(node, name, value)

    host.set = put
    x, y, width, height = host.email.box
    runtime.click_field(int(x + width / 2), int(y + height / 2))
    assert host.email.values["AXFocused"] is True and asked == [True]
    assert not mac.argv_of("peekaboo", "click")  # no second way was needed
