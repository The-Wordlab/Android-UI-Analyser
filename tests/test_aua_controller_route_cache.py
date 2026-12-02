"""A passing run's own route is replayed first on the next run of the same goal."""

from __future__ import annotations

import pytest
from experiments.aua_controller.route_cache import (
    find_target,
    read_route,
    route_from_journal,
    write_route,
)
from tests.test_aua_controller_realapp import frame

GOAL = "Switch the app theme to Light"


def test_a_route_stops_at_an_action_it_cannot_name_again_and_skips_a_refused_selector():
    ok = frame("fp-1")
    records = [
        {"executed": True, "tool": "analyze_screen", "arguments": {}, "result": ok},
        {"executed": True, "tool": "wait_and_analyze", "arguments": {"for_": "Renamed"},
         "result": {"ok": False, "error": {"code": "wait_timeout"}}},
        {"executed": True, "tool": "input_and_analyze", "arguments": {"id": "el:a", "text": "hi"}, "result": ok,
         "resolved_target": {"resource_id": "composer", "type": "EditText"}},
        {"executed": True, "tool": "tap_and_analyze", "arguments": {"text": "Send"}, "result": ok},
        {"executed": True, "tool": "tap_and_analyze", "arguments": {"id": "el:b"}, "result": ok},
        {"executed": True, "tool": "back_gesture_and_analyze", "arguments": {}, "result": ok},
    ]
    assert route_from_journal(records) == [
        {"tool": "input_and_analyze", "arguments": {"text": "hi"}, "target": {"resource_id": "composer"}},
        {"tool": "tap_and_analyze", "arguments": {"text": "Send"}},
    ], "an id with no resolved target cannot be found again, so nothing after it is replayed"


def test_a_target_is_found_by_every_field_it_was_recorded_with():
    screen = frame("fp-1", ("Chip", "Chip"))["observation"]
    for element in screen["elements"]:
        element["resource_id"] = "suggestionChip"
    assert find_target(screen, {"text": "Chip"}) == ("ambiguous", None)
    assert find_target(screen, {"text": "Chip", "bounds": [0, 1, 9, 2]}) == ("found", "el:fp-1-1")
    assert find_target(screen, {"text": "Chip", "resource_id": "other"}) == ("absent", None)
    assert find_target(screen, {"text": "Chip", "resource_id": "suggestionChip", "bounds": [5, 5, 5, 5]}) == (
        "ambiguous", None)


def test_an_unlabelled_icon_is_found_only_as_the_same_control_in_the_same_place():
    route = route_from_journal([{"executed": True, "tool": "tap_and_analyze", "arguments": {"id": "el:a"},
                                 "result": frame("fp-1"),
                                 "resolved_target": {"type": "View", "bounds": [0, 40, 96, 136]}}])
    target = route[0]["target"]
    assert target == {"type": "View", "bounds": [0, 40, 96, 136]}
    screen = {"elements": [{"id": "el:x", "type": "View", "bounds": [0, 40, 96, 136]},
                           {"id": "el:y", "type": "Button", "bounds": [0, 40, 96, 136]}]}
    assert find_target(screen, target) == ("found", "el:x")
    assert find_target({"elements": [{"id": "el:z", "type": "View", "bounds": [0, 44, 96, 140]}]}, target) == (
        "absent", None)
    assert route_from_journal([{"executed": True, "tool": "tap_and_analyze", "arguments": {"id": "el:a"},
                                "result": frame("fp-1"), "resolved_target": {"type": "View"}}]) == []


def test_a_route_recorded_for_other_words_is_not_this_goals(tmp_path):
    path = tmp_path / "cached-route.json"
    write_route(path, [{"tool": "back_gesture_and_analyze", "arguments": {}}], goal="Open Settings")
    assert read_route(path, goal="Open Settings")
    with pytest.raises(ValueError, match="different goal"):
        read_route(path, goal=GOAL)
