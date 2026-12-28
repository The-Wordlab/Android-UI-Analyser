"""Words that only one of two frames could show are not called new.

The frame before an action can come from the app's tree alone while the one after it also has the
words read in the picture. Those words may have been there all along.
"""

from __future__ import annotations

from typing import Any

import pytest

from android_ui_analyser.engine import Engine
from android_ui_analyser.engine_observation import _tap_changed_nothing
from android_ui_analyser.schema import (
    ActionResult,
    AnalyzeResult,
    Element,
    Meta,
    PathKind,
    Screen,
    ScreenSource,
    Source,
    Tier,
)
from android_ui_analyser.screen_text import render_text
from conftest import FakeDevice, make_config


def _element(number: int, text: str, source: Source = Source.hierarchy, *, focused: bool = False) -> Element:
    return Element(id=number, type="Text", text=text, bounds=(0, number, 9, number + 1), center=(4, number),
                   source=source, focused=focused, handle="el:" + str(number) * 32)


def _frame(*elements: Element, read_by: tuple[str, ...] = (), repaired: int = 0) -> AnalyzeResult:
    return AnalyzeResult(
        screen=Screen(width=9, height=99, package="sample.app", source=ScreenSource.hierarchy),
        elements=list(elements), meta=Meta(duration_ms=1, tier_used=Tier.hierarchy, path=PathKind.hierarchy, providers_used=list(read_by), ocr_repaired=repaired),
    )


FIELD, DRAWN = _element(1, "Message"), _element(2, "Join plain", Source.ocr)


@pytest.fixture
def change() -> Any:
    engine = Engine(make_config(memory={"enabled": False}, lease={"enabled": False}), device=FakeDevice())
    yield lambda before, after: engine._change_summary(engine._pre_action_snapshot(before), after)
    engine.close()


def test_words_only_the_second_picture_shows_are_not_new(change: Any) -> None:
    for before, after in ((_frame(FIELD), _frame(FIELD, DRAWN)), (_frame(FIELD, DRAWN), _frame(FIELD))):
        said = change(before, after)
        assert said["text_added"] == said["text_removed"] == [] and said["node_count_delta"] == 0
        assert said["changed"] is None and "picture" in said["detail"]
        assert "changed: not known" in render_text(
            ActionResult(ok=True, action="key", change=said).model_dump()
        )


def test_what_the_app_itself_reports_still_counts(change: Any) -> None:
    focused = _element(1, "Message", focused=True)
    said = change(_frame(FIELD), _frame(focused, DRAWN))
    assert said["changed"] is True and said["focus_moved"] and said["text_added"] == []
    said = change(_frame(FIELD), _frame(FIELD, _element(4, "harbour"), DRAWN))
    assert said["changed"] is True and said["text_added"] == ["harbour"] and said["node_count_delta"] == 1
    # Also when every word of the app is another one.
    said = change(_frame(FIELD), _frame(_element(3, "Members"), DRAWN))
    assert said["changed"] is True and said["text_added"] == ["Members"] and said["text_removed"] == ["Message"]


def test_two_pictures_are_compared_as_before(change: Any) -> None:
    said = change(_frame(FIELD, read_by=("apple_vision",)), _frame(FIELD, DRAWN, read_by=("apple_vision",)))
    assert said["changed"] is True and said["text_added"] == ["Join plain"]
    assert change(_frame(FIELD), _frame(FIELD))["changed"] is False


def test_a_label_of_two_lines_is_no_change_by_itself(change: Any) -> None:
    lines = _element(1, "Members\n12 online")
    assert change(_frame(lines), _frame(lines))["changed"] is False
    assert change(_frame(FIELD), _frame(lines))["text_added"] == ["Members\n12 online"]
    assert _tap_changed_nothing(
        {"labels": ["Members 12 online"]}, _frame(lines), {"changed": False}, {"changed": False}
    )


def test_words_in_a_found_box_are_words_from_the_picture(change: Any) -> None:
    said = change(_frame(FIELD), _frame(FIELD, _element(2, "Play", Source.detection)))
    assert said["changed"] is None and said["text_added"] == [] and said["node_count_delta"] == 0


def test_a_repaired_label_is_no_reading_of_the_whole_picture(change: Any) -> None:
    repaired = _frame(FIELD, read_by=("apple_vision",), repaired=1)
    assert change(_frame(FIELD, DRAWN), repaired)["text_removed"] == []
    assert change(repaired, _frame(FIELD, DRAWN))["text_added"] == []


def test_look_alike_fields_with_new_ids_did_not_move_the_cursor(change: Any) -> None:
    first, second = _element(1, "", focused=True), _element(2, "")
    later = [e.model_copy(update={"handle": "el:" + str(n) * 32}) for n, e in ((7, first), (8, second))]
    said = change(_frame(first, second), _frame(*later, DRAWN))
    assert said["focus_moved"] is False and said["changed"] is None
    moved = [later[0].model_copy(update={"focused": False}), later[1].model_copy(update={"focused": True})]
    assert change(_frame(first, second), _frame(*moved, DRAWN))["focus_moved"] is True
