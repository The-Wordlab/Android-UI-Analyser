"""An accepted press is not a press that worked.

Measured on 2026-12-24: a "jump to the end" button took its accessibility press and ignored it.
The answer said ``ok: true, action_succeeded: true`` and the list had not moved.
"""

from __future__ import annotations

from typing import Any

import pytest

from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import (
    DeviceError,
    InterruptedInputError,
    UnsupportedPlatformCapabilityError,
    UsageError,
)
from android_ui_analyser.mcp_server import _dispatch
from android_ui_analyser.observation_contract import build_observation_contract
from android_ui_analyser.platforms import macos_runtime
from conftest import FakeDevice, make_config
from fake_chat_mac import BODY, PID, WINDOW, WINDOW_ID, ChatMac, engine, node


@pytest.fixture(autouse=True)
def a_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("shutil.which", lambda name: f"/fake/bin/{name}")
    monkeypatch.setattr(macos_runtime.time, "sleep", lambda _s: None)


def newest(eng: Any) -> str:
    return next(el for el in eng.analyze().elements if el.text == "Go to newest").handle


def test_an_ignored_press_is_reported_and_never_repeated_by_itself(tmp_path) -> None:
    mac = ChatMac(top=500)
    mac.press_works = False
    eng = engine(tmp_path, mac)
    result = eng.tap(newest(eng))

    assert result.ok and result.detail == "no-change"
    assert "--mouse" in result.hint and "would do no harm" in result.hint
    assert mac.presses == ["elem_30"] and mac.gestures == [] and mac.top == 500
    contract = build_observation_contract(result.model_dump(mode="json"), command="tap")
    assert contract["action_succeeded"] is None and contract["readiness"] == "unconfirmed"


def test_a_press_that_worked_has_nothing_to_explain(tmp_path) -> None:
    mac = ChatMac(top=500)
    eng = engine(tmp_path, mac)
    result = eng.tap(newest(eng))
    assert result.ok and result.detail is None and mac.top == mac.limit
    assert build_observation_contract(result.model_dump(mode="json"), command="tap")["action_succeeded"] is True


def test_several_steps_do_not_hide_a_last_tap_that_did_nothing(tmp_path) -> None:
    mac = ChatMac(top=500)
    eng = engine(tmp_path, mac)
    worked = eng.do_steps(["tap Go to newest"])
    assert worked.ok and worked.detail == "1 of 1 steps done" and worked.hint is None
    mac.top, mac.press_works = 500, False
    eng.analyze()
    assert eng.do_steps(["tap Go to newest", "see Go to newest"]).hint is None  # the caller checks itself
    ignored = eng.do_steps(["tap Go to newest"])
    assert "nothing to read changed" in ignored.detail and "--mouse" in ignored.hint
    assert mac.presses == ["elem_30"] * 3 and mac.gestures == []


def test_the_mouse_option_clicks_the_middle_of_that_button_once(tmp_path) -> None:
    mac = ChatMac(top=500)
    mac.press_works = False
    eng = engine(tmp_path, mac)
    result = eng.tap(newest(eng), mouse=True)

    assert result.ok and result.detail is None and mac.top == mac.limit
    assert mac.presses == []
    (click,) = mac.gestures
    assert (click["gesture"], click["pid"], click["window_id"]) == ("click", PID, WINDOW_ID)
    assert click["screen"] == [765, 545] and click["window"] == [765, 545 - WINDOW[1]]


def test_a_mouse_click_without_effect_does_not_suggest_another(tmp_path) -> None:
    mac = ChatMac(top=500)
    mac.click_works = False
    eng = engine(tmp_path, mac)
    result = eng.tap(newest(eng), mouse=True)
    assert result.ok and result.detail == "no-change" and "--mouse" not in result.hint
    assert len(mac.gestures) == 1


def test_an_uncertain_mouse_click_is_not_repeated(tmp_path) -> None:
    mac = ChatMac(top=500)
    eng = engine(tmp_path, mac)
    button = newest(eng)
    mac.wheel_reply = b"killed"
    with pytest.raises(InterruptedInputError):
        eng.tap(button, mouse=True)
    assert len(mac.gestures) == 1 and mac.presses == []


def test_a_click_macos_refused_was_not_sent(tmp_path) -> None:
    mac = ChatMac(top=500)
    eng = engine(tmp_path, mac)
    button = newest(eng)
    mac.wheel_reply = b'{"posted": 0, "reason": "the window changed"}'
    with pytest.raises(DeviceError, match="No mouse click was sent: the window changed"):
        eng.tap(button, mouse=True)
    assert mac.presses == []


def test_only_a_plain_button_in_the_clear_is_clicked(tmp_path) -> None:
    mac = ChatMac(top=500)
    mac.extra = [
        node("elem_70", "AXPopUpButton", (300, 300, 80, 30), "Sort", title="Sort",
             identifier="sort", is_actionable=True),
        node("elem_71", "AXButton", (300, 400, 80, 30), "Under", title="Under",
             identifier="under", is_actionable=True),
        node("elem_72", "AXButton", (335, 395, 80, 40), "Over", title="Over",
             identifier="over", is_actionable=True),
        node("elem_73", "AXButton", (400, 615, 80, 60), "Half gone", title="Half gone",
             identifier="gone", is_actionable=True),
    ]
    eng = engine(tmp_path, mac)
    for rid in ("sort", "under", "gone", f"{BODY}.Composer.Field.Inner"):
        with pytest.raises(UsageError) as caught:
            eng.tap(selector={"rid": rid}, mouse=True)
        assert caught.value.code == "unsafe_action_target"
    assert mac.gestures == [] and mac.presses == []


def test_mcp_reaches_the_same_click(tmp_path) -> None:
    mac = ChatMac(top=500)
    eng = engine(tmp_path, mac)
    button = newest(eng)
    assert _dispatch(eng, "tap_and_analyze", {"id": button, "mouse": True})["ok"]
    assert [gesture["gesture"] for gesture in mac.gestures] == ["click"]
    with pytest.raises(UsageError):
        _dispatch(eng, "tap_and_analyze", {"point": [5, 5], "mouse": True})


def test_other_platforms_refuse_the_option_and_keep_their_answers() -> None:
    device = FakeDevice(
        hierarchy_xml='<hierarchy><node class="android.widget.Button" text="Still" '
        'clickable="true" enabled="true" bounds="[0,200][400,300]"/></hierarchy>'
    )
    eng = Engine(make_config(memory={"enabled": False}), device=device)
    with pytest.raises(UnsupportedPlatformCapabilityError, match="ui.mouse_click"):
        eng.tap(selector={"text": "Still"}, mouse=True, observe=False)
    assert not [name for name, _ in device.calls if name.startswith("click")]
    result = eng.tap(selector={"text": "Still"})
    assert result.ok and result.detail is None
    assert [name for name, _ in device.calls if name.startswith("click")]
