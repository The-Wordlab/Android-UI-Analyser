"""A description AUA guessed from an icon's pixels never makes a screen read as loading.

Live on 2026-12-11 the icon namer called the dimmed thumbs-up behind an open side menu a
"loading indicator, shows content is loading". The engine took that for the app's own words, the
menu the run had reached was recorded as still loading, and a judge refused the bullet it proved.
"""
from __future__ import annotations

from pathlib import Path

from android_ui_analyser.schema import AnalyzeResult, Meta, Screen
from conftest import FakeDevice
from test_memory import P, _elements, _engine, _hier, _node


def _observation(xml: str) -> AnalyzeResult:
    elements = _elements(xml)
    return AnalyzeResult(screen=Screen(width=400, height=800, package=P, source="hierarchy"),
                         elements=elements,
                         meta=Meta(duration_ms=1, tier_used="hierarchy", path="hierarchy"))


def _menu_with_unlabelled_icon() -> AnalyzeResult:
    return _observation(_hier(
        _node("android.widget.TextView", text="Our new chat", b="[40,120][360,200]"),
        _node("android.view.View", clk=True, b="[300,300][340,340]"),
    ))


def test_a_guessed_loading_name_does_not_mark_the_screen_loading(tmp_path: Path) -> None:
    engine = _engine(tmp_path, FakeDevice())
    observation = _menu_with_unlabelled_icon()
    icon = observation.elements[-1]
    icon.content_desc = "loading indicator, shows content is loading"
    icon.named_by = "hosted_vision"

    assert engine._observation_is_loading(observation) is False


def test_the_apps_own_loading_label_still_marks_the_screen_loading(tmp_path: Path) -> None:
    engine = _engine(tmp_path, FakeDevice())
    observation = _menu_with_unlabelled_icon()
    observation.elements[-1].content_desc = "Loading"

    assert engine._observation_is_loading(observation) is True
