"""A Mac list scrolls without the pointer, and only a list that moved is reported as moved.

Measured on 2026-12-24 in a chat app that draws its own widgets: Peekaboo refused every
background scroll, the list's frame was its whole content (5,500 points in a 1,084 point window)
and changed with each page, so even a scroll that worked could not be recognised.
"""

from __future__ import annotations

import sys
from typing import Any

import pytest

from android_ui_analyser.errors import DeviceError, InterruptedInputError
from android_ui_analyser.platforms import macos_events, macos_runtime, macos_scroll
from android_ui_analyser.platforms.geometry import DisplayGeometry
from fake_chat_mac import (
    FOCUS_ELSEWHERE,
    HEADER,
    LIST_LEFT,
    MAYBE_SENT,
    PID,
    STALE_FOCUS,
    WINDOW,
    WINDOW_ID,
    ChatMac,
    engine,
    node,
    runtime,
)

EDGES = (0.0, 30.0, 800.0, 630.0)


@pytest.fixture(autouse=True)
def a_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("shutil.which", lambda name: f"/fake/bin/{name}")
    monkeypatch.setattr(macos_runtime.time, "sleep", lambda _s: None)


def words(result: Any) -> dict[str, str]:
    return dict(part.split("=", 1) for part in result.detail.split()[1:])


def test_a_refused_scroll_falls_through_to_a_wheel_gesture_for_that_window(tmp_path) -> None:
    mac = ChatMac()
    result = engine(tmp_path, mac).scroll("page-up", observe=False)

    assert result.ok and result.detail.startswith("moved steps=1 ")
    assert words(result)["evidence"] == "scroll-offset"
    (wheel,) = mac.wheels
    assert (wheel["pid"], wheel["window_id"]) == (PID, WINDOW_ID)
    assert wheel["dy"] > 0 and wheel["dx"] == 0
    # The gesture lands on the list, and its two positions name the same point.
    assert wheel["screen"][0] > LIST_LEFT
    assert wheel["screen"][1] - wheel["window"][1] == WINDOW[1]
    assert int(words(result)["dy"]) == wheel["dy"]
    assert words(result)["via"] == "wheel" and mac.keys == []


def test_page_keys_are_the_last_way_and_the_way_is_remembered(tmp_path) -> None:
    mac = ChatMac()
    mac.wheel_works = False
    eng = engine(tmp_path, mac)
    result = eng.scroll("page-up", pages=3, observe=False)

    assert result.ok and result.detail.startswith("moved steps=3 ")
    assert mac.keys == ["pageup"] * 3 and words(result)["via"] == "page-key"
    # Only the first page looks for a way that works.
    assert len(mac.sent("scroll")) == 1 and len(mac.wheels) == 1
    eng.scroll("page-down", observe=False)
    assert mac.keys[-1] == "pagedown" and len(mac.wheels) == 1


def test_to_start_stops_at_the_first_row_and_says_so(tmp_path) -> None:
    mac = ChatMac(rows=20)
    result = engine(tmp_path, mac).scroll(to_start=True, observe=False)

    assert result.ok and result.detail.startswith("reached-end ")
    assert mac.top == 0
    assert int(words(result)["dy"]) == mac.limit


def test_the_end_is_only_claimed_when_the_list_shows_it(tmp_path) -> None:
    mac = ChatMac()  # at the newest message
    at_end = engine(tmp_path / "a", mac).scroll("page-down", observe=False)
    assert at_end.detail.startswith("already-at-end ") and not at_end.ok
    assert engine(tmp_path / "b", mac).scroll(to_end=True, observe=False).ok

    stuck = ChatMac(top=1000)
    stuck.wheel_works = stuck.page_keys_work = False
    for options in ({"direction": "page-up"}, {"to_end": True}, {"to_start": True}):
        result = engine(tmp_path / "c", stuck).scroll(**options, observe=False)
        assert not result.ok and result.detail.startswith("movement-unverified "), options
        assert "keyboard focus" in (result.hint or "")


def test_older_rows_that_load_while_scrolling_do_not_hide_the_movement(tmp_path) -> None:
    mac = ChatMac(rows=20)
    move = mac.move

    def move_and_load(later: float) -> None:
        move(later)
        if mac.rows < 40:
            mac.load_earlier(20)

    mac.move = move_and_load  # type: ignore[method-assign]
    result = engine(tmp_path, mac).scroll("page-up", pages=2, observe=False)
    assert result.ok and result.detail.startswith("moved steps=2 ")
    assert int(words(result)["dy"]) == sum(wheel["dy"] for wheel in mac.wheels)


def test_rows_that_load_at_the_top_are_scrolled_too(tmp_path) -> None:
    mac = ChatMac(rows=12)
    seen_at_top = []
    nodes = mac.nodes

    def nodes_then_load() -> list[dict[str, Any]]:
        if mac.top == 0 and mac.rows < 30:
            seen_at_top.append(mac.rows)
            if len(seen_at_top) == 2:
                mac.load_earlier(18)
        return nodes()

    mac.nodes = nodes_then_load  # type: ignore[method-assign]
    result = engine(tmp_path, mac).scroll(to_start=True, observe=False)
    assert result.ok and result.detail.startswith("reached-end ")
    assert mac.rows == 30 and mac.top == 0


def test_an_uncertain_scroll_is_never_followed_by_another_one(tmp_path) -> None:
    mac = ChatMac()
    mac.scroll_error = MAYBE_SENT
    with pytest.raises(InterruptedInputError):
        engine(tmp_path, mac).scroll("page-up", pages=3, observe=False)
    assert len(mac.sent("scroll")) == 1 and not mac.wheels and not mac.keys

    lost = ChatMac()
    lost.wheel_reply = b"killed"
    with pytest.raises(InterruptedInputError):
        engine(tmp_path, lost).scroll("page-up", observe=False)
    assert len(lost.wheels) == 1 and not lost.keys


def test_native_accessibility_scrolling_stays_the_first_choice(tmp_path) -> None:
    mac = ChatMac()
    mac.scroll_error = None
    assert engine(tmp_path, mac).scroll("page-up", observe=False).ok
    (scroll,) = mac.sent("scroll")
    assert scroll[scroll.index("--on") + 1] == "elem_1"
    assert scroll[scroll.index("--direction") + 1] == "up"
    assert not mac.wheels and not mac.keys


def test_a_wheel_that_macos_does_not_take_is_not_a_scroll(tmp_path) -> None:
    mac = ChatMac()
    mac.wheel_reply = b'{"posted": 0, "reason": "no permission to post events"}'
    assert engine(tmp_path, mac).scroll("page-up", observe=False).ok
    assert mac.keys == ["pageup"]


@pytest.mark.parametrize(
    "focus",
    [
        None,
        {"role": "AXSlider", "frame": [[400, 300], [100, 20]]},
        {"role": "AXPopUpButton", "frame": [[400, 300], [100, 20]]},
        {"role": "AXTextField", "frame": [[20, 90], [100, 20]]},  # the other column's search
    ],
)
def test_page_keys_never_go_to_a_control_they_could_change(tmp_path, focus) -> None:
    mac = ChatMac(top=1000)
    mac.wheel_works = False
    mac.focus = focus
    result = engine(tmp_path, mac).scroll("page-up", observe=False)
    assert not result.ok and result.detail.startswith("movement-unverified ")
    assert mac.keys == []


def test_a_pinned_process_is_scrolled_and_read_the_same_way(tmp_path) -> None:
    mac = ChatMac(top=2000)
    mac.wheel_works = False
    pinned = {"macos": {"app": f"PID:{PID}"}}
    eng = engine(tmp_path, mac, platforms=pinned)
    messages = next(el for el in eng.analyze().elements if el.text == "Messages")
    again = engine(tmp_path, mac, platforms=pinned)
    result = again.scroll("page-up", from_id=messages.handle, observe=False)
    assert result.ok and words(result)["via"] == "page-key" and mac.wheels[0]["pid"] == PID
    assert again.read_list()["count"] == mac.rows


def test_only_scroll_commands_and_page_keys_are_ever_sent(tmp_path) -> None:
    mac = ChatMac()
    mac.wheel_works = False
    eng = engine(tmp_path, mac)
    eng.scroll("page-up", pages=4)
    eng.scroll(to_end=True)
    commands = {call[1] for call in mac.calls if call[0].endswith("peekaboo")}
    assert commands <= {"dialog", "see", "scroll", "press"}
    assert set(mac.keys) <= {"pageup", "pagedown"}


def test_from_names_the_list_and_other_lists_are_left_alone(tmp_path) -> None:
    mac = ChatMac()
    eng = engine(tmp_path, mac)
    chats = next(el for el in eng.analyze().elements if el.text == "Chats")
    result = eng.scroll("page-up", from_id=chats.handle, observe=False)
    # The gesture goes to the named list. The message list then moves in this fake, which is
    # not evidence about the one that was asked for.
    assert mac.wheels[0]["screen"][0] < LIST_LEFT
    assert not result.ok and mac.keys == []


def test_the_returned_screen_is_the_frame_that_proved_the_scroll(tmp_path) -> None:
    mac = ChatMac()
    eng = engine(tmp_path, mac)
    eng.scroll("page-up", observe=False)
    before = mac.sees
    result = eng.scroll("page-up")
    assert result.ok and result.observation is not None
    # Reading the list, the baseline frame and the frame after the scroll. No settle polling.
    assert mac.sees - before <= 3


def test_scroll_to_follows_a_list_whose_visible_part_changes(tmp_path) -> None:
    mac = ChatMac(rows=30)
    eng = engine(tmp_path, mac)
    messages = next(el for el in eng.analyze().elements if el.text == "Messages")
    result = eng.scroll_to("Message 12", direction="page-up", from_id=messages.handle, observe=False)
    assert result.ok and result.detail.startswith("moved ")


def test_someone_else_scrolling_the_other_way_is_not_our_scroll(tmp_path) -> None:
    mac = ChatMac(top=2000)
    mac.wheel_works = False
    original = mac.run

    def meanwhile(argv, **kwargs):
        reply = original(argv, **kwargs)
        if str(argv[0]).split("/")[-1].startswith("python"):
            mac.move(300)
        return reply

    mac.run = meanwhile  # type: ignore[method-assign]
    result = engine(tmp_path, mac).scroll("page-up", observe=False)
    assert not result.ok and result.detail.startswith("movement-unverified ")
    assert mac.keys == []


def test_a_plain_swipe_uses_the_same_gesture_when_scrolling_is_refused(tmp_path) -> None:
    mac = ChatMac(top=1000)
    connected = runtime(tmp_path, mac)
    connected.dump_hierarchy()
    connected.swipe(500, 400, 500, 100)
    (wheel,) = mac.wheels
    assert (wheel["dx"], wheel["dy"]) == (0, -300) and wheel["window"] == [500, 400]
    assert mac.top == 1300

    # Not over a control it would turn, and not after an input that may have arrived.
    mac.extra = [node("elem_60", "AXSlider", (450, 400, 100, 60), "Volume")]
    connected.dump_hierarchy()
    with pytest.raises(DeviceError, match="no supported route"):
        connected.swipe(500, 400, 500, 100)
    mac.extra = []
    mac.scroll_error = MAYBE_SENT
    with pytest.raises(InterruptedInputError):
        connected.swipe(500, 400, 500, 100)
    assert len(mac.wheels) == 1


def test_another_chat_opened_meanwhile_is_not_a_scroll(tmp_path) -> None:
    mac = ChatMac(top=1000)
    nodes = mac.nodes

    def other_chat() -> list[dict[str, Any]]:
        found = nodes()
        if mac.wheels:
            for item in found:
                if str(item["label"]).startswith("Message "):
                    item["label"] = f"Other {item['label']}"
                    item["identifier"] = "Window.Body.OtherChat"
                elif item["label"] == "Messages":
                    item["bounds"]["height"] += 500
        return found

    mac.nodes = other_chat  # type: ignore[method-assign]
    mac.wheel_works = False
    result = engine(tmp_path, mac).scroll("page-up", observe=False)
    assert not result.ok and result.detail.startswith("movement-unverified ")
    assert mac.keys == []


# -- keys -------------------------------------------------------------------------------------


@pytest.mark.parametrize("key", ["pageup", "page_down", "home", "end"])
def test_a_navigation_key_that_was_never_sent_is_tried_again(tmp_path, key: str) -> None:
    mac = ChatMac()
    mac.key_errors = [STALE_FOCUS, STALE_FOCUS]
    runtime(tmp_path, mac).press(key)
    assert len(mac.keys) == 1
    # Each try uses a window read of its own.
    snapshots = [call[call.index("--snapshot") + 1] for call in mac.sent("press")]
    assert len(set(snapshots)) == 3


def test_the_retry_of_a_navigation_key_is_bounded(tmp_path) -> None:
    mac = ChatMac()
    mac.key_errors = [STALE_FOCUS] * 9
    with pytest.raises(DeviceError, match="role changed") as caught:
        runtime(tmp_path, mac).press("pageup")
    assert caught.value.code == "macos_focus_changed" and "No key was sent" in caught.value.hint
    assert len(mac.sent("press")) == 3 and mac.keys == []


@pytest.mark.parametrize("key", ["enter", "space", "cmd+v", "down", "tab", "delete", "shift+pageup"])
def test_every_other_key_keeps_its_single_attempt(tmp_path, key: str) -> None:
    mac = ChatMac()
    mac.key_errors = [STALE_FOCUS]
    with pytest.raises(DeviceError, match="role changed"):
        runtime(tmp_path, mac).press(key)
    assert len(mac.sent("press")) == 1 and mac.keys == []


def test_an_uncertain_navigation_key_is_never_pressed_twice(tmp_path) -> None:
    mac = ChatMac()
    mac.key_errors = [MAYBE_SENT]
    with pytest.raises(InterruptedInputError):
        runtime(tmp_path, mac).press("pageup")
    assert len(mac.sent("press")) == 1

    # The same holds when the doubt comes on the second try.
    mac.key_errors = [STALE_FOCUS, MAYBE_SENT]
    with pytest.raises(InterruptedInputError):
        runtime(tmp_path, mac).press("pageup")
    assert len(mac.sent("press")) == 3 and mac.keys == []


def test_a_refusal_because_the_focus_is_elsewhere_is_not_a_doubt(tmp_path) -> None:
    mac = ChatMac()
    mac.key_errors = [FOCUS_ELSEWHERE]
    with pytest.raises(DeviceError) as refused:
        runtime(tmp_path, mac).press("pageup")
    assert not isinstance(refused.value, InterruptedInputError)
    assert "No key was sent" in str(refused.value.hint) and len(mac.sent("press")) == 1

    # Any other key could have a second meaning, so there the doubt stays.
    mac.key_errors = [FOCUS_ELSEWHERE]
    with pytest.raises(InterruptedInputError):
        runtime(tmp_path, mac).press("enter")


def test_a_retry_does_not_reach_a_control_the_key_would_change(tmp_path) -> None:
    mac = ChatMac()
    mac.key_errors = [STALE_FOCUS]
    run = mac.run

    def user_moves_focus(argv, **kwargs):
        if len(argv) > 1 and argv[1] == "press":
            mac.focus = {"role": "AXSlider", "frame": [[400, 300], [100, 20]]}
        return run(argv, **kwargs)

    mac.run = user_moves_focus  # type: ignore[method-assign]
    with pytest.raises(DeviceError, match="role changed"):
        runtime(tmp_path, mac).press("pagedown")
    assert len(mac.sent("press")) == 1 and mac.keys == []


# -- focus on the list itself -----------------------------------------------------------------


@pytest.mark.parametrize("key", ["pagedown", "pageup", "home", "end"])
def test_a_navigation_key_reaches_a_focused_list_taller_than_the_window(tmp_path, key) -> None:
    mac = ChatMac(top=1500)
    mac.focus_list()
    runtime(tmp_path, mac).press(key)
    assert mac.keys == [key] and len(mac.sent("press")) == 1
    (gesture,) = mac.gestures
    assert (gesture["pid"], gesture["window_id"]) == (PID, WINDOW_ID)
    assert gesture["visible"] == list(EDGES) and gesture["list"] is None


@pytest.mark.parametrize("key", ["enter", "space", "cmd+v", "down", "shift+pagedown"])
def test_no_other_key_takes_that_way(tmp_path, key: str) -> None:
    mac = ChatMac(top=1500)
    mac.focus_list()
    with pytest.raises(DeviceError, match="outside the exact target window") as caught:
        runtime(tmp_path, mac).press(key)
    assert caught.value.code == "macos_focus_outside_window"
    assert mac.keys == [] and mac.gestures == []


def test_a_focus_that_left_the_list_gets_no_key(tmp_path) -> None:
    mac = ChatMac(top=1500)
    mac.focus_list()
    peekaboo = mac._peekaboo

    def user_clicks_the_composer(argv, args):
        reply = peekaboo(argv, args)
        if args[0] == "press":
            mac.list_focused = False
        return reply

    mac._peekaboo = user_clicks_the_composer  # type: ignore[method-assign]
    with pytest.raises(DeviceError) as caught:
        runtime(tmp_path, mac).press("pagedown")
    assert "not in a list" in (caught.value.hint or "") and mac.keys == []


def test_a_key_that_may_have_reached_the_list_is_not_repeated(tmp_path) -> None:
    mac = ChatMac(top=1500)
    mac.focus_list()
    mac.wheel_reply = b"killed"
    with pytest.raises(InterruptedInputError):
        runtime(tmp_path, mac).press("pagedown")
    assert len(mac.gestures) == 1


def test_scrolling_uses_the_key_only_for_the_list_that_has_the_focus(tmp_path) -> None:
    mac = ChatMac(top=1500)
    mac.wheel_works = False
    mac.focus_list()
    eng = engine(tmp_path, mac)
    result = eng.scroll("page-up", pages=2, observe=False)
    assert result.ok and words(result)["via"] == "page-key" and mac.keys == ["pageup"] * 2
    assert mac.gestures[-1]["list"] == {"role": "AXList", "left": LIST_LEFT, "right": 800}

    chats = next(el for el in eng.analyze().elements if el.text == "Chats")
    result = eng.scroll("page-up", from_id=chats.handle, observe=False)
    assert not result.ok and mac.keys == ["pageup"] * 2


def test_what_counts_is_the_visible_part_of_the_focused_list() -> None:
    window = {"window_id": 7, "visible": [0, 33, 1728, 1117]}

    def refusal(frame, role="AXList", window_id=7, **more) -> str | None:
        focus = {"role": role, "window_id": window_id, "frame": frame}
        return macos_events.why_not_focused_list(focus, {**window, **more})

    tall = [456, -3645, 1728, 4635]
    assert refusal(tall) is None
    assert refusal([456, 1000, 1728, 9000]) is None  # its middle is far below the window
    assert "not visible" in refusal([456, 1117, 1728, 9000])
    assert "another window" in refusal(tall, window_id=8)
    assert "not in a list" in refusal(tall, role="AXSlider")
    assert "not in a list" in refusal(tall, role="AXTextArea")
    assert "focus" in macos_events.why_not_focused_list(None, window)
    this = {"role": "AXList", "left": 456, "right": 1728}
    assert refusal(tall, list=this) is None
    assert "another list" in refusal(tall, list={**this, "right": 456, "left": 0})


def test_the_helper_knows_navigation_keys_only() -> None:
    assert set(macos_events.NAVIGATION_KEYS) == set(macos_runtime.NAVIGATION_KEYS)
    with pytest.raises(KeyError):
        macos_events.key_events(None, None, {"key": "return", "pid": 1})


# -- reading a list's position ----------------------------------------------------------------


def panel(nodes: list[dict[str, Any]], label: str = "Messages") -> macos_scroll.Panel:
    return next(p for p in macos_scroll.panels(nodes, EDGES) if p.node["label"] == label)


def test_a_different_chat_in_the_same_list_is_not_movement() -> None:
    before, after = ChatMac(rows=40, top=1000).nodes(), ChatMac(rows=40, top=1000).nodes()
    for item in after:
        if str(item["label"]).startswith("Message "):
            item["label"] = f"Other {item['label']}"
    assert macos_scroll.travelled(panel(before), before, panel(after), after, horizontal=False) == 0


def test_one_label_that_moves_among_still_rows_is_not_a_scroll() -> None:
    before, after = ChatMac(top=1000).nodes(), ChatMac(top=1000).nodes()
    badge = (LIST_LEFT + 10, 300, 20, 20)
    before.append(node("elem_900", "AXStaticText", badge, "3 new"))
    after.append(node("elem_900", "AXStaticText", (badge[0], 340, 20, 20), "3 new"))
    assert macos_scroll.travelled(panel(before), before, panel(after), after, horizontal=False) == 0


def test_a_plain_viewport_never_proves_an_end() -> None:
    area = [node("elem_1", "AXScrollArea", (100, 100, 300, 200), "Text")]
    short = [node("elem_1", "AXList", (100, 100, 300, 200), "Short")]
    for nodes, name in ((area, "Text"), (short, "Short")):
        for direction in ("up", "down"):
            assert macos_scroll.at_edge(panel(nodes, name), EDGES, direction) is None


def test_a_scroll_bar_beside_the_list_is_found_and_another_lists_is_not() -> None:
    nodes = ChatMac(top=1000).nodes()
    nodes.append(node("elem_50", "AXScrollBar", (788, 30 + HEADER, 12, 500)))
    nodes.append(node("elem_51", "AXScrollBar", (190, 30 + HEADER, 10, 500)))
    bar = macos_scroll.scroll_bar(panel(nodes), nodes, horizontal=False)
    assert bar is not None and bar["id"] == "elem_50"
    assert macos_scroll.scroll_bar(panel(nodes), nodes, horizontal=True) is None


def test_the_wheel_avoids_controls_it_would_change() -> None:
    nodes = ChatMac(top=1000).nodes()
    middle = macos_scroll.wheel_point(panel(nodes), nodes)
    assert middle is not None
    nodes.append(node("elem_60", "AXSlider", (middle[0] - 50, middle[1] - 10, 100, 20), "Volume"))
    moved = macos_scroll.wheel_point(panel(nodes), nodes)
    assert moved is not None and moved != middle
    nodes.append(node("elem_61", "AXComboBox", (LIST_LEFT, 0, 600, 700), "Everywhere"))
    assert macos_scroll.wheel_point(panel(nodes), nodes) is None


def test_a_published_list_is_found_by_the_bounds_it_was_published_with() -> None:
    nodes = ChatMac(top=1000).nodes()
    geometry = DisplayGeometry.scaled(
        native_size=(800, 600), canonical_size=(1600, 1200), offset=(0, -60)
    )
    found = macos_scroll.panel_at(nodes, EDGES, geometry, (400, 0, 1600, 1200))
    assert found is not None and found.node["id"] == "elem_1"
    assert macos_scroll.panel_at(nodes, EDGES, geometry, (0, 0, 1600, 1200)) is None


# -- the gesture itself -------------------------------------------------------------------------


@pytest.mark.parametrize("distance", [0, 1, 120, -121, 759, -2000])
def test_wheel_steps_add_up_to_the_distance(distance: int) -> None:
    steps = macos_events.steps(distance)
    assert sum(steps) == distance
    assert all(0 < abs(step) <= 120 and (step > 0) == (distance > 0) for step in steps)


def test_no_wheel_is_posted_without_permission_or_when_the_window_changed(monkeypatch) -> None:
    class Library:
        allowed = False
        posted = 0

        def CGPreflightPostEventAccess(self) -> bool:  # noqa: N802
            return self.allowed

        def CGEventPostToPid(self, *_args) -> None:  # noqa: N802
            self.posted += 1

        def CGEventSourceCreate(self, _state) -> int:  # noqa: N802
            return 0

    library = Library()
    point = {"pid": 5, "window_id": 6, "screen": [1, 2], "window": [1, 2], "dx": 0, "dy": 240}
    monkeypatch.setattr(macos_events, "_library", lambda: library)
    for name in ("wheel_events", "click_events", "key_events"):
        monkeypatch.setattr(macos_events, name, lambda *_: [("event", 0)])
    for gesture in ("wheel", "click", "key"):
        library.allowed = False
        request = {**point, "gesture": gesture, "key": "pageup"}
        assert macos_events.perform(request)["posted"] == 0
        library.allowed = True
        monkeypatch.setattr(macos_events, "window_owner", lambda *_: 99)
        assert macos_events.perform(request) == {"posted": 0, "reason": "the window changed"}
    # A key also needs the focus to be in the list at that moment.
    monkeypatch.setattr(macos_events, "window_owner", lambda *_: 5)
    monkeypatch.setattr(macos_events, "focused_element", lambda *_: None)
    assert "focus" in macos_events.perform({**point, "gesture": "key", "key": "end"})["reason"]
    assert library.posted == 0

    def missing() -> Any:
        raise AttributeError("CGEventSetWindowLocation")

    monkeypatch.setattr(macos_events, "_library", missing)
    assert macos_events.perform({**point, "gesture": "wheel"})["posted"] == 0


@pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS")
def test_the_event_is_addressed_to_one_process_and_window() -> None:
    """Builds the event and reads it back. Nothing is posted."""
    library = macos_events._library()
    request = {
        "pid": 4242, "window_id": 77, "screen": [500, 400], "window": [500, 370],
        "dx": 0, "dy": -120, "key": "pagedown",
    }
    source = library.CGEventSourceCreate(1)
    read = library.CGEventGetIntegerValueField
    try:
        (wheel,), click, key = (
            [event for event, _ in build(library, source, request)]
            for build in (macos_events.wheel_events, macos_events.click_events, macos_events.key_events)
        )
        for event in (wheel, *click, *key):
            assert read(event, macos_events.FIELD_TARGET_PID) == 4242
        for event in (wheel, *click):
            assert read(event, macos_events.FIELD_WINDOW) == 77
        assert read(wheel, macos_events.FIELD_DELTA_Y) == -120
        assert [read(event, macos_events.FIELD_CLICK_STATE) for event in click] == [0, 1, 1]
        assert [read(event, macos_events.FIELD_KEYCODE) for event in key] == [121, 121]
        for event in (wheel, *click, *key):
            library.CFRelease(event)
    finally:
        library.CFRelease(source)
    assert macos_events.window_owner(library, 2**31 - 1) is None


NO_FOCUS = {
    "code": "INVALID_INPUT", "mutation_dispatched": False,
    "message": "Invalid input: Invalid target: The exact target window reports no focused element. "
    "Background keystrokes follow the application's own keyboard focus.",
}


def test_a_window_where_nothing_has_the_focus_is_said_in_plain_words(tmp_path) -> None:
    mac = ChatMac()
    mac.key_errors = [NO_FOCUS] * 9
    with pytest.raises(DeviceError, match="no key was sent") as caught:
        runtime(tmp_path, mac).press("end")
    assert "peekaboo" not in caught.value.message and "Tap a text field" in caught.value.hint


def test_a_list_without_the_focus_is_scrolled_at_the_next_try(tmp_path) -> None:
    mac = ChatMac()
    mac.wheel_works = False
    mac.key_errors = [NO_FOCUS]
    result = engine(tmp_path, mac).scroll("page-up", observe=False)
    assert result.ok and words(result)["via"] == "page-key"
