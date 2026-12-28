"""A later ``session_start`` on one MCP connection may ask for another device."""

from __future__ import annotations

import json
from typing import Any

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from android_ui_analyser import leases, mcp_server
from android_ui_analyser.engine import Engine
from android_ui_analyser.schema import DeviceInfo
from android_ui_analyser.session import create_session_state
from conftest import FakeDevice, make_config

HELD = "emulator-5554"


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Engine:
    monkeypatch.setattr(
        Engine, "session_start", lambda self, goal, **_: {"ok": True, "held": self._device is not None}
    )
    config = make_config()
    config.capture.enabled = False
    engine = Engine(config, device=FakeDevice())
    engine._device.serial = HELD
    monkeypatch.setattr(
        Engine, "_list_targets", lambda _self: [DeviceInfo(serial=HELD, state="device")]
    )
    monkeypatch.setattr(type(engine.platform), "target_names", lambda _self, _target: ["shared"])
    return engine


def _start(engine: Engine, arguments: dict[str, Any]) -> tuple[dict[str, Any], list[Engine]]:
    engines: list[Engine] = []
    server = mcp_server.build_server(engine, on_engine_change=engines.append)

    async def run() -> dict[str, Any]:
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool("session_start", {"goal": "open the page", **arguments})
            return json.loads(result.content[0].text)

    return anyio.run(run), engines


@pytest.mark.parametrize(
    "asked",
    [
        {"avoid_targets": [HELD]},
        {"avd": "mine"},
        {"virtual_target": "mine"},
    ],
)
def test_a_device_the_session_rules_out_is_left(held: Engine, asked: dict[str, Any]) -> None:
    result, engines = _start(held, asked)

    assert result["held"] is False
    assert [engine.config.device.serial for engine in engines] == [None]
    assert held._device is None


@pytest.mark.parametrize(
    "asked",
    [{}, {"avoid_targets": ["emulator-5556"]}, {"avd": "Shared"}],
)
def test_a_device_that_fits_is_kept(held: Engine, asked: dict[str, Any]) -> None:
    result, engines = _start(held, asked)

    assert result["held"] is True
    assert engines == []


def test_a_lease_taken_outside_a_session_is_given_back(held: Engine) -> None:
    registry = held._lease_registry_dir
    assert leases.acquire(registry, HELD, owner="this-agent")
    held._lease_serial, held._lease_owner_resolved = HELD, "this-agent"

    _start(held, {"avoid_targets": [HELD]})

    assert leases.holder(registry, HELD) is None


def test_an_open_session_is_finished_first(held: Engine) -> None:
    state = create_session_state(
        held.config.cache.dir,
        goal="check the settings",
        serial=HELD,
        owner=None,
        recommended_kind="analyze",
        recommended_cli="aua analyze",
        network_backup_preexisting=False,
        network_profile_preexisting=False,
    )
    held._session_id = state.session_id

    result, engines = _start(held, {"avoid_targets": [HELD]})

    assert "still open" in result["error"]["message"]
    assert "session_finish" in result["error"]["hint"]
    assert engines == []


def test_a_server_started_for_one_device_stays_on_it(held: Engine) -> None:
    held._configured_serial = HELD

    result, engines = _start(held, {"avd": "mine"})

    assert result["held"] is True
    assert engines == []
