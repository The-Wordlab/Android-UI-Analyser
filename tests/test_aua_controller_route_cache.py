"""A passing run's own route is replayed first on the next run of the same goal."""

from __future__ import annotations

import asyncio
import json

import pytest
from experiments.aua_controller.route_cache import (
    RouteReplay,
    find_target,
    read_route,
    route_from_journal,
    write_route,
)
from tests.test_aua_controller_realapp import FakeAua, FakeModel, frame, model_call, run, verdict

GOAL = "Switch the app theme to Light"


def passing(*controller):
    return FakeModel(list(controller), {"record_verdict": [verdict("pass", "observed"), verdict("pass", "observed")]})


class WaitingAua(FakeAua):
    async def call_tool(self, name, arguments):
        if name == "wait_and_analyze":
            self.calls.append((name, dict(arguments)))
            return dict(self.screen)
        return await super().call_tool(name, arguments)


def journal(tmp_path):
    lines = (tmp_path / "run/controller/tool-calls.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def test_the_next_run_replays_a_passing_route_before_the_model_is_asked(tmp_path):
    first = run(tmp_path / "a", FakeAua(), passing(
        model_call("tap_and_analyze", {"id": "el:fp-home-1"}),
        model_call("session_finish", {"outcome": "achieved"}, call_id="native-2")))
    assert first["cached_route"] == {"path": "cached-route.json", "steps": 1}
    route = read_route(tmp_path / "a/run/cached-route.json", goal=GOAL)
    assert route == [{"tool": "tap_and_analyze", "arguments": {},
                      "target": {"text": "Settings", "bounds": [0, 1, 9, 2]}}]

    aua, model = FakeAua(), passing(model_call("session_finish", {"outcome": "achieved"}))
    second = run(tmp_path, aua, model, cached_route=route)

    controller_turns = [p for p in model.payloads if not isinstance(p.get("tool_choice"), dict)]
    assert len(controller_turns) == 1, "the model is asked once, to finish"
    assert "host replays the 1 actions" in controller_turns[0]["messages"][1]["content"]
    assert ("tap_and_analyze", {"id": "el:fp-home-1"}) in [(n, {k: v for k, v in a.items() if k == "id"})
                                                           for n, a in aua.calls]
    assert [(e["actor"], e["tool"]) for e in journal(tmp_path)] == [
        ("host", "tap_and_analyze"), ("model", "session_finish")]
    assert second["route_cache"] == {"steps": 1, "replayed": 1, "stopped": None}
    assert second["verdict"]["verdict"] == "pass"


def test_a_step_that_no_longer_fits_waits_once_then_hands_over_to_the_model(tmp_path):
    route = [{"tool": "tap_and_analyze", "arguments": {}, "target": {"text": "Display"}}]
    aua = WaitingAua()
    result = run(tmp_path, aua, passing(
        model_call("tap_and_analyze", {"id": "el:fp-home-1"}),
        model_call("session_finish", {"outcome": "achieved"}, call_id="native-2")), cached_route=route)

    assert ("wait_and_analyze", {"timeout": 8000, "for_": "Display"}) in aua.calls
    assert result["route_cache"]["replayed"] == 0
    assert result["route_cache"]["stopped"] == {"at": 0, "tool": "tap_and_analyze",
                                                "reason": "the target is not on the screen"}
    assert [(e["actor"], e["tool"]) for e in journal(tmp_path)] == [
        ("host", "wait_and_analyze"), ("model", "tap_and_analyze"), ("model", "session_finish")]
    healed = read_route(tmp_path / "run/cached-route.json", goal=GOAL)
    assert [step["tool"] for step in healed] == ["wait_and_analyze", "tap_and_analyze"], (
        "the repaired run is the next run's route")


def test_a_failed_replayed_action_ends_the_replay(tmp_path):
    class RefusingAua(FakeAua):
        async def call_tool(self, name, arguments):
            if name == "tap_and_analyze" and len([n for n, _ in self.calls if n == "tap_and_analyze"]) == 0:
                self.calls.append((name, dict(arguments)))
                return {"ok": False, "action_sent": True, "error": {"code": "no_effect", "message": "nothing moved"}}
            return await super().call_tool(name, arguments)

    route = [{"tool": "tap_and_analyze", "arguments": {}, "target": {"text": "Settings"}},
             {"tool": "tap_and_analyze", "arguments": {}, "target": {"text": "Light"}}]
    result = run(tmp_path, RefusingAua(), passing(
        model_call("tap_and_analyze", {"id": "el:fp-home-1"}),
        model_call("session_finish", {"outcome": "achieved"}, call_id="native-2")), cached_route=route)
    assert result["route_cache"]["stopped"] == {"at": 0, "tool": "tap_and_analyze",
                                                "reason": "the action returned no_effect"}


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


def test_after_the_whole_route_the_chat_model_finishes_without_a_navigator_request():
    asked = []

    async def navigator(result):
        asked.append(result)

    back = [{"tool": "back_gesture_and_analyze", "arguments": {}}]
    replay = RouteReplay(back, offered={"back_gesture_and_analyze"}, inner=navigator)
    assert asyncio.run(replay(frame("fp-1")))["tool"] == "back_gesture_and_analyze"
    assert asyncio.run(replay(frame("fp-2"))) is None and asked == [], "the chat model's turn"
    asyncio.run(replay(frame("fp-3")))
    assert len(asked) == 1, "later turns go to the navigator as before"

    gone = [{"tool": "tap_and_analyze", "arguments": {}, "target": {"text": "Gone"}}]
    asked.clear()
    replay = RouteReplay(gone, offered={"tap_and_analyze"}, inner=navigator)
    assert asyncio.run(replay(frame("fp-1"))) is None
    assert len(asked) == 1, "a route that stopped hands the same turn to the navigator"
