"""A page knows where it stands, so a scroll into blank space is a scroll and not the end."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from android_ui_analyser import engine_actions
from android_ui_analyser.platforms import web_tree
from android_ui_analyser.platforms.base import ScrollPosition
from android_ui_analyser.scroll_geom import ScrollProbe

BOX = (0, 0, 800, 600)


def _probe(y: int | None, *, url: str = "a.test") -> ScrollProbe:
    place = None if y is None else ScrollPosition(0, y, 0, 2000)
    return ScrollProbe((), url, None, (), page_offset=place)


def _walk(monkeypatch: pytest.MonkeyPatch, *reads: ScrollProbe) -> Any:
    clock = iter(x * 0.05 for x in range(1000))
    monkeypatch.setattr(
        engine_actions, "time", SimpleNamespace(sleep=lambda s: None, monotonic=lambda: next(clock))
    )
    left = list(reads)
    return SimpleNamespace(_probe=lambda box: left.pop(0) if len(left) > 1 else left[0])


@pytest.mark.parametrize("reads,direction,expected", [
    ([_probe(200), _probe(320), _probe(320)], "up", (-320, True, "scroll-offset")),
    ([_probe(0)], "up", None),  # nothing moved, so a panel may have, and the labels tell
    ([_probe(300)], "down", None),  # it went the other way: somebody else moved it
    ([_probe(None)], "up", None),
    ([_probe(320, url="b.test")], "up", None),
])
def test_the_position_of_the_page_decides(monkeypatch, reads, direction, expected) -> None:
    engine = _walk(monkeypatch, *reads)
    assert engine_actions._page_movement(engine, _probe(0), BOX, direction) == expected


def test_the_position_comes_with_the_tree() -> None:
    page: dict[str, Any] = {
        "format": "aua-web-dom/1", "url": "http://a.test/", "title": "A", "nodes": [],
        "viewport": {"width": 800, "height": 600}, "page_offset": [0, 40, 0, 900],
    }
    found = web_tree.normalize(json.dumps(page), (800, 600)).page_offset
    assert found == ScrollPosition(0, 40, 0, 900)
    page["page_offset"] = [0, "40"]
    assert web_tree.normalize(json.dumps(page), (800, 600)).page_offset is None
