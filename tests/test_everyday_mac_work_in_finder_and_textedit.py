"""Faults found while using Finder and TextEdit behind another app."""

from __future__ import annotations

from typing import Any

import pytest

from android_ui_analyser.errors import UsageError
from android_ui_analyser.platforms import macos_runtime
from android_ui_analyser.platforms.macos_typing import Typist
from test_macos_direct import Node, _item, engine, host, macos_host_until, runtime  # noqa: F401
from test_macos_platform import PID, _runtime, mac  # noqa: F401

USER_APP = 77


@pytest.mark.parametrize("role,enabled,refused", [
    ("AXImage", True, False),  # an icon that works, in a list that Finder calls disabled
    ("AXButton", False, True),
    ("AXTextField", "secret", True),
])
def test_only_the_control_itself_can_be_off_not_the_box_around_it(
    runtime, host, monkeypatch, role, enabled, refused,  # noqa: F811
) -> None:
    clicks: list[Any] = []
    monkeypatch.setattr(runtime._tools, "mouse_click", lambda **sent: clicks.append(sent["screen"]))
    more = {"AXSubrole": "AXSecureTextField"} if enabled == "secret" else {}
    icon = Node(role, box=(300, 210, 40, 40), AXTitle="Harbour", AXEnabled=bool(enabled), **more)
    host.window.kids.append(Node("AXList", icon, box=(290, 200, 100, 90), AXEnabled=False))
    if refused:
        with pytest.raises(UsageError, match="Protected or disabled"):
            runtime.double_click(320, 230)
    else:
        runtime.double_click(320, 230)
    assert len(clicks) == (0 if refused else 1)


def test_an_empty_place_in_a_disabled_box_stays_refused(runtime, host) -> None:  # noqa: F811
    host.window.kids.append(Node("AXList", box=(290, 200, 100, 90), AXEnabled=False))
    with pytest.raises(UsageError, match="Protected or disabled"):
        runtime.double_click(320, 230)


def test_a_mouse_click_that_brings_the_app_forward_gives_the_front_back(runtime, host, monkeypatch) -> None:  # noqa: F811
    watched: list[Any] = []
    monkeypatch.setattr(macos_runtime, "_keep_front", lambda _host, front, pid, *_: watched.append((front, pid)))

    def click(**_: Any) -> None:
        host.front_pid = PID

    monkeypatch.setattr(runtime._tools, "mouse_click", click)
    runtime.double_click(60, 180)
    assert macos_host_until(lambda: watched == [(USER_APP, PID)], 2)


def test_close_takes_the_front_even_when_the_menu_says_it_is_on(runtime, host) -> None:  # noqa: F811
    close = _item("Close", key="w", selector="performClose:")
    host.bar.kids[2].kids[0].kids.append(close)
    runtime.run_menu("File > Close")
    assert close.presses == 1 and [entry for entry in host.log if entry.startswith("front")] == [
        f"front {PID}", f"front {USER_APP}",
    ]


@pytest.mark.parametrize("key,place", [("cmd+down", 8), ("cmd+up", 0)])
def test_the_cursor_goes_to_the_edge_of_the_text_without_a_key(runtime, host, mac, monkeypatch, key, place) -> None:  # noqa: F811
    host.email.values["AXNumberOfCharacters"] = 8
    monkeypatch.setattr(Typist, "field", lambda self, pid, window: host.email)
    chosen: list[Any] = []
    monkeypatch.setattr(Typist, "_select", lambda self, field, wanted: chosen.append(wanted) or True)
    runtime.press(key)
    assert chosen == [(place, 0)] and not mac.argv_of("peekaboo", "press")


def test_a_menu_search_says_that_off_can_be_out_of_date(engine, host) -> None:  # noqa: F811
    assert "hint" not in engine.menu_find("New Note")
    host.save.values["AXEnabled"] = False
    assert "behind other windows" in engine.menu_find("Save")["hint"]


def test_a_key_that_does_not_exist_is_named_with_the_ones_that_do(tmp_path, mac) -> None:  # noqa: F811
    mac.failures["press bottom"] = {"code": "VALIDATION_ERROR", "message": "Invalid chord 'bottom'.",
                                    "mutation_dispatched": False}
    with pytest.raises(UsageError) as caught:
        _runtime(tmp_path, mac)._tools.peekaboo("press", "bottom")
    assert caught.value.code == "unknown_key" and "'bottom'" in str(caught.value)
    assert "Nothing was sent" in str(caught.value.hint)
