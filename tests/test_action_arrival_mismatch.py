"""Action-bound arrival predicates fail fast only on a proved settled destination.

A folded ``--until`` runs after exactly one action.  If that action has already reached a stable,
non-loading screen in the same Activity, waiting thirty more seconds for text from the screen we
left cannot help.  This suite pins the conservative boundary: action waits get a structured
correction, while standalone streaming waits keep their package/activity-only semantics.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from android_ui_analyser import engine_waits
from android_ui_analyser.engine import Engine
from android_ui_analyser.providers.registry import ProviderFactory
from android_ui_analyser.schema import ActionResult, AnalyzeResult, Element, Meta, Screen
from conftest import FakeDevice, make_config

PKG = "com.example.app"


@pytest.fixture
def controlled_wait_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Polling semantics depend on simulated time, not a loaded runner's scheduling."""
    now = [100.0]

    def advance(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(
        engine_waits,
        "time",
        SimpleNamespace(monotonic=lambda: now[0], sleep=advance, time=time.time),
    )


def _observation(*, title: str = "Recent items", loading: bool = False) -> AnalyzeResult:
    elements = [
        Element(
            id=0,
            type="TextView",
            text=title,
            resource_id=f"{PKG}:id/recentTitle",
            bounds=(20, 100, 700, 180),
            center=(360, 140),
        ),
        Element(
            id=1,
            type="Button",
            text="Cached example",
            resource_id=f"{PKG}:id/catalogItemCard",
            bounds=(20, 220, 900, 360),
            center=(460, 290),
            clickable=True,
        ),
    ]
    if loading:
        elements.append(
            Element(
                id=2,
                type="android.widget.ProgressBar",
                bounds=(480, 400, 600, 520),
                center=(540, 460),
            )
        )
    return AnalyzeResult(
        screen=Screen(width=1080, height=2400, package=PKG, source="hierarchy"),
        elements=elements,
        meta=Meta(duration_ms=1, tier_used="hierarchy", path="hierarchy"),
    )


def _engine(tmp_path: Path, device: FakeDevice, output: dict | None = None) -> Engine:
    cfg = make_config(
        memory={"enabled": False, "dir": str(tmp_path / "home")},
        daemon={"enabled": False},
        **({"output": output} if output else {}),
    )
    return Engine(cfg, device=device, factory=ProviderFactory(cfg))


def _seed_action_baseline(engine: Engine) -> None:
    engine._action_observation_baseline = {
        "count": 2,
        "focused": None,
        "labels": ["Product detail", "Open"],
        "rids": ["detailTitle", "openButton"],
        "package": PKG,
        "activity": f"{PKG}/.MainActivity",
        "known_screen": None,
    }


def test_same_activity_wrong_predicate_returns_bounded_arrival_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    device = FakeDevice(package=PKG, activity=".MainActivity", text_index={})
    engine = _engine(tmp_path, device)
    _seed_action_baseline(engine)
    destination = _observation()
    samples = 0

    def sample() -> AnalyzeResult:
        nonlocal samples
        samples += 1
        return destination.model_copy(deep=True)

    monkeypatch.setattr(engine, "_sample_action_destination", sample)
    monkeypatch.setattr(
        engine,
        "_analyze_post_action",
        lambda *_args, **_kwargs: destination.model_copy(deep=True),
    )

    result = engine.await_predicate(
        "text:Product detail,!text:Loading",
        timeout_ms=600_000,
        poll_ms=1,
        rich_ui=False,
        observe=True,
        adopt_action=True,
    )

    assert result.ok is False
    assert result.await_outcome == "settled-unmet"
    assert samples == 2, "two equal fresh frames prove stability; the long budget is not spent"
    selector_polls = [call for call in device.calls if call[0] == "find_text"]
    assert len(selector_polls) == 4, "two terms over two bounded predicate polls"
    assert not any(call[0] in {"click", "press", "swipe"} for call in device.calls)
    assert result.observation is not None
    assert any(element.text == "Recent items" for element in result.observation.elements)
    assert result.arrival_mismatch == {
        "code": "arrival_mismatch",
        "original_predicate": "text:Product detail,!text:Loading",
        "unmet_positive_terms": ["text:Product detail"],
        "suggested_positive_predicates": [
            "rid:catalogItemCard",
            "rid:recentTitle",
            "text:Cached example",
        ],
        "stable_checks": 2,
        "screen_changed": True,
        "loading": False,
        "action_repeated": False,
        "recommended_call": ("aua await-and-analyze 'rid:catalogItemCard,!text:Loading' --observe"),
        "recommended_mcp_call": {
            "tool": "await_and_analyze",
            "arguments": {"predicate": "rid:catalogItemCard,!text:Loading"},
        },
    }
    assert "do not repeat the action" in (result.note or "")


@pytest.mark.parametrize("suggestions", [[], ["rid:recentTitle"]])
def test_mismatch_recovery_requires_positive_evidence_and_preserves_literals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suggestions: list[str]
) -> None:
    engine = _engine(tmp_path, FakeDevice(package=PKG, activity=".MainActivity", text_index={}))
    _seed_action_baseline(engine)
    monkeypatch.setattr(engine, "_sample_action_destination", _observation)
    monkeypatch.setattr(engine, "_arrival_predicate_suggestions", lambda *_: suggestions)
    result = engine.await_predicate(
        r"text:Product detail,!text:Preparing\, please wait",
        timeout_ms=1000, poll_ms=1, observe=False, adopt_action=True, rich_ui=False,
    )
    mismatch = result.arrival_mismatch
    assert mismatch is not None
    if suggestions:
        assert mismatch["recommended_mcp_call"]["arguments"]["predicate"] == (
            r"rid:recentTitle,!text:Preparing\, please wait"
        )
        assert "original arrival condition remains unmet" in (result.note or "")
    else:
        assert "recommended_call" not in mismatch
        assert "recommended_mcp_call" not in mismatch


def test_correct_action_predicate_succeeds_without_mismatch_sampling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    device = FakeDevice(
        package=PKG,
        activity=".MainActivity",
        resource_index={"catalogItemCard": (20, 220, 900, 360)},
        text_index={},
    )
    engine = _engine(tmp_path, device)
    _seed_action_baseline(engine)
    destination = _observation()
    monkeypatch.setattr(
        engine,
        "_sample_action_destination",
        lambda: (_ for _ in ()).throw(AssertionError("a satisfied predicate must win first")),
    )
    monkeypatch.setattr(
        engine,
        "_analyze_post_action",
        lambda *_args, **_kwargs: destination.model_copy(deep=True),
    )

    result = engine.await_predicate(
        "rid:catalogItemCard",
        timeout_ms=30_000,
        poll_ms=1,
        rich_ui=False,
        observe=True,
        adopt_action=True,
    )

    assert result.ok is True
    assert result.await_outcome == "satisfied"
    assert result.arrival_mismatch is None
    assert len([call for call in device.calls if call[0] == "find_text"]) == 1


@pytest.mark.usefixtures("controlled_wait_clock")
def test_streaming_standalone_wait_keeps_package_activity_only_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    device = FakeDevice(package=PKG, activity=".StreamingActivity", text_index={})
    engine = _engine(tmp_path, device)
    _seed_action_baseline(engine)  # Even stale action state cannot opt a standalone wait in.
    monkeypatch.setattr(
        engine,
        "_sample_action_destination",
        lambda: (_ for _ in ()).throw(
            AssertionError("standalone waits must never inspect tree stability")
        ),
    )

    result = engine.await_predicate(
        "text:Finished",
        timeout_ms=300,
        poll_ms=1,
        rich_ui=False,
        observe=False,
        adopt_action=False,
    )

    assert result.await_outcome == "timeout"
    assert result.arrival_mismatch is None
    assert len([call for call in device.calls if call[0] == "find_text"]) > 2
    assert result.wait_budget_ms == 300
    assert not any(call[0] in {"click", "press", "swipe"} for call in device.calls)


def test_visible_loading_state_never_becomes_arrival_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    device = FakeDevice(package=PKG, activity=".MainActivity", text_index={})
    engine = _engine(tmp_path, device)
    _seed_action_baseline(engine)
    loading = _observation(loading=True)
    monkeypatch.setattr(
        engine,
        "_sample_action_destination",
        lambda: loading.model_copy(deep=True),
    )
    monkeypatch.setattr(
        engine,
        "_analyze_post_action",
        lambda *_args, **_kwargs: loading.model_copy(deep=True),
    )

    result = engine.await_predicate(
        "text:Product detail",
        timeout_ms=45,
        poll_ms=1,
        rich_ui=False,
        observe=True,
        adopt_action=True,
    )

    assert result.await_outcome == "timeout"
    assert result.arrival_mismatch is None


@pytest.mark.usefixtures("controlled_wait_clock")
@pytest.mark.parametrize(
    ("delay_ms", "poll_ms", "budget_ms", "expected"),
    [
        (0, 500, 3000, "satisfied"),
        (130, 70, 3000, "satisfied"),
        (920, 70, 3000, "satisfied"),
        (920, 500, 3000, "satisfied"),
        (920, 70, 350, "timeout"),
        (None, 70, 3000, "settled-unmet"),
    ],
)
def test_direct_wait_for_a_choice_in_a_sheet(
    tmp_path, monkeypatch, delay_ms, poll_ms, budget_ms, expected,
):
    device = FakeDevice(package=PKG, activity=".MainActivity", text_index={})
    engine = _engine(tmp_path, device)
    _seed_action_baseline(engine)
    monkeypatch.setattr(engine.platform, "direct_arrival_wait", True)
    start = engine_waits.time.monotonic()

    def frame():
        elapsed = (engine_waits.time.monotonic() - start) * 1000
        current = _observation(title="Choose a destination")
        for element in current.elements:
            element.window = "sheet"
        current.elements[-1].text = "Close"
        if delay_ms is not None and elapsed >= delay_ms:
            current.elements.append(current.elements[-1].model_copy(update={
                "id": 2, "text": "North", "resource_id": "destination",
            }))
        return current

    monkeypatch.setattr(engine, "_sample_action_destination", frame)
    monkeypatch.setattr(engine, "_analyze_post_action", lambda *args, **kwargs: frame())
    result = engine.await_predicate(
        "rid:destination", timeout_ms=budget_ms, poll_ms=poll_ms,
        rich_ui=False, observe=True, adopt_action=True,
    )
    elapsed_ms = round((engine_waits.time.monotonic() - start) * 1000)
    assert result.await_outcome == expected
    assert elapsed_ms <= budget_ms
    if expected == "satisfied":
        assert any(el.text == "North" for el in result.observation.elements)
        assert delay_ms <= elapsed_ms <= delay_ms + min(200, poll_ms)
    elif expected == "settled-unmet":
        assert 1000 <= elapsed_ms < 1200
    assert not any(call[0] in {"click", "press", "swipe"} for call in device.calls)


@pytest.mark.usefixtures("controlled_wait_clock")
def test_changing_action_destination_is_not_declared_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    device = FakeDevice(package=PKG, activity=".MainActivity", text_index={})
    engine = _engine(tmp_path, device)
    _seed_action_baseline(engine)
    samples = 0

    def streaming() -> AnalyzeResult:
        nonlocal samples
        samples += 1
        return _observation(title=f"Streaming frame {samples % 2}")

    monkeypatch.setattr(engine, "_sample_action_destination", streaming)
    monkeypatch.setattr(
        engine,
        "_analyze_post_action",
        lambda *_args, **_kwargs: _observation(title="Streaming frame final"),
    )

    result = engine.await_predicate(
        "text:Product detail",
        timeout_ms=300,
        poll_ms=1,
        rich_ui=False,
        observe=True,
        adopt_action=True,
    )

    assert samples > 2
    assert result.await_outcome == "timeout"
    assert result.arrival_mismatch is None
    assert result.observation is not None
    assert result.observation.elements[0].text == "Streaming frame final"
    assert 0 < result.elapsed_ms < result.wait_budget_ms == 300
    assert not any(call[0] in {"click", "press", "swipe"} for call in device.calls)


@pytest.mark.parametrize(
    ("ready", "advertised"),
    [
        ({"changed": True, "timeout": False, "via": "pixels", "ms": 80}, True),
        ({"changed": True, "timeout": False, "via": "hierarchy-fast", "ms": 80}, False),
        ({"changed": True, "timeout": True, "via": "timeout", "ms": 1100}, False),
    ],
)
def test_launch_only_advertises_derived_ids_after_a_stable_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ready: dict[str, object],
    advertised: bool,
) -> None:
    """The derived list is opt-in now, so it is turned on here: withholding is the invariant.

    A one-sample/timeout/unchanged settle path proves the app is foreground and nothing more.
    Publishing a pre-filtered list of its ids reads as "these are the controls you can act on",
    and the frame they came from may be gone before the next call reaches it.
    """
    device = FakeDevice(package=PKG, activity=".MainActivity")
    engine = _engine(tmp_path, device, output={"next_actions": True})
    destination = _observation()
    engine._pre_action_state = {
        "count": 1,
        "focused": None,
        "labels": ["Launcher"],
        "rids": ["appIcon"],
        "package": "com.example.launcher",
        "activity": "com.example.launcher/.LauncherActivity",
        "known_screen": None,
    }
    monkeypatch.setattr(engine, "_await_post_action_ready", lambda **_kwargs: dict(ready))
    monkeypatch.setattr(
        engine,
        "_analyze_post_action",
        lambda *_args, **_kwargs: destination.model_copy(deep=True),
    )

    result = engine._observe(ActionResult(ok=True, action="app-launch"), True)

    assert bool(result.next_actions) is advertised
    if not advertised:
        assert "its ids may not survive until your next call" in (result.note or "")
        assert "`aua analyze`" in (result.note or "")


@pytest.mark.parametrize(
    "title,busy,waiting",
    [
        ("Saving…", None, True),
        ("Submitting", None, True),
        ("Uploading 50%", None, True),
        ("Draft", True, True),
        ("Save failed", None, False),
        ("Saving preferences", None, False),
        ("Saving failed", None, False),
    ],
)
def test_busy_signals_prevent_early_mismatches(tmp_path, title, busy, waiting):
    engine = _engine(tmp_path, FakeDevice())
    destination = _observation(title=title)
    destination.elements[0].busy = busy
    assert engine._observation_is_loading(destination) is waiting


def test_arrival_during_final_readback_removes_earlier_wrong_screen_advice(tmp_path, monkeypatch):
    engine = _engine(tmp_path, FakeDevice(package=PKG))
    monkeypatch.setattr(engine.platform, "direct_arrival_wait", True)
    _seed_action_baseline(engine)
    monkeypatch.setattr(engine, "_sample_action_destination", lambda: _observation(title="Intermediate"))
    monkeypatch.setattr(
        engine, "_analyze_post_action", lambda *a, **k: _observation(title="Receipt")
    )
    result = engine.await_predicate(
        "text:Receipt", timeout_ms=1000, poll_ms=1, rich_ui=False, observe=True, adopt_action=True,
    )
    assert result.await_outcome == "satisfied"
    assert result.ok and all(row["satisfied"] for row in result.await_terms)
    assert result.arrival_mismatch is None
    assert "unmet" not in result.note
