"""A scroll of a list that fills the screen keeps its gesture off the bars floating over it.

Edge-to-edge apps draw their list under the whole screen and float a top bar and a message
field over it. The list is then the biggest scroll container, and a swipe spanning 70% of it
starts at 15% of the screen height, on the top bar, or at 85%, on the message field. Those take
the touch, the list never moves, and the scroll reports `already-at-end`. Measured 2026-12-14 on
a chat screen (720x1280, list [0,0][720,1280]): `scroll up` and `scroll down` both answered
`already-at-end`, while the same scrolls over 40% of the height moved the chat 526 and 403 px.
"""

from __future__ import annotations

import pytest

from android_ui_analyser.platforms.base import NormalizedTree
from test_scroll_context import engine, node

HEIGHT = 600  # the fake runtime's screen is 300x600


def chat(*, shift: int = 0, list_box=(0, 0, 300, HEIGHT)) -> NormalizedTree:
    elements = [
        node(10, list_box, scrollable=True),
        node(11, (10, 150 - shift, 290, 200 - shift), parent=10, text="First message"),
        node(12, (10, 300 - shift, 290, 350 - shift), parent=10, text="Second message"),
        node(13, (10, 450 - shift, 290, 480 - shift), parent=10, text="Third message"),
        node(20, (10, 20, 290, 60), text="Top bar", clickable=True),
        node(21, (10, 520, 290, 580), text="Ask something", clickable=True),
    ]
    return NormalizedTree(elements, app_id="example.app")


@pytest.mark.parametrize("direction", ["up", "down"])
def test_a_full_screen_list_is_swiped_in_the_middle_of_the_screen(monkeypatch, direction) -> None:
    shift = 100 if direction == "up" else -100
    eng, runtime = engine(monkeypatch, [chat(), chat(shift=shift)])

    result = eng.scroll(direction, observe=False)

    assert result.ok, result.detail
    _x1, y1, _x2, y2 = runtime.swipes[0][:4]
    for y in (y1, y2):
        assert HEIGHT * 0.25 < y < HEIGHT * 0.75, f"the gesture reaches a bar at y={y}"


def test_a_list_under_a_fixed_header_keeps_its_full_travel(monkeypatch) -> None:
    box = (0, 100, 300, 550)
    eng, runtime = engine(monkeypatch, [chat(list_box=box), chat(shift=100, list_box=box)])

    eng.scroll("up", observe=False)

    _x1, y1, _x2, y2 = runtime.swipes[0][:4]
    assert y1 - y2 == 2 * int((box[3] - box[1]) * 70 / 200), "a list that is not full screen spans 70% of itself"


def test_a_sideways_swipe_on_a_full_screen_list_is_unchanged(monkeypatch) -> None:
    eng, _runtime = engine(monkeypatch, [chat()])

    x1, _y1, x2, _y2 = eng._swipe_path((0, 0, 300, HEIGHT), "left", 70)

    assert x1 - x2 == 2 * int(300 * 70 / 200)
