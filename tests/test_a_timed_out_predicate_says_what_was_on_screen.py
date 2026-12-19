"""A timed out arrival condition cannot diagnose the app or prove the intended effect."""

from __future__ import annotations

from android_ui_analyser.action_wait import _arrival_check_note
from android_ui_analyser.schema import ActionResult, AnalyzeResult, Element, Meta, Screen


def _screen(*texts: str) -> ActionResult:
    return ActionResult(
        ok=False,
        action="await",
        await_outcome="timeout",
        observation=AnalyzeResult(
            screen=Screen(width=100, height=100, source="hierarchy"),
            meta=Meta(duration_ms=1, tier_used="hierarchy", path="hierarchy"),
            elements=[
                Element(
                    id=i,
                    type="TextView",
                    bounds=(0, i * 10, 100, i * 10 + 10),
                    center=(50, i * 10 + 5),
                    text=text,
                )
                for i, text in enumerate(texts)
            ],
        ),
    )


def test_reports_dispatch_and_the_unproven_condition_with_the_actual_budget() -> None:
    result = _screen("No apps found", "Cancel")
    result.wait_budget_ms = 2500
    result.note = "The wait was capped."
    note = _arrival_check_note("text:No results", 30000, result)

    assert "dispatched" in note
    assert "'text:No results' was unconfirmed" in note
    assert "2500ms" in note and "30000ms" not in note
    assert "No apps found" in note
    assert "The wait was capped." in note
    assert "Do not repeat" in note
    assert "Inspect the returned observation" in note


def test_compound_timeout_ranks_the_terms_that_missed() -> None:
    result = _screen("Loading", "Ready", "Send", "Finished draft")
    result.await_terms = [
        {"term": "text:Ready", "satisfied": True},
        {"term": "text:Finished", "satisfied": False},
    ]
    note = _arrival_check_note("text:Ready,text:Finished", 50, result)
    assert note.index("Finished draft") < note.index(" | ")


def test_no_final_readback_points_to_a_read_only_recovery() -> None:
    result = ActionResult(
        ok=False,
        action="await",
        await_outcome="timeout",
        observation_present=False,
        note="Final observation omitted because the shared wait budget was exhausted.",
    )
    note = _arrival_check_note("text:Whatever", 5000, result)
    assert "Final observation omitted" in note and "Do not repeat" in note
    assert "`aua analyze`" in note and "`analyze_screen`" in note


def test_a_missing_network_event_is_not_diagnosed_with_similar_ui_labels() -> None:
    result = _screen("Continue")
    result.await_terms = [
        {"term": "text:Continue", "satisfied": True},
        {"term": "net:GET:/ready", "satisfied": False},
    ]
    note = _arrival_check_note("text:Continue,net:GET:/ready", 50, result)
    assert "Closest on screen" not in note
    assert "original expectation" in note


def test_unmet_wait_removes_generic_success_coaching_and_names_visible_handle():
    result = _screen("Submitted")
    assert result.observation is not None
    result.observation.elements[0].handle = "el:abc"
    result.note = "No separate analyze needed; state is in observation. The wait was capped."
    note = _arrival_check_note("text:Submit", 800, result)
    assert "The wait was capped." in note
    assert "No separate analyze" not in note
    assert "id=el:abc" in note
