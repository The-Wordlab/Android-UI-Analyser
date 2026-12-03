from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from experiments.aua_controller.action_evidence import judge_action_history, resolved_action_target


def frame(label):
    return {"screen": {"width": 100, "height": 200},
            "meta": {"fingerprint": "screen-" + label},
            "elements": [{"id": "el:reused", "text": label, "type": "Button",
                          "resource_id": "menu_action", "bounds": [0, 0, 80, 40]}]}


def test_reused_handle_resolves_from_each_preceding_frame_in_action_order():
    initial = frame("Pin")
    records = [{"step": step, "tool": "tap_and_analyze", "arguments": {"id": "el:reused"},
                "executed": True, "evidence_ref": f"E{step + 1:04d}",
                "resolved_target": {"text": "untrusted replacement"}, "result": frame(next_label)}
               for step, next_label in enumerate(("Unpin", "Save", "Done"))]
    original = copy.deepcopy(records)
    actions = judge_action_history(records, initial)
    assert [action["step"] for action in actions] == [0, 1, 2]
    assert [action["resolved_target"]["text"] for action in actions] == ["Pin", "Unpin", "Save"]
    assert [action["resolved_target"]["source_evidence_ref"] for action in actions] == ["E0000", "E0001", "E0002"]
    assert all(action["arguments"] == {"id": "el:reused"} for action in actions)
    assert records == original


@pytest.mark.parametrize("case", ["stale", "missing", "duplicate", "receipt", "wrong_tool"])
def test_unverified_target_is_never_guessed(case):
    previous = frame("Pin")
    tool = "tap_and_analyze"
    if case == "stale":
        previous["stale"] = True
    elif case == "missing":
        previous["elements"] = []
    elif case == "duplicate":
        previous["elements"].append(copy.deepcopy(previous["elements"][0]))
    elif case == "receipt":
        previous = {"ok": True}
    else:
        tool = "session_finish"
    assert resolved_action_target(tool, {"id": "el:reused", "text": "model claim"}, previous) is None


def test_receipt_breaks_binding_and_unexecuted_actions_are_not_reported():
    records = [
        {"step": 0, "tool": "read", "executed": False, "result": {"ok": False}},
        {"step": 1, "tool": "tap", "executed": True, "arguments": {"id": "el:reused"},
         "result": frame("Save")},
    ]
    actions = judge_action_history(records, frame("Pin"))
    assert [action["step"] for action in actions] == [1]
    assert "resolved_target" not in actions[0]


def test_password_text_is_not_copied_and_semantics_are_bounded():
    previous = frame("secret")
    previous["elements"][0].update({"password": True, "content_desc": "x" * 500})
    target = resolved_action_target("input", {"id": "el:reused"}, previous)
    assert "text" not in target
    assert len(target["content_desc"]) == 200


def test_a_press_aua_refused_before_sending_is_marked_not_sent():
    """Live, a launchpad's rotating subtitle expired the back arrow's id between the read and
    the press. AUA sent nothing (`element_not_found`, "No action was sent") and the next press
    by resource id left the tool. The journal still said `executed`, so the judge was told
    back had been pressed and the launchpad stayed, and one vote failed a working back."""
    refused = {"ok": False, "error": {
        "code": "element_not_found",
        "message": "could not establish a unique current element for handle 'el:reused'",
        "hint": "No action was sent. The element may be absent or changed.",
        "observation_present": True, "observation": frame("Launchpad")}}
    records = [
        {"step": 0, "tool": "tap_and_analyze", "executed": True, "arguments": {"id": "el:reused"},
         "result": refused, "evidence_ref": "E0001"},
        {"step": 1, "tool": "tap_and_analyze", "executed": True, "arguments": {"id": "el:reused"},
         "result": frame("Grid"), "evidence_ref": "E0002"},
    ]
    actions = judge_action_history(records, frame("Launchpad"))
    assert [action.get("not_sent") for action in actions] == [True, None]


def test_an_action_aua_reported_failed_is_marked_with_its_code():
    """Live on 2026-12-02 a scroll failed when UiAutomator2 restarted mid-swipe, and the model
    scrolled again. The judge was told the failed scroll was done, read the unchanged screen
    after it as its result, and one vote refused a criterion the retry had proved."""
    device = {"error": {"code": "device", "message": "device operation 'swipe' failed after reconnect"}}
    ran_out = {"ok": False, "error": {"code": "wait_timeout"}}
    records = [
        {"step": 0, "tool": "scroll_and_analyze", "executed": True, "arguments": {"direction": "right"},
         "result": device},
        {"step": 1, "tool": "wait_and_analyze", "executed": True, "arguments": {"for_": "Edit"},
         "result": ran_out},
        {"step": 2, "tool": "scroll_and_analyze", "executed": True, "arguments": {"direction": "right"},
         "result": frame("Edit"), "evidence_ref": "E0003"},
    ]
    actions = judge_action_history(records, frame("Animate"))
    assert [action.get("failed_with") for action in actions] == ["device", None, None], (
        "a wait that ran out is what it found, not a failed action")


def test_a_force_stop_aua_reported_is_marked_app_stopped():
    """A force-stop leaves no screen, so the judge only learns of it from the action. Live, a
    skeptical vote read a real cold restart as unproven because step 13 was "not shown"."""
    records = [
        {"step": 0, "tool": "app_force_stop", "executed": True, "arguments": {},
         "result": {"ok": True, "action": "app-stop", "detail": "com.example"}, "evidence_ref": None},
        {"step": 1, "tool": "app_force_stop", "executed": True, "arguments": {},
         "result": {"ok": False, "error": {"code": "device"}}, "evidence_ref": None},
        {"step": 2, "tool": "tap_and_analyze", "executed": True, "arguments": {"text": "Grid"},
         "result": {"ok": True, "action": "app-stop"}, "evidence_ref": "E0002"},
    ]
    actions = judge_action_history(records, frame("Launchpad"))
    assert [action.get("app_stopped") for action in actions] == [True, None, None]
