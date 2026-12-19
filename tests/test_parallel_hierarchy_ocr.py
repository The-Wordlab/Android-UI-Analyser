"""Parallel Apple Vision + hierarchy: keep what OCR adds, withhold what it merely repeats.

The two observations run concurrently and are fused. What survives the fusion changed once
the fused list started feeding one-shot selectors: a reading that only repeats text the tree
already reports is not evidence to reconcile, and keeping it made `tap --text Submit` raise
"matches 2 elements" on a screen with one Submit button. Pixel-only text always survives -
that is what the OCR pass is for.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from android_ui_analyser import read_budget
from android_ui_analyser.engine import Engine
from android_ui_analyser.providers.base import (
    Availability,
    ChainSpec,
    OcrProvider,
    ScreenImage,
    TextBox,
)
from android_ui_analyser.schema import ScreenSource, Source
from conftest import FakeDevice, make_config, make_engine

XML = (
    '<hierarchy rotation="0">'
    '<node class="android.widget.Button" text="Submit" resource-id="x:id/submit" '
    'clickable="true" enabled="true" bounds="[100,200][300,260]"/>'
    '<node class="android.widget.TextView" text="Welcome" enabled="true" '
    'bounds="[0,40][300,100]"/>'
    "</hierarchy>"
)


class _ParallelDevice(FakeDevice):
    def __init__(self, barrier: threading.Barrier) -> None:
        super().__init__(hierarchy_xml=XML)
        self._barrier = barrier

    def dump_hierarchy(self, compressed: bool = False) -> str:
        self.hierarchy_calls += 1
        self._barrier.wait(timeout=1.0)
        time.sleep(0.08)
        return self._xml


class _ParallelApple(OcrProvider):
    name = "apple_vision"

    def __init__(self, barrier: threading.Barrier) -> None:
        super().__init__()
        self._barrier = barrier
        self.calls = 0

    def is_available(self) -> Availability:
        return Availability(True, "test apple vision")

    def recognize(self, image: ScreenImage) -> list[TextBox]:
        self.calls += 1
        self._barrier.wait(timeout=1.0)
        time.sleep(0.08)
        return [
            # Sits on top of the hierarchy's Submit button and says the same thing, so it
            # is withheld by default: a second copy of text already described is not
            # evidence, and it made `tap --text Submit` ambiguous.
            TextBox(text="Submit", bounds=(105, 205, 295, 255), confidence=0.99),
            # Pixel-only text absent from the hierarchy. This is what OCR is for, and it
            # must always survive.
            TextBox(text="Canvas total 42", bounds=(40, 400, 300, 450), confidence=0.91),
        ]


class _Factory:
    def __init__(self, provider: OcrProvider) -> None:
        self.provider = provider

    def is_enabled(self, kind: str) -> bool:
        return kind == "ocr"

    def build_chain(self, kind: str) -> ChainSpec:
        return ChainSpec(kind=kind, providers=[self.provider] if kind == "ocr" else [])


def test_hierarchy_and_apple_ocr_run_in_parallel_and_both_survive() -> None:
    barrier = threading.Barrier(2)
    provider = _ParallelApple(barrier)
    device = _ParallelDevice(barrier)
    cfg = make_config(
        ocr={"enabled": True, "chain": ["apple_vision"], "augment_hierarchy": True},
        perf={"skip_unchanged_analyze": False},
    )
    engine = make_engine(config=cfg, device=device, factory=_Factory(provider))  # type: ignore[arg-type]

    # with_ocr=True is what keeps the parallel overlap. Auto mode captures the hierarchy
    # first and then decides whether OCR is worth running at all, so it cannot be used to
    # test concurrency - the barrier would wait for a second party that never arrives.
    #
    # The barrier IS the concurrency proof: each side blocks in it until the other arrives, so a
    # sequential implementation cannot get past the first `wait` and fails with
    # BrokenBarrierError after its 1s timeout. A wall-clock bound on top of that proved nothing
    # extra and failed on a loaded 2-core CI runner, where two 80ms sleeps that genuinely
    # overlapped still took 167ms end to end.
    result = engine.analyze(source="hierarchy", with_ocr=True)

    submit = [element for element in result.elements if element.text == "Submit"]
    assert {element.source for element in submit} == {Source.hierarchy}, (
        "the OCR reading of Submit is a second copy of text the tree already reports; "
        "keeping it made `tap --text Submit` raise 'matches 2 elements'"
    )
    assert any(
        element.text == "Canvas total 42" and element.source is Source.ocr
        for element in result.elements
    ), "pixel-only text is the whole point of the OCR pass and must survive"
    assert result.screen.source is ScreenSource.mixed
    assert result.meta.providers_used == ["apple_vision"]
    assert provider.calls == 1


def test_redundant_readings_can_be_kept_for_inspection() -> None:
    """`ocr.drop_redundant: false` returns the unfiltered pass, for debugging OCR itself."""
    barrier = threading.Barrier(2)
    provider = _ParallelApple(barrier)
    device = _ParallelDevice(barrier)
    cfg = make_config(
        ocr={
            "enabled": True,
            "chain": ["apple_vision"],
            "augment_hierarchy": True,
            "drop_redundant": False,
        },
        perf={"skip_unchanged_analyze": False},
    )
    engine = make_engine(config=cfg, device=device, factory=_Factory(provider))  # type: ignore[arg-type]

    result = engine.analyze(source="hierarchy", with_ocr=True)

    submit = [element for element in result.elements if element.text == "Submit"]
    assert {element.source for element in submit} == {Source.hierarchy, Source.ocr}


def test_explicit_no_ocr_keeps_hierarchy_only() -> None:
    provider = _ParallelApple(threading.Barrier(2))
    cfg = make_config(
        ocr={"enabled": True, "chain": ["apple_vision"], "augment_hierarchy": True},
    )
    engine = make_engine(
        config=cfg, device=FakeDevice(hierarchy_xml=XML), factory=_Factory(provider)
    )  # type: ignore[arg-type]

    result = engine.analyze(source="hierarchy", with_ocr=False)

    assert {element.source for element in result.elements} == {Source.hierarchy}
    assert result.screen.source is ScreenSource.hierarchy
    assert provider.calls == 0


class _DelayedApple(OcrProvider):
    name = "apple_vision"

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.release = threading.Event()
        self.started = threading.Event()

    def is_available(self) -> Availability:
        return Availability(True, "test")

    def recognize(self, image: ScreenImage) -> list[TextBox]:
        self.calls += 1
        self.started.set()
        if not self.release.wait(timeout=2):
            raise RuntimeError("test safety stop")
        return [TextBox(text="Canvas value", bounds=(40, 400, 300, 450), confidence=0.99)]


def test_fresh_flow_preview_matches_only_visual_checks_that_added_no_rows() -> None:
    class Duplicate(_DelayedApple):
        def recognize(self, image: ScreenImage) -> list[TextBox]:
            return [TextBox(text="Submit", bounds=(105, 205, 295, 255), confidence=0.99)]

    for provider, same in [(Duplicate(), True), (_DelayedApple(), False)]:
        provider.release.set()
        cfg = make_config(
            ocr={"enabled": True, "chain": ["apple_vision"], "augment_hierarchy": True},
            memory={"enabled": False},
        )
        engine = make_engine(
            config=cfg, device=FakeDevice(hierarchy_xml=XML), factory=_Factory(provider)
        )
        action = engine.analyze(source="hierarchy", with_ocr=True)
        preview = engine.analyze(source="hierarchy", with_ocr=False, no_cache=True)
        assert "apple_vision" in action.meta.providers_used
        assert action.meta.fingerprint and preview.meta.fingerprint
        assert (action.meta.fingerprint == preview.meta.fingerprint) is same


def test_stalled_augmentation_does_not_queue_more_work_or_reuse_old_pixels() -> None:
    provider = _DelayedApple()
    provider.release.set()
    cfg = make_config(
        ocr={"augment_hierarchy": True, "chain": ["apple_vision"]},
        timeouts={"vision_ms": 1000, "hierarchy_ocr_ms": 50},
        memory={"enabled": False},
        perf={"skip_unchanged_analyze": True},
    )
    engine = make_engine(
        config=cfg, device=FakeDevice(hierarchy_xml=XML), factory=_Factory(provider)
    )  # type: ignore[arg-type]
    warm = engine.analyze(source="hierarchy", with_ocr=True)
    assert any(el.text == "Canvas value" for el in warm.elements)
    provider.release.clear()
    provider.started.clear()
    try:
        stalled = engine.analyze(source="hierarchy")
        assert provider.started.wait(timeout=1)
        assert not stalled.meta.providers_used
        assert any(el.text == "Submit" for el in stalled.elements)
        assert all(el.text != "Canvas value" for el in stalled.elements)
        for _ in range(3):
            again = engine.analyze(source="hierarchy")
            assert not again.meta.providers_used
        assert provider.calls == 2  # one completed job and one still running
    finally:
        provider.release.set()
    assert engine._hierarchy_ocr_slot.acquire(timeout=1)
    engine._hierarchy_ocr_slot.release()
    recovered = engine.analyze(source="hierarchy")
    assert recovered.meta.providers_used == ["apple_vision"]
    assert provider.calls == 3


def test_auto_ocr_ceiling_does_not_shorten_requested_ocr() -> None:
    provider = _ParallelApple(threading.Barrier(1))
    cfg = make_config(
        ocr={"augment_hierarchy": True, "chain": ["apple_vision"]},
        timeouts={"vision_ms": 1000, "hierarchy_ocr_ms": 5},
        memory={"enabled": False},
    )
    engine = make_engine(
        config=cfg, device=FakeDevice(hierarchy_xml=XML), factory=_Factory(provider)
    )  # type: ignore[arg-type]
    assert not engine.analyze(source="hierarchy").meta.providers_used
    assert engine._hierarchy_ocr_slot.acquire(timeout=1)
    engine._hierarchy_ocr_slot.release()
    assert engine.analyze(source="hierarchy", with_ocr=True).meta.providers_used == ["apple_vision"]


def test_an_unlabelled_canvas_keeps_its_ocr_budget_even_with_a_resource_id() -> None:
    cfg = make_config(
        ocr={"augment_hierarchy": True, "chain": ["apple_vision"]},
        timeouts={"vision_ms": 1000, "hierarchy_ocr_ms": 5},
        memory={"enabled": False},
    )
    device = FakeDevice(hierarchy_xml=(
        '<hierarchy><node class="android.view.View" resource-id="x:id/canvas" '
        'enabled="true" bounds="[0,0][800,1000]"/></hierarchy>'
    ))
    provider = _ParallelApple(threading.Barrier(1))
    engine = make_engine(config=cfg, device=device, factory=_Factory(provider))  # type: ignore[arg-type]
    page = engine.analyze(source="hierarchy")
    assert any(element.text == "Canvas total 42" for element in page.elements)


def test_stalled_ocr_preserves_bounded_web_observation_handles(tmp_path: Path) -> None:
    from test_web_platform import URL, FakeConnection, _adapter, _config

    class DeadlineConnection(FakeConnection):
        @property
        def url(self) -> str:
            budget = read_budget.current()
            if budget is not None:
                budget.check()
            return URL

        @url.setter
        def url(self, value: str) -> None:
            assert value == URL

    connection = DeadlineConnection()
    cfg = _config(tmp_path)
    cfg.ocr.enabled = True
    cfg.ocr.chain = ["apple_vision"]
    cfg.ocr.augment_hierarchy = True
    engine = Engine(cfg, platform=_adapter(tmp_path, connection))
    provider = _DelayedApple()
    engine.factory._instances[("ocr", provider.name)] = provider
    try:
        budget = read_budget.ReadBudget(time.monotonic() + 0.4, time.monotonic)
        with read_budget.activate(budget):
            page = engine.analyze(source="hierarchy")
            budget.check()
        assert provider.calls == 1
        handle = next(el.handle for el in page.elements if el.resource_id == "submit")
        assert handle and engine.tap(handle, observe=False).ok
        assert connection.calls.count(("click", 100, 185)) == 1
    finally:
        provider.release.set()
        engine.close()
