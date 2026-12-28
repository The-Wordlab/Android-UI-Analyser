"""The app named at session start is the app every later command works in."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from android_ui_analyser import cli
from android_ui_analyser.errors import DeviceError
from android_ui_analyser.screen_text import render_text
from test_macos_direct import engine, host, runtime  # noqa: F401
from test_macos_platform import APP_ID, mac  # noqa: F401


def _hand_over(monkeypatch: pytest.MonkeyPatch, started: dict[str, Any], *, attaches: bool = True,
               error: DeviceError | None = None) -> list[Any]:
    seen: list[Any] = []

    def route(engine: Any, method: str, **args: Any) -> None:  # noqa: F811
        seen.append((method, args))
        if error is not None:
            raise error

    monkeypatch.setattr(cli, "_route", route)
    caller = SimpleNamespace(
        platform=SimpleNamespace(supports=lambda name: attaches and name == "app.attach"),
        release_device_use=lambda: seen.append("let go"),
    )
    cli._hand_over_app(caller, started)  # type: ignore[arg-type]
    return seen


STARTED = {"ok": True, "package": "com.example.boats"}


def test_the_daemon_is_told_the_app_after_this_process_let_go_of_the_device(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The daemon waits for a device this process still holds, so the order is the point.
    told = ("app_attach", {"app": "com.example.boats"})
    assert _hand_over(monkeypatch, dict(STARTED)) == ["let go", told]
    pinned = {**STARTED, "package": "PID:41"}
    assert _hand_over(monkeypatch, pinned)[1] == ("app_attach", {"app": "PID:41"})


def test_nothing_is_handed_over_without_an_app_to_remember(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _hand_over(monkeypatch, dict(STARTED), attaches=False) == []
    assert _hand_over(monkeypatch, {**STARTED, "ok": False}) == []
    assert _hand_over(monkeypatch, {"ok": True}) == []


def test_an_authored_journey_hands_its_app_over_too(monkeypatch: pytest.MonkeyPatch) -> None:
    told: list[Any] = []
    monkeypatch.setattr(cli, "_route", lambda _, method, **args: dict(STARTED))
    monkeypatch.setattr(cli, "_hand_over_app", lambda _, started: told.append(started["package"]))
    cli._route_development(None, "journey_start")  # type: ignore[arg-type]
    cli._route_development(None, "journey_status")  # type: ignore[arg-type]
    assert told == ["com.example.boats"]


def test_a_failed_hand_over_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    started = dict(STARTED)
    _hand_over(monkeypatch, started, error=DeviceError("gone", code="no_target"))
    assert "open com.example.boats" in started["warnings"][0]


@pytest.mark.parametrize("launch", [False, True])
def test_a_session_takes_a_loose_app_name(engine, monkeypatch, launch: bool) -> None:  # noqa: F811
    from android_ui_analyser import host as machine

    monkeypatch.setattr(machine, "measure", lambda: machine.HostSnapshot(16, 8, "/", 120, 45))
    opened: list[Any] = []
    kind = type(engine.device)
    monkeypatch.setattr(kind, "launch_app", lambda self, app, **_: opened.append(app) or self._bind(app))
    engine.device._app = "notes"  # A name is only as good as its spelling until it was looked up.
    started = engine.session_start(
        goal="Find Continue", package="notes", launch_app=launch, provision_target=False,
    )
    assert started["package"] == APP_ID
    assert started["ok"] and started["observation"]["screen"]["package"] == APP_ID
    assert opened == ([APP_ID] if launch else []) and engine.device._app == APP_ID


def test_the_app_in_use_keeps_a_name_that_no_search_finds(runtime) -> None:  # noqa: F811
    runtime._app = "Odd Boat"
    assert runtime.find_app("Odd Boat") == "Odd Boat"
    with pytest.raises(Exception, match="no app on this Mac"):
        runtime.find_app("Other Boat")


def test_engine_attach_names_the_app(engine) -> None:  # noqa: F811
    assert engine.app_attach(APP_ID) == {"ok": True, "action": "app-attach", "app": APP_ID}


def test_advice_to_look_around_is_not_shown_as_a_call() -> None:
    text = render_text({
        "ok": True, "goal": "x", "serial": "s", "cleanup_call": {"cli": "aua session finish"},
        "recommended_call": {"cli": "No call: inspect", "executes": False, "reason": "none"},
        "observation": {"screen": {"width": 1, "height": 1}, "elements": []},
    })
    assert text is not None and "No call" not in text and "next:" not in text
