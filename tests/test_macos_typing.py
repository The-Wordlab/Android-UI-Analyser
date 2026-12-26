"""Typing into a Mac field from inside AuA: the right field, once, and read back."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from android_ui_analyser.errors import DeviceError, InterruptedInputError, UsageError
from android_ui_analyser.platforms import macos_runtime, macos_tree, macos_typing
from android_ui_analyser.platforms.macos_typing import Typist
from test_macos_direct import PID, FakeHost, Node, host, runtime  # noqa: F401
from test_macos_platform import mac  # noqa: F401


class Keyboard:
    """Pretend events. What is posted arrives in the field that has the focus."""

    def __init__(self, fake: FakeHost, field: Node) -> None:
        self.fake, self.field, self.keys, self.deaf, self.shape = fake, field, [], False, str
        self.all = False
        field.values.update(AXWindow=fake.window, AXSelectedTextRange=None)
        fake.focused = field  # type: ignore[attr-defined]
        plain, change = fake.application, fake.set

        def application(pid: int) -> Node:
            node = plain(pid)
            node.values["AXFocusedUIElement"] = fake.focused  # type: ignore[attr-defined]
            return node

        def put(node: Node, name: str, value: Any) -> None:
            change(node, name, value)
            if name == "AXFocused" and value:
                fake.focused = node  # type: ignore[attr-defined]

        fake.application, fake.set = application, put  # type: ignore[method-assign]
        fake.ax = SimpleNamespace(  # type: ignore[assignment]
            kAXValueCFRangeType=4, AXValueCreate=lambda kind, pair: pair, AXValueGetValue=lambda v, kind, _: (True, v),
        )
        fake._quartz = SimpleNamespace(
            CGEventCreateKeyboardEvent=lambda source, code, down: {"code": code, "down": down},
            CGEventSetFlags=lambda event, flags: event.update(flags=flags),
            CGEventKeyboardSetUnicodeString=lambda event, size, text: event.update(text=text),
        )

    def post(self, pid: int, event: dict[str, Any]) -> None:
        assert pid == PID and event["flags"] == 0
        if not event["down"]:
            return
        self.keys.append(event.get("text", event["code"]))
        if "text" in event and not self.deaf:
            old, chosen = self.field.values.get("AXValue") or "", self.field.values["AXSelectedTextRange"]
            raw = old.encode("utf-16-le")
            start, length = chosen or (len(raw) // 2, 0)
            new = (raw[: 2 * start] + event["text"].encode("utf-16-le") + raw[2 * (start + length):]).decode("utf-16-le")
            end = start + len(event["text"].encode("utf-16-le")) // 2
            self.field.values.update(AXValue=self.shape(new), AXSelectedTextRange=(end, 0))
        elif event["code"] == 51 and not self.deaf and self.field.values.get("AXSelectedTextRange", (0, 0))[1]:
            self.field.values.update(AXValue="", AXSelectedTextRange=(0, 0))


@pytest.fixture
def board(host: FakeHost, monkeypatch: pytest.MonkeyPatch) -> Keyboard:  # noqa: F811
    found = Keyboard(host, host.email)
    monkeypatch.setattr(Typist, "_poster", lambda self: found.post)
    monkeypatch.setattr(macos_typing, "until", lambda check, seconds: check())
    monkeypatch.setattr(macos_runtime, "until", lambda check, seconds: check())
    return found


def test_text_replaces_or_follows_what_is_there(board: Keyboard, host: FakeHost) -> None:  # noqa: F811
    hands = Typist(host)
    assert hands.type(PID, host.window, "سلام, a line that is longer than one event", clear=True)
    assert host.email.values["AXValue"] == "سلام, a line that is longer than one event" and len(board.keys) == 3
    assert hands.type(PID, host.window, "!", clear=False) and host.email.values["AXValue"].endswith("event!")
    host.email.values.update(AXValue="ab👋cd", AXSelectedTextRange=(4, 0))
    assert hands.type(PID, host.window, "-", clear=False)  # at the cursor, not over the text
    assert host.email.values["AXValue"] == "ab👋-cd"


@pytest.mark.parametrize("text", ["two\nlines", "a\tb", ""])
def test_a_line_break_is_never_sent_as_a_key(board: Keyboard, host: FakeHost, text: str) -> None:  # noqa: F811
    assert Typist(host).type(PID, host.window, text, clear=True) is False and board.keys == []


def test_nothing_is_typed_into_a_password_another_window_or_a_button(board: Keyboard, host: FakeHost) -> None:  # noqa: F811
    hands = Typist(host)
    host.email.values["AXWindow"] = host.other
    assert hands.type(PID, host.window, "x", clear=True) is False
    host.focused = host.go  # type: ignore[attr-defined]
    host.go.values["AXWindow"] = host.window
    assert hands.type(PID, host.window, "x", clear=True) is False
    host.secret.values["AXWindow"] = host.window
    host.focused = host.secret  # type: ignore[attr-defined]
    with pytest.raises(DeviceError) as caught:
        hands.type(PID, host.window, "x", clear=True)
    assert caught.value.code == "os_password_refused" and board.keys == []


def test_a_field_that_shows_nothing_is_a_doubt_and_one_that_reshapes_is_not(board: Keyboard, host: FakeHost) -> None:  # noqa: F811
    board.deaf = True
    with pytest.raises(InterruptedInputError):
        Typist(host).type(PID, host.window, "555", clear=True)
    assert board.keys == ["555"], "never typed twice"
    board.deaf, board.shape = False, lambda text: f"({text})"
    assert Typist(host).type(PID, host.window, "555", clear=True)


def test_a_click_that_moves_no_cursor_types_nothing(board: Keyboard, runtime, host: FakeHost) -> None:  # noqa: F811
    runtime.input_text(120, 112, "Ada")
    assert host.email.values["AXValue"] == "Ada"
    board.keys.clear()
    with pytest.raises(UsageError) as caught:
        runtime.input_text(60, 35, "Bea")  # a button; the cursor stays in the field
    assert "Nothing was typed" in caught.value.message
    assert board.keys == [] and host.email.values["AXValue"] == "Ada"


def test_plain_keys_go_to_the_focus_and_page_keys_only_where_they_move(board: Keyboard, host: FakeHost) -> None:  # noqa: F811
    hands = Typist(host)
    assert hands.press(PID, host.window, "return") and board.keys == [36]
    assert hands.press(PID, host.window, "f13") is False
    assert hands.press(PID, host.window, "9") and board.keys == [36, "9"]
    host.go.values["AXWindow"] = host.window
    host.focused = host.go  # type: ignore[attr-defined]
    assert hands.press(PID, host.window, "pagedown") is False and board.keys == [36, "9"]


def test_no_key_lands_in_what_the_user_is_typing(board: Keyboard, host: FakeHost, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(host, "front", lambda: PID)
    monkeypatch.setattr(host, "idle_seconds", lambda: 0.05)
    with pytest.raises(DeviceError) as busy:
        Typist(host).press(PID, host.window, "9")
    assert busy.value.code == "macos_user_busy" and board.keys == []


def test_a_field_is_emptied_and_a_list_never_is(board: Keyboard, runtime, host: FakeHost) -> None:  # noqa: F811
    runtime.clear_text()
    assert host.email.values["AXValue"] == "" and board.keys == [51]
    rows = Node("AXOutline", box=(20, 170, 200, 100), AXWindow=host.window)
    host.focused = rows  # type: ignore[attr-defined]
    for act in (runtime.clear_text, lambda: runtime.send_text("x")):
        with pytest.raises(UsageError):
            act()
    assert board.keys == [51]


def test_text_that_arrives_changed_is_a_doubt(board: Keyboard, host: FakeHost) -> None:  # noqa: F811
    board.shape = lambda text: text[:3]
    with pytest.raises(InterruptedInputError):
        Typist(host).type(PID, host.window, "Adalbert", clear=True)


def test_line_breaks_go_in_as_text_or_not_at_all(board: Keyboard, runtime, host: FakeHost) -> None:  # noqa: F811
    with pytest.raises(UsageError):
        runtime.send_text("two\nlines")
    host.email.values["AXRole"] = "AXTextArea"
    plain = host.set

    def put(node: Node, name: str, value: Any) -> None:
        if name == "AXSelectedText":
            node.values["AXValue"] = value
        else:
            plain(node, name, value)

    host.set = put  # type: ignore[method-assign]
    runtime.send_text("two\nlines")
    assert host.email.values["AXValue"] == "two\nlines" and board.keys == []


def test_clearing_empties_only_the_field_that_was_clicked(board: Keyboard, runtime, host: FakeHost) -> None:  # noqa: F811
    runtime.click(60, 35)  # a button; the cursor stays in the field
    with pytest.raises(UsageError):
        runtime.clear_text()
    assert host.email.values["AXValue"] == "a@b.test" and board.keys == []
    runtime.click(120, 112)
    runtime.clear_text()
    assert host.email.values["AXValue"] == ""


@pytest.mark.parametrize("shown,outcome", [("two\nlines\n", "typed"), ("something else", "doubt"), (None, "nothing")])
def test_line_breaks_put_in_as_text_are_judged_by_what_the_field_shows(board, host, shown, outcome) -> None:  # noqa: F811
    host.email.values["AXRole"] = "AXTextArea"
    plain = host.set
    host.set = lambda node, name, value: (  # type: ignore[method-assign]
        node.values.update(AXValue=shown) if name == "AXSelectedText" and shown else plain(node, name, value)
        if name != "AXSelectedText" else None
    )
    hands = Typist(host)
    if outcome == "doubt":
        with pytest.raises(InterruptedInputError):
            hands.type(PID, host.window, "two\nlines", clear=True)
    else:
        assert hands.type(PID, host.window, "two\nlines", clear=True) is (outcome == "typed")


def test_a_text_with_a_name_shows_what_is_written() -> None:
    def shown(**parts: str) -> tuple[str | None, str | None]:
        node = {"ax_role": "AXStaticText", "role_description": "text", **parts}
        element = macos_tree._element(node, (0, 0, 9, 9), "app")
        assert element is not None
        return element.text, element.content_desc

    assert shown(label="Result", description="Result", value="42") == ("42", "Result")
    assert shown(label="42", value="42") == ("42", None)
    assert shown(label="Result", description="Result") == ("Result", None)
