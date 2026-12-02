"""Chrome does not draw a tab whose window is covered: reads keep working without pixels."""

from __future__ import annotations

from pathlib import Path

import pytest

from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import DeviceError, ScreenNotDrawnError
from android_ui_analyser.platforms.chrome_extension import (
    CAPTURE_TIMEOUT_MS,
    ChromeAttachOptions,
    ChromeExtensionConnection,
)
from android_ui_analyser.platforms.web import WebPlatform
from android_ui_analyser.providers.base import ChainSpec
from android_ui_analyser.providers.registry import ProviderFactory
from conftest import StubOcr
from test_chrome_extension import FakeBridge, FakeExtensionLauncher, _config


class NotDrawingBridge(FakeBridge):
    """The extension's capture never completes, so the bridge times out."""

    def __init__(self) -> None:
        super().__init__()
        self.capture_timeouts: list[int] = []

    def request(self, method, params=None, *, timeout_ms):
        if method == "capture_screenshot":
            self.capture_timeouts.append(timeout_ms)
            raise DeviceError(
                "Chrome extension operation 'capture_screenshot' timed out",
                code="chrome_extension_timeout",
            )
        return super().request(method, params, timeout_ms=timeout_ms)


class OcrFactory(ProviderFactory):
    def is_enabled(self, kind: str) -> bool:
        return kind == "ocr"

    def build_chain(self, kind: str) -> ChainSpec:
        providers = [StubOcr(result=[])] if kind == "ocr" else []
        return ChainSpec(kind=kind, providers=providers)


def _engine(tmp_path: Path, bridge: FakeBridge, *, ocr: bool = False) -> Engine:
    connection = ChromeExtensionConnection(ChromeAttachOptions(), bridge=bridge)
    platform = WebPlatform(_config(tmp_path), extension_launcher=FakeExtensionLauncher(connection))
    platform.options = platform.validate_options(platform.config.platform_options("web"))
    factory = OcrFactory(platform.config) if ocr else None
    return Engine(platform.config, platform=platform, factory=factory)


def test_a_capture_chrome_does_not_draw_fails_once_after_a_short_wait() -> None:
    bridge = NotDrawingBridge()
    connection = ChromeExtensionConnection(ChromeAttachOptions(), bridge=bridge)

    with pytest.raises(ScreenNotDrawnError, match="not drawing this tab") as first:
        connection.screenshot_png()
    with pytest.raises(ScreenNotDrawnError):
        connection.screenshot_png()

    assert first.value.code == "screen_not_drawn"
    assert "Uncover the Chrome window" in (first.value.hint or "")
    assert bridge.capture_timeouts == [CAPTURE_TIMEOUT_MS]


def test_a_hierarchy_read_and_a_tap_return_the_dom_without_an_image(tmp_path: Path) -> None:
    bridge = NotDrawingBridge()
    engine = _engine(tmp_path, bridge)

    try:
        result = engine.analyze(source="hierarchy", with_ocr=False)
        assert result.elements[0].stable_key == "rid:continue"
        assert result.meta.raw_image is None
        assert "not drawing this tab" in (result.meta.image_unavailable or "")

        action = engine.tap(selector={"rid": "continue"})
        assert action.ok is True
        assert action.target == [65, 40]
        assert any(method == "click_element" for method, _ in bridge.calls)
        assert len(bridge.capture_timeouts) == 1
    finally:
        engine.close()


def test_has_answers_from_the_dom_when_it_cannot_read_pixels(tmp_path: Path) -> None:
    engine = _engine(tmp_path, NotDrawingBridge(), ocr=True)

    try:
        assert engine.has("Continue").found is True
        assert engine.has("Checkout").found is False
        with pytest.raises(ScreenNotDrawnError):
            engine.has("Checkout", source="vision")
    finally:
        engine.close()


def test_an_explicit_screenshot_says_chrome_is_not_drawing(tmp_path: Path) -> None:
    engine = _engine(tmp_path, NotDrawingBridge())

    try:
        with pytest.raises(ScreenNotDrawnError, match="covered or minimized"):
            engine.screenshot(str(tmp_path / "shot.png"))
    finally:
        engine.close()


def test_a_drawn_tab_still_gets_its_image(tmp_path: Path) -> None:
    engine = _engine(tmp_path, FakeBridge())

    try:
        result = engine.analyze(source="hierarchy", with_ocr=False)
        assert result.meta.raw_image
        assert result.meta.image_unavailable is None
    finally:
        engine.close()
