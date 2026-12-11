"""The judge reads the run as a story: what was done, then what appeared -- one line each.

It used to get two lists and a join key: an `action_log` of steps, and `intermediate_frames` of
raw element dicts, linked only by `after_step`. Deciding "did pressing App language show the
language list" meant finding step 3 in one list, then the frame whose evidence_position said 3
in the other, then reading forty dicts. The request was long, and its author could not read it
either. Now each observation is one entry: the action in plain words, the screen as one line of
its own labels, and only the extra facts that apply to it (network, unchanged, loading).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from experiments.aua_controller.judgement import annotate_judge_frames, judge_outcome, judge_story


def _raw(title: str, *rows: str, fp: str, selected: str | None = None,
         network: list[str] | None = None) -> dict:
    elements: list[dict[str, Any]] = [{"id": "el:title", "text": title, "bounds": [0, 0, 100, 10]}]
    for i, row in enumerate(rows):
        element = {"id": "el:" + row.lower().replace(" ", "_"), "text": row, "clickable": True,
                   "bounds": [0, 10 * (i + 1), 100, 10 * (i + 2)]}
        if row == selected:
            element["selected"] = True
        elements.append(element)
    meta: dict[str, Any] = {"fingerprint": fp}
    if network:
        meta["network_calls"] = network
    return {"ok": True, "observation": {"screen": {"package": "example.app", "width": 100, "height": 200},
                                        "meta": meta, "elements": elements}}


ENTRIES = [
    {"tool": "app_launch_and_analyze", "ref": "E0", "step": None,
     "raw": _raw("Welcome", "Sign in", "Browse as a guest", fp="f0")},
    {"tool": "tap_and_analyze", "ref": "E1", "step": 0,
     "raw": _raw("Home", "Chat", "Settings", fp="f1", network=["GET /v1/profile -> 200"])},
    {"tool": "tap_and_analyze", "ref": "E2", "step": 1,
     "raw": _raw("Settings", "Theme", "App language en", fp="f2")},
    {"tool": "scroll_and_analyze", "ref": "E3", "step": 2,
     "raw": _raw("Settings", "Theme", "App language en", fp="f2")},          # nothing moved
    {"tool": "tap_and_analyze", "ref": "E4", "step": 3,
     "raw": _raw("App language", "English", "Spanish", fp="f4", selected="English")},
    {"tool": "back_gesture_and_analyze", "ref": "E5", "step": 4,
     "raw": _raw("Settings", "Theme", "App language en", fp="f5")},
]
ACTIONS = [
    {"step": 0, "tool": "tap_and_analyze", "arguments": {"id": "el:sign_in"}},
    {"step": 1, "tool": "tap_and_analyze", "arguments": {"text": "Settings"}},
    {"step": 2, "tool": "scroll_and_analyze", "arguments": {"direction": "down"}},
    {"step": 3, "tool": "tap_and_analyze", "arguments": {"id": "el:gone"},
     "resolved_target": {"resource_id": "settingLanguage"}},
    {"step": 4, "tool": "back_gesture_and_analyze", "arguments": {}},
]
FRAMES = annotate_judge_frames(ENTRIES)


class _Decider:
    """Captures the payload instead of answering it."""

    max_tokens = 2048

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    async def decide(self, **kwargs: Any) -> Any:
        self.seen.append(kwargs)
        criteria = list(kwargs.get("criteria_order") or [])
        return {"result": {"verdict": "unverified", "confidence": 0.5, "reasons": [],
                           "criteria": [{"criterion": name, "result": "not_verified", "evidence": ""}
                                        for name in criteria]}}


def test_one_entry_per_observation_in_the_order_it_happened() -> None:
    story = judge_story(FRAMES, ACTIONS)
    assert [entry["ref"] for entry in story] == ["E0", "E1", "E2", "E3", "E4", "E5"]
    assert all({"ref", "step", "action", "screen"} <= set(entry) for entry in story)


def test_each_action_is_told_in_plain_words() -> None:
    # An id is resolved against the screen it was chosen on; a text selector is itself; an id
    # that no shown screen carries falls back to what AUA resolved it to.
    assert [entry["action"] for entry in judge_story(FRAMES, ACTIONS)] == [
        "open the app", "press 'Sign in'", "press 'Settings'", "scroll down",
        "press 'settingLanguage'", "back"]


def test_the_screen_is_one_line_of_its_own_labels() -> None:
    story = judge_story(FRAMES, ACTIONS)
    assert story[0]["screen"] == "Welcome · [Sign in] · [Browse as a guest]"
    assert story[4]["screen"] == "App language · [English] ✓ · [Spanish]"


def test_an_icon_control_with_no_text_is_named_by_its_developer_id() -> None:
    """A floating action button with no text or description was dropped from every entry, so the
    judges could not verify a contract bullet about it on a screen that showed it (2026-09-28).
    An unclickable decoration with no text still says nothing."""
    raw = _raw("Home", "Chat", fp="fx")
    raw["observation"]["elements"] += [
        {"id": "el:fab", "resource_id": "example.app:id/composeFab", "clickable": True, "bounds": [80, 150, 96, 166]},
        {"id": "el:bg", "resource_id": "example.app:id/backdrop", "bounds": [0, 0, 100, 200]},
    ]
    story = judge_story(annotate_judge_frames([{"tool": "app_launch_and_analyze", "ref": "E0", "step": None, "raw": raw}]))
    assert story[0]["screen"] == "Home · [Chat] · [composeFab]"


def test_the_controllers_finish_is_not_a_step_left_unshown() -> None:
    """Listed after the last screen, "controller finished" read as an app action no screen showed,
    and votes took it for the menu tap that screen did show (2026-12-11). A real action after the
    last screen is still named."""
    final = {"tool": None, "ref": "final", "step": None, "raw": _raw("Settings", "Theme", fp="f9")}
    actions = [*ACTIONS, {"step": 5, "tool": "scroll_and_analyze", "arguments": {"direction": "down"}},
               {"step": 6, "tool": "session_finish", "arguments": {}},
               {"step": 7, "tool": "session_finish", "arguments": {}}]

    story = judge_story(annotate_judge_frames([*ENTRIES, final]), actions)

    assert story[-1]["steps_not_shown"] == [{"step": 5, "action": "scroll down"}]


def test_extra_facts_appear_only_where_they_apply() -> None:
    story = judge_story(FRAMES, ACTIONS)
    assert story[1]["network"] == ["GET /v1/profile -> 200"]
    assert "network" not in story[2]
    assert story[3]["changed"] is False, "a scroll that moved nothing must say so"
    assert "changed" not in story[2]


def test_steps_the_sampler_left_out_are_named_so_nothing_is_assumed() -> None:
    story = judge_story([FRAMES[0], FRAMES[2], FRAMES[5]], ACTIONS)
    assert story[1]["steps_not_shown"] == [{"step": 0, "action": "press 'Sign in'"}]
    assert story[2]["steps_not_shown"] == [{"step": 2, "action": "scroll down"},
                                           {"step": 3, "action": "press 'settingLanguage'"}]
    assert "steps_not_shown" not in story[0]


def test_the_judge_is_sent_the_story_and_nothing_raw() -> None:
    decider = _Decider()
    asyncio.run(judge_outcome(decider, goal="Switch the app language", final_frame=FRAMES[-1],
                              frames=FRAMES[:-1], actions=ACTIONS,
                              contract="- Settings offers an app-language entry."))
    context = decider.seen[0]["context"]
    assert "journey" in context and context["final"]["ref"] == "E5"
    for gone in ("intermediate_frames", "action_log", "final_frame", "layout_evidence_note"):
        assert gone not in context, gone
    dumped = json.dumps(context)
    for raw in ('"id"', '"bounds"', "center_pct", "el:", "evidence_position"):
        assert raw not in dumped, raw


def test_the_question_speaks_in_the_storys_own_terms() -> None:
    decider = _Decider()
    asyncio.run(judge_outcome(decider, goal="g", final_frame=FRAMES[-1], frames=FRAMES[:-1],
                              actions=ACTIONS, contract="- A bullet."))
    question = decider.seen[0]["question"]
    assert "journey" in question and "steps_not_shown" in question
    for stale in ("evidence_position", "intermediate_frames", "final frame is the current screen"):
        assert stale not in question, stale


def test_a_wait_after_an_action_is_that_actions_settled_result() -> None:
    # 2026-09-29: a back arrow's own frame caught the app mid-transition (a splash), the wait with
    # nothing pressed after it showed Home, and both judges failed a working navigation because the
    # wait's entry was "a separate action". A recovery tap is still a different action.
    decider = _Decider()
    asyncio.run(judge_outcome(decider, goal="g", final_frame=FRAMES[-1], frames=FRAMES[:-1],
                              actions=ACTIONS, contract="- Back reaches Home."))
    question = decider.seen[0]["question"]
    assert "presses nothing, so it cannot supply proof from a different action" in question
    assert "later UNRELATED action supplying the proof" in question


def test_a_force_stop_aua_reported_is_told_even_when_its_screen_is_not_shown() -> None:
    actions = [dict(action) for action in ACTIONS]
    actions[4] = {"step": actions[4]["step"], "tool": "app_force_stop", "arguments": {},
                  "app_stopped": True}
    story = judge_story(FRAMES, actions)
    told = [entry["action"] for entry in story] + [
        stop["action"] for entry in story for stop in entry.get("app_force_stopped", [])]
    assert "force-stop the app -- AUA reported it force-stopped the app" in told


def test_a_force_stop_with_no_screen_is_evidence_not_a_step_not_shown() -> None:
    # The judge is told to refuse a criterion bound to a step not shown, and a force-stop never has
    # a screen: on 2026-09-29 that refused a real cold restart.
    actions = [dict(action) for action in ACTIONS]
    actions[2] = {"step": actions[2]["step"], "tool": "app_force_stop", "arguments": {},
                  "app_stopped": True}
    story = judge_story([FRAMES[0], FRAMES[1], FRAMES[5]], actions)
    assert story[2]["app_force_stopped"] == [
        {"step": actions[2]["step"], "action": "force-stop the app -- AUA reported it force-stopped the app"}]
    assert all(item["step"] != actions[2]["step"] for item in story[2].get("steps_not_shown", []))


def test_a_press_that_was_never_sent_says_so() -> None:
    actions = [dict(action) for action in ACTIONS]
    actions[4] = {**actions[4], "not_sent": True}
    story = judge_story(FRAMES, actions)
    assert "nothing was pressed" in story[5]["action"]
    assert "nothing was pressed" not in story[4]["action"]


def test_an_action_aua_reported_failed_says_so_where_its_screen_is_missing() -> None:
    actions = [dict(action) for action in ACTIONS]
    actions[2] = {**actions[2], "failed_with": "device"}
    story = judge_story([FRAMES[0], FRAMES[2], FRAMES[5]], actions)
    assert story[2]["steps_not_shown"][0] == {
        "step": 2, "action": "scroll down -- AUA reported this action failed (device)"}


def _capture(title: str, row: str, *, fp: str, arrival: str) -> dict:
    """A post-action capture AUA could not confirm as settled, as a tap returns it."""
    raw = _raw(title, row, fp=fp)
    raw["observation_present"] = True
    raw["arrival"] = {"state": arrival}
    raw["observation_contract"] = {"fingerprint": fp, "reusable": False}
    return raw


def test_a_press_that_changed_nothing_is_unconfirmed_not_loading() -> None:
    """A chip that ignored its tap came back `no_change`. Labelled `loading`, both judges called the
    frames "loading captures" and would not fail the dead chip, though nothing was loading."""
    frames = annotate_judge_frames([
        {"tool": "app_launch_and_analyze", "ref": "E0", "step": None,
         "raw": _raw("Chat", "Suggestion", fp="c0")},
        {"tool": "tap_and_analyze", "ref": "E1", "step": 0,
         "raw": _capture("Chat", "Suggestion", fp="c0", arrival="no_change")},
        {"tool": "tap_and_analyze", "ref": "E2", "step": 1,
         "raw": _capture("Reply", "Suggestion", fp="c2", arrival="loading")},
    ])
    actions = [{"step": 0, "tool": "tap_and_analyze", "arguments": {"text": "Suggestion"}},
               {"step": 1, "tool": "tap_and_analyze", "arguments": {"text": "Suggestion"}}]

    story = judge_story(frames, actions)

    assert story[1].get("unconfirmed") is True and "loading" not in story[1]
    assert story[2].get("loading") is True and "unconfirmed" not in story[2]


def test_each_entry_says_when_its_screen_came_back() -> None:
    """A reply on the very screen its send produced was held not_verified for "within about 30
    seconds" by five of eight votes, because nothing in the evidence carried a clock (2026-12-03)."""
    frames = annotate_judge_frames([
        {"tool": "input_and_analyze", "ref": "E0", "step": 0, "at_s": 9.0,
         "raw": _raw("Chat", "Hello", fp="c0")},
        {"tool": "tap_and_analyze", "ref": "E1", "step": 1, "at_s": 13.6,
         "raw": _raw("Chat", "Hello", "Fine, thanks", fp="c1")},
        {"tool": "tap_and_analyze", "ref": "E2", "step": 2, "raw": _raw("Chat", fp="c2")},
    ])
    actions = [{"step": 0, "tool": "input_and_analyze", "arguments": {"text": "Hello"}},
               {"step": 1, "tool": "tap_and_analyze", "arguments": {"text": "Send"}},
               {"step": 2, "tool": "tap_and_analyze", "arguments": {"text": "Back"}}]

    story = judge_story(frames, actions)

    assert [entry.get("at_s") for entry in story] == [9.0, 13.6, None]
    assert "at_s" not in story[2], "an entry with no clock says nothing rather than a guess"
    decider = _Decider()
    asyncio.run(judge_outcome(decider, goal="g", final_frame=frames[-1], frames=frames[:-1],
                              actions=actions))
    note = decider.seen[0]["context"]["journey_note"]
    assert "`at_s` is when that entry's screen came back" in note
    assert "took at most the difference of their `at_s`" in note
