"""``aua do``: several plain steps, one call, one screen back."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from android_ui_analyser import journal
from android_ui_analyser.engine import Engine
from android_ui_analyser.engine_quick import QuickStep, parse_quick_step
from android_ui_analyser.errors import ElementNotFoundError, SelectorNotFoundError, UsageError
from android_ui_analyser.schema import ActionResult, Element, HasResult
from conftest import FakeDevice, make_config


@pytest.mark.parametrize("line,step", [
    ("tap Continue", QuickStep("tap", "Continue")),
    ("Click 'Sign in'", QuickStep("tap", "Sign in")),
    ("type Ada into Name", QuickStep("type", "Ada", "Name")),
    ("type go into town into Plan", QuickStep("type", "go into town", "Plan")),
    ('type "walk into the bar"', QuickStep("type", "walk into the bar")),
    ('type "a into b" into rid:note', QuickStep("type", "a into b", "rid:note")),
    ("type hello", QuickStep("type", "hello")),
    ("menu File > Export…", QuickStep("menu", "File > Export…")),
    ("back", QuickStep("key", "back")),
    ("wait gone Loading", QuickStep("wait gone", "Loading")),
    ("scroll to Billing", QuickStep("scroll to", "Billing")),
    ("scroll bottom", QuickStep("scroll", "bottom")),
    ("turn off Loud music", QuickStep("turn off", "Loud music")),
    ("pick Dark green in Color", QuickStep("pick", "Dark green", "Color")),
    ("set Level to 7", QuickStep("set", "7", "Level")),
    ("open example.com/a in Work", QuickStep("open", "example.com/a", "Work")),
    ("open Notes in Colour", QuickStep("open", "Notes in Colour")),
    ("open settings:displays", QuickStep("open", "settings:displays")),
])
def test_steps_read_like_words(line: str, step: QuickStep) -> None:
    assert parse_quick_step(line) == step


@pytest.mark.parametrize("line", ["", "tap", "fly away", "scroll sideways", "type"])
def test_a_step_that_cannot_be_read_explains_the_words(line: str) -> None:
    with pytest.raises(UsageError) as caught:
        parse_quick_step(line)
    assert "tap X" in str(caught.value.hint)


def _element(number: int, kind: str, text: str) -> Element:
    return Element(id=number, type=kind, text=text, bounds=(0, 0, 9, 9), center=(4, 4),
                   handle="el:" + str(number) * 32)


FORM = [_element(1, "StaticText", "Name"), _element(2, "TextField", "Name"), _element(3, "Button", "New")]


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Any:
    eng = Engine(make_config(), device=FakeDevice())
    calls: list[tuple[str, Any]] = []
    eng_type = type(eng)

    def note(name: str) -> Any:
        def act(self: Engine, *args: Any, **kwargs: Any) -> ActionResult:
            calls.append((name, args or kwargs))
            return ActionResult(ok=True, action=name)
        return act

    for name in ("open_link", "tap", "input_text", "menu", "key"):
        monkeypatch.setattr(eng_type, name, note(name))
    monkeypatch.setattr(eng_type, "analyze", lambda self, **kw: SimpleNamespace(elements=FORM))
    monkeypatch.setattr(eng_type, "_observe", lambda self, result, *rest, **kw: result)
    eng.calls = calls  # type: ignore[attr-defined]
    return eng


def test_steps_run_in_order_without_a_screen_in_between(engine: Any) -> None:
    done = engine.do_steps(["open notes", "tap New", "type Ada into Name", "key save"])
    assert done.ok and done.detail == "4 of 4 steps done"
    assert [name for name, _ in engine.calls] == ["open_link", "tap", "input_text", "key"]
    assert engine.calls[2][1] == {"text": "Ada", "element_id": "el:" + "2" * 32, "observe": False}


def test_everything_is_read_and_judged_before_the_first_step(engine: Any) -> None:
    with pytest.raises(UsageError):
        engine.do_steps(["tap New", "fly away"])
    with pytest.raises(UsageError) as caught:
        engine.do_steps(["tap New", "tap Delete account"])
    assert caught.value.code == "destructive_step_refused" and engine.calls == []
    assert engine.do_steps(["tap Delete account"], allow_destructive=True).ok


def test_it_stops_at_the_first_failure_and_never_repeats_typed_text(engine: Any, monkeypatch) -> None:
    from android_ui_analyser import engine_quick

    monkeypatch.setattr(engine_quick, "_APPEAR_S", 0.0)

    def missing(self: Engine, **kwargs: Any) -> None:
        raise ElementNotFoundError("no such button")

    monkeypatch.setattr(type(engine), "tap", missing)
    monkeypatch.setattr(engine_quick, "_FIRST_S", 0.0)
    done = engine.do_steps(["key find", "tap Next", "type my secret into Name"])
    assert not done.ok and [name for name, _ in engine.calls] == ["key"]
    assert done.detail == (
        "stopped at step 2 of 3 (tap Next): no such button. Not run: type … into Name"
    )


@pytest.mark.parametrize("missing", [ElementNotFoundError, SelectorNotFoundError])
def test_a_step_waits_for_what_the_step_before_brings_up(engine: Any, monkeypatch, missing: Any) -> None:
    from android_ui_analyser import engine_quick

    monkeypatch.setattr(engine_quick.time, "sleep", lambda seconds: None)
    tries = []

    def late(self: Engine, **kwargs: Any) -> ActionResult:
        tries.append(1)
        if len(tries) < 3:
            raise missing("not yet")
        return ActionResult(ok=True, action="tap")

    monkeypatch.setattr(type(engine), "tap", late)
    assert engine.do_steps(["tap Next"]).ok and len(tries) == 3


def test_wait_and_see_check_the_screen(engine: Any, monkeypatch) -> None:
    monkeypatch.setattr(type(engine), "has", lambda self, text, **kw: HasResult(found=text == "Saved"))
    assert engine.do_steps(["see Saved", "wait gone Loading"]).ok
    assert "'Paid' is not on the screen" in engine.do_steps(["see Paid"]).detail


@pytest.mark.parametrize("cmd", ["do", "do_steps", "do_and_analyze"])
def test_what_is_typed_never_reaches_the_journal(cmd: str) -> None:
    kept = json.dumps(journal.redact_args({"steps": ["type hunter2 into Password"]}, cmd=cmd))
    assert "hunter2" not in kept


def test_a_switch_is_pressed_only_when_it_stands_the_other_way(engine: Any, monkeypatch) -> None:
    state = {"on": False}
    kind = type(engine)

    def look(self: Engine, **how: Any) -> Element:
        return _element(5, "CheckBox", "Loud").model_copy(update={"checkable": True, "checked": state["on"]})

    def press(self: Engine, *args: Any, **kwargs: Any) -> ActionResult:
        engine.calls.append(("tap", args))
        state["on"] = not state["on"]
        return ActionResult(ok=True, action="tap")

    monkeypatch.setattr(kind, "resolve_selector", look)
    monkeypatch.setattr(kind, "tap", press)
    assert engine.do_steps(["turn on Loud", "turn on Loud"]).ok and state["on"] and len(engine.calls) == 1
    assert engine.do_steps(["turn off Loud"]).ok and not state["on"]
    monkeypatch.setattr(kind, "resolve_selector", lambda self, **how: _element(3, "Button", "New"))
    assert "is not a switch" in engine.do_steps(["turn on New"]).detail


def test_a_choice_that_deletes_needs_permission_and_a_set_value_is_not_repeated(engine: Any) -> None:
    with pytest.raises(UsageError):
        engine.do_steps(["pick Delete all in Actions"])
    assert str(parse_quick_step("set PIN to 1234")) == "set PIN to …"


def test_a_field_is_found_by_its_name_whatever_is_typed_in_it(engine: Any, monkeypatch) -> None:
    form = [
        _element(1, "StaticText", "Name"),
        _element(2, "TextField", "Ada").model_copy(update={"content_desc": "Name"}),
        _element(4, "TextField", "Name").model_copy(update={"content_desc": "Notes"}),
    ]
    monkeypatch.setattr(type(engine), "analyze", lambda self, **kw: SimpleNamespace(elements=form))
    assert engine.do_steps(["type Bea into Name"]).ok
    assert engine.calls[0][1]["element_id"] == "el:" + "2" * 32


def test_scroll_to_looks_both_ways(engine: Any, monkeypatch) -> None:
    ways: list[str] = []

    def scroll_to(self: Engine, name: str, *, direction: str, **more: Any) -> ActionResult:
        ways.append(direction)
        return ActionResult(ok=direction == "down", action="scroll-to")

    monkeypatch.setattr(type(engine), "scroll_to", scroll_to)
    assert engine.do_steps(["scroll to Billing"]).ok and ways == ["up", "down"]


def test_text_never_goes_to_a_caption_or_a_password(engine: Any, monkeypatch) -> None:
    from android_ui_analyser import engine_quick

    monkeypatch.setattr(engine_quick, "_FIRST_S", 0.0)
    form = [_element(1, "StaticText", "Secret"), _element(3, "Button", "New")]
    monkeypatch.setattr(type(engine), "analyze", lambda self, **kw: SimpleNamespace(elements=form))
    assert "no text field is called 'Secret'" in engine.do_steps(["type x into Secret"]).detail
    form.append(_element(4, "SecureTextField", "Secret").model_copy(update={"password": True}))
    assert "is a password field" in engine.do_steps(["type x into Secret"]).detail
    assert engine.calls == []


@pytest.mark.parametrize("line", [
    "tap Send", "tap Move to Trash", "tap Empty Trash", "tap Quit", "tap Discard", "double-click Delete",
    "tap rid:delete_btn", "tap rid:deleteButton", "tap Löschen", "tap حذف", "pick Remove in Actions", "hold Pay now",
])
def test_steps_that_end_send_or_delete_ask_first(engine: Any, line: str) -> None:
    with pytest.raises(UsageError) as caught:
        engine.do_steps(["key find", line])
    assert caught.value.code == "destructive_step_refused" and engine.calls == []


@pytest.mark.parametrize("line", ["tap Posts", "tap Deleted files", "tap Paperback", "tap Sender"])
def test_words_that_only_look_alike_do_not(engine: Any, line: str) -> None:
    assert engine.do_steps([line]).ok


def test_what_the_button_really_says_decides(engine: Any, monkeypatch) -> None:
    pressed: list[str] = []

    def tap(self: Engine, *args: Any, _before_input: Any = None, **kwargs: Any) -> ActionResult:
        _before_input(_element(9, "Button", "Delete account"))
        pressed.append("yes")
        return ActionResult(ok=True, action="tap")

    monkeypatch.setattr(type(engine), "tap", tap)
    done = engine.do_steps(["tap account"])
    assert not done.ok and "'delete'" in done.detail and pressed == []
    assert engine.do_steps(["tap account"], allow_destructive=True).ok and pressed == ["yes"]


@pytest.mark.parametrize("kind,key,safe", [
    ("TextField", "return", True), ("TextArea", "return", False), ("Table", "return", False),
    ("TextField", "delete", True), ("Table", "delete", False), ("Table", "cmd+delete", False),
    ("Table", "tab", True), ("TextArea", "down", True), ("WebArea", "return", False),
    ("ScrollArea", "delete", False), ("android.widget.EditText", "return", True),
    ("SecureTextField", "return", True), ("MultiAutoCompleteTextView", "delete", True),
    # One letter can delete or send in a web app. Digits and sums are for calculators.
    ("WebArea", "#", False), ("WebArea", "e", False), ("Table", "shift+3", False), ("TextField", "e", True),
    ("WebArea", "9", True), ("WebArea", "+", True), ("WebArea", "=", True), ("Table", "cmd+s", True),
])
def test_return_and_delete_depend_on_where_the_cursor_is(engine: Any, monkeypatch, kind, key, safe) -> None:
    focused = _element(7, kind, "x").model_copy(update={"focused": True})
    monkeypatch.setattr(type(engine), "analyze", lambda self, **kw: SimpleNamespace(elements=[focused]))
    done = engine.do_steps([f"key {key}"])
    assert done.ok is safe and bool(engine.calls) is safe


def test_text_without_a_field_only_adds_and_a_failed_input_is_no_success(engine: Any, monkeypatch) -> None:
    focused = _element(7, "TextArea", "A long letter").model_copy(update={"focused": True})
    monkeypatch.setattr(type(engine), "analyze", lambda self, **kw: SimpleNamespace(elements=[focused, *FORM]))
    sent: list[Any] = []
    monkeypatch.setattr(engine.device, "send_text", lambda text, *, clear=True: sent.append((text, clear)), raising=False)
    assert engine.do_steps(["type Thanks"]).ok and sent == [("Thanks", False)]
    monkeypatch.setattr(type(engine), "input_text", lambda self, **kw: ActionResult(ok=False, action="input"))
    assert "does not show the text" in engine.do_steps(["type Ada into Name"]).detail


def test_an_id_is_judged_by_its_own_name_and_never_by_the_package(engine: Any) -> None:
    from android_ui_analyser.engine_quick import _Guard

    guard, step = _Guard(engine, False), QuickStep("tap", "it")
    calm = _element(9, "Button", "").model_copy(update={"text": None})
    for name in ("com.example.post:id/ok", "com.example.transfer:id/post_title", "com.example.a:id/report"):
        guard.element(step, calm.model_copy(update={"resource_id": name}))
    with pytest.raises(UsageError):
        guard.element(step, calm.model_copy(update={"resource_id": "com.example.a:id/deleteButton"}))
    guard.element(step, calm.model_copy(update={"resource_id": "com.example.a:id/send", "text": "Next"}))
    assert engine.do_steps(["tap rid:post_title", "tap Find and Replace…", "tap Block quote"]).ok


@pytest.mark.parametrize("key", ["search", "KEYCODE_ENTER", "keycode_del", "66"])
def test_a_key_by_any_name_is_judged_the_same(engine: Any, monkeypatch, key: str) -> None:
    focused = _element(7, "TextArea" if "del" not in key else "Table", "x").model_copy(update={"focused": True})
    monkeypatch.setattr(type(engine), "analyze", lambda self, **kw: SimpleNamespace(elements=[focused]))
    assert not engine.do_steps([f"key {key}"]).ok and engine.calls == []


def test_space_does_not_press_a_dangerous_button_that_has_the_focus(engine: Any, monkeypatch) -> None:
    button = _element(7, "Button", "Delete all").model_copy(update={"focused": True})
    monkeypatch.setattr(type(engine), "analyze", lambda self, **kw: SimpleNamespace(elements=[button]))
    assert not engine.do_steps(["key space"]).ok
    calm = button.model_copy(update={"text": "Play"})
    monkeypatch.setattr(type(engine), "analyze", lambda self, **kw: SimpleNamespace(elements=[calm]))
    assert engine.do_steps(["key space"]).ok


def test_the_control_of_a_choice_is_judged_too(engine: Any) -> None:
    with pytest.raises(UsageError):
        engine.do_steps(["pick Yes in Delete"])
    assert engine.calls == []


def test_an_id_is_searched_for_every_risky_word(engine: Any, monkeypatch) -> None:
    from android_ui_analyser.engine_quick import _Guard

    guard, step = _Guard(engine, False), QuickStep("tap", "it")
    for name in ("post_delete", "btn_submit_delete", "discard_and_delete", "checkout_pay", "btn_logout", "signOut"):
        with pytest.raises(UsageError):
            guard.identifier(step, f"com.example.a:id/{name}")
    nameless = _element(7, "Button", "").model_copy(
        update={"text": None, "focused": True, "resource_id": "com.example.a:id/delete_btn"}
    )
    monkeypatch.setattr(type(engine), "analyze", lambda self, **kw: SimpleNamespace(elements=[nameless]))
    for key in ("space", "dpad_center", "KEYCODE_DPAD_CENTER", "23"):
        assert not engine.do_steps([f"key {key}"]).ok
    assert engine.calls == []


def test_a_place_only_for_the_user_ends_the_steps(engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def opened(self: Engine, *args: Any, **kwargs: Any) -> ActionResult:
        return ActionResult(ok=True, action="open-link", detail="Settings is open.", not_for_agents=True)

    monkeypatch.setattr(type(engine), "open_link", opened)
    alone = engine.do_steps(["open settings:displays"])
    assert alone.ok and "Settings is open." in alone.detail and "not_for_agents" not in alone.model_dump()
    more = engine.do_steps(["open settings:displays", "tap New"])
    assert not more.ok and "step 2 of 2" in more.detail and "left the screen to the user" in more.detail
    # A step that names its own destination does not land in the place before it.
    assert engine.do_steps(["open settings:displays", "open Notes"]).ok
    assert engine.calls == []


def test_without_a_target_it_says_so_and_not_that_a_step_may_have_run(engine: Any) -> None:
    def gone(on: bool) -> None:
        raise UsageError("no target", code="no_target", hint="name one")

    engine.device.hold_window = gone
    with pytest.raises(UsageError) as caught:
        engine.do_steps(["tap New"])
    assert caught.value.code == "no_target" and caught.value.hint == "name one"
    assert engine.calls == []


def test_a_first_step_that_has_no_target_says_so_too(engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def nowhere(self: Engine, *args: Any, **kwargs: Any) -> None:
        raise UsageError("name the app", code="no_target")

    monkeypatch.setattr(type(engine), "has", nowhere)
    with pytest.raises(UsageError) as caught:
        engine.do_steps(["see Harbour", "tap New"])
    assert caught.value.code == "no_target"
    # A step before it did run, so the answer has to say how far it got.
    later = engine.do_steps(["tap New", "see Harbour"])
    assert not later.ok and "step 2 of 2" in later.detail


def test_an_address_for_auas_own_browser_is_told_where_it_goes() -> None:
    from typer.testing import CliRunner

    from android_ui_analyser.cli import app

    ran = CliRunner().invoke(app, [
        "--platform", "web", "session", "start", "--goal", "x", "--url", "http://127.0.0.1:9/",
    ])
    assert ran.exit_code != 0 and "--serial URL" in ran.output


def test_text_waits_for_the_field_that_the_step_before_opened(engine: Any, monkeypatch) -> None:
    field = _element(7, "EditText", "Search")
    frames = [[field], [field], [field.model_copy(update={"focused": True})]]
    monkeypatch.setattr(type(engine), "analyze", lambda self, **kw: SimpleNamespace(
        elements=frames.pop(0) if len(frames) > 1 else frames[0]))
    sent: list[str] = []
    monkeypatch.setattr(engine.device, "send_text", lambda text, *, clear=True: sent.append(text), raising=False)
    assert engine.do_steps(["tap New", "type battery"]).ok and sent == ["battery"]


@pytest.mark.parametrize("lands", [True, False])
def test_text_goes_into_the_tapped_field_where_no_cursor_is_reported(engine: Any, monkeypatch, lands: bool) -> None:
    monkeypatch.setattr(type(engine.platform), "reports_focus", False)
    monkeypatch.setattr("android_ui_analyser.engine_quick.time.sleep", lambda _: None)
    clock = iter(range(10_000))
    monkeypatch.setattr("android_ui_analyser.engine_quick.time.monotonic", lambda: next(clock) / 10)
    shown = [_element(7, "TextField", "Search"), _element(3, "Button", "New")]
    monkeypatch.setattr(type(engine), "analyze", lambda self, **kw: SimpleNamespace(elements=list(shown)))
    monkeypatch.setattr(type(engine), "_resolve_action_key", lambda self, key: shown[0])
    monkeypatch.setattr(type(engine), "resolve_selector", lambda self, **kw: shown[1])
    sent: list[tuple[str, bool]] = []

    def send(text: str, *, clear: bool = True) -> None:
        sent.append((text, clear))
        if lands:
            shown[0] = _element(7, "TextField", text)

    monkeypatch.setattr(engine.device, "send_text", send, raising=False)
    result = engine.do_steps(["tap Search", "type battery"])
    assert result.ok is lands and sent == [("battery", False)]  # typed once, and nothing was cleared
    if not lands:
        assert "no text field shows the text" in result.detail and result.hint
    # What was tapped is no field, or nothing was tapped: then nothing says where the text belongs.
    sent.clear()
    for steps in (["tap New", "type battery"], ["type battery"]):
        refused = engine.do_steps(steps)
        assert not refused.ok and "into Message" in refused.hint and sent == []


def test_a_failed_step_does_not_claim_that_something_was_sent(engine: Any, monkeypatch) -> None:
    def observed(self: Engine, result: ActionResult, *rest: Any, **kw: Any) -> ActionResult:
        result.note = "Action dispatched. The destination is unconfirmed."
        return result

    monkeypatch.setattr(type(engine), "_observe", observed)
    monkeypatch.setattr(type(engine), "has", lambda self, *_, **__: SimpleNamespace(found=False))
    first = engine.do_steps(["see Nowhere"])
    assert not first.ok and first.note is None and first.hint is None
    later = engine.do_steps(["tap New", "see Nowhere"])
    assert not later.ok and later.note == "Steps before it are done. Do not repeat them."
