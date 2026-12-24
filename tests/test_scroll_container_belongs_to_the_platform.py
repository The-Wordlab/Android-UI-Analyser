"""Scrolling a named container is a platform service: shared code never knows how it is done."""

from __future__ import annotations

import pytest

from android_ui_analyser.config import Config
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import (
    InvalidPlatformCapabilityError,
    UnsupportedPlatformCapabilityError,
)
from android_ui_analyser.platforms.android import AndroidPlatform
from android_ui_analyser.platforms.base import NormalizedTree
from android_ui_analyser.platforms.runtime import ScrollStep
from android_ui_analyser.schema import Element
from conftest import FakeDevice, make_config
from test_platform_runtime import _NeutralAdapter, _NeutralRuntime

CAPABILITY = "ui.scroll_container"
FULL, SHORT = (0, 0, 300, 600), (0, 0, 300, 500)


class Runtime(_NeutralRuntime):
    def __init__(self, *steps: ScrollStep) -> None:
        self.steps = list(steps)
        self.asked: list[tuple] = []

    def dump_hierarchy(self, compressed: bool = False) -> str:
        return ""

    def scroll_container(self, box, direction, *, percent=70) -> ScrollStep:
        self.asked.append((box, direction, percent))
        return self.steps.pop(0)

    def swipe(self, *args) -> None:
        raise AssertionError("the platform scrolls the container itself")


class Adapter(_NeutralAdapter):
    capabilities = frozenset({"ui.tree", "ui.input", CAPABILITY})

    def normalize_tree(self, raw_tree, screen_size, **kwargs) -> NormalizedTree:
        return NormalizedTree(
            [Element(id=1, type="List", bounds=SHORT, center=(150, 250), scrollable=True)]
        )


@pytest.fixture
def neutral(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("neutral scrolling cannot enter the Android adapter")

    monkeypatch.setattr(AndroidPlatform, "normalize_tree", forbidden)

    def build(*steps: ScrollStep) -> tuple[Engine, Runtime]:
        config = make_config(memory={"enabled": False}, capture={"enabled": False})
        runtime = Runtime(*steps)
        return Engine(config, device=runtime, platform=Adapter(config)), runtime

    return build


def test_each_page_follows_the_container_the_platform_reports(neutral) -> None:
    engine, runtime = neutral(
        ScrollStep(True, 400, "scroll-offset", FULL),
        ScrollStep(True, -350, "scroll-offset", FULL),
        ScrollStep(False, 0, "scroll-edge", FULL),
    )
    result = engine.scroll("page-up", pages=5, percent=60, observe=False)
    assert result.ok
    assert result.detail.startswith("reached-end steps=2 dy=750 ")
    assert "evidence=scroll-offset" in result.detail and "skipped" not in result.detail
    assert "via=" not in result.detail
    assert runtime.asked == [(SHORT, "down", 60), (FULL, "down", 60), (FULL, "down", 60)]


def test_a_container_that_cannot_be_scrolled_is_never_called_finished(neutral) -> None:
    engine, _ = neutral(
        ScrollStep(True, 400, "scroll-offset", FULL),
        ScrollStep(False, 0, "container-unverified", FULL, hint="Focus the list."),
    )
    result = engine.scroll(to_end=True, observe=False)
    assert not result.ok and result.detail.startswith("movement-unverified ")
    assert result.hint == "Focus the list."


def test_a_step_longer_than_the_view_says_rows_were_passed_over(neutral) -> None:
    engine, _ = neutral(ScrollStep(True, 900, "scroll-offset", FULL))
    result = engine.scroll(observe=False)
    assert result.ok and "skipped=true" in result.detail and "never on screen" in result.hint


def test_a_verified_swipe_uses_it_and_a_plain_one_does_not(neutral) -> None:
    engine, runtime = neutral(ScrollStep(True, 400, "scroll-offset", FULL))
    assert engine.swipe("up", verify=True, observe=False).detail.startswith("moved dy=400 ")
    with pytest.raises(AssertionError, match="scrolls the container itself"):
        engine.swipe("up", observe=False)
    assert len(runtime.asked) == 1


def test_a_claim_without_an_implementation_is_refused() -> None:
    with pytest.raises(InvalidPlatformCapabilityError):
        Adapter(Config()).validate_runtime(_NeutralRuntime())
    with pytest.raises(UnsupportedPlatformCapabilityError, match=CAPABILITY):
        _NeutralAdapter(Config()).runtime_capability(CAPABILITY, _NeutralRuntime())


def test_android_still_scrolls_with_a_swipe() -> None:
    assert not AndroidPlatform(Config()).supports(CAPABILITY)
    device = FakeDevice(
        hierarchy_xml='<hierarchy><node class="android.widget.ListView" scrollable="true" '
        'bounds="[0,100][1080,1900]"><node class="android.widget.TextView" text="Row" '
        'bounds="[0,200][1080,300]"/></node></hierarchy>'
    )
    engine = Engine(make_config(memory={"enabled": False}), device=device)
    engine.scroll("page-down", observe=False)
    assert [name for name, _ in device.calls if name == "swipe"]
