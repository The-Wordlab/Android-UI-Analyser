"""`session_start` with `platform` moves one MCP connection to another platform."""

from __future__ import annotations

import json

import anyio
from mcp.shared.memory import create_connected_server_and_client_session

from android_ui_analyser import mcp_server
from android_ui_analyser.engine import Engine
from android_ui_analyser.session import create_session_state
from conftest import FakeDevice, make_config


def _android_engine(monkeypatch) -> Engine:
    def session_start(self: Engine, goal: str, **_: object) -> dict[str, object]:
        return {"ok": True, "platform": self.config.device.platform}

    monkeypatch.setattr(Engine, "session_start", session_start)
    config = make_config()
    config.capture.enabled = False
    return Engine(config, device=FakeDevice())


def _start(server, arguments: dict) -> tuple[bool, dict]:
    async def run():
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool("session_start", {"goal": "open the page", **arguments})
            text = result.content[0].text
            payload = json.loads(text) if text.startswith("{") else {"text": text}
            return bool(result.isError), payload

    return anyio.run(run)


def test_session_start_on_another_platform_runs_on_a_fresh_engine_for_it(monkeypatch):
    android = _android_engine(monkeypatch)
    engines: list[Engine] = []
    server = mcp_server.build_server(android, on_engine_change=engines.append)

    _, on_web = _start(server, {"platform": "web", "url": "https://example.com"})
    _, still_web = _start(server, {})

    assert on_web == {"ok": True, "platform": "web"}
    assert still_web["platform"] == "web"
    assert [engine.config.device.platform for engine in engines] == ["web"]
    assert engines[0].config.device.serial is None
    assert engines[0].config.platforms["web"]["url"] == "https://example.com"
    assert android._device is None


def test_session_start_without_platform_keeps_the_engine(monkeypatch):
    android = _android_engine(monkeypatch)
    engines: list[Engine] = []
    server = mcp_server.build_server(android, on_engine_change=engines.append)

    _, same = _start(server, {"platform": "android"})
    _, default = _start(server, {})

    assert same["platform"] == default["platform"] == "android"
    assert engines == []


def test_an_unknown_platform_is_refused(monkeypatch):
    engines: list[Engine] = []
    server = mcp_server.build_server(_android_engine(monkeypatch), on_engine_change=engines.append)

    failed, result = _start(server, {"platform": "symbian"})

    assert failed and "symbian" in result["text"]
    assert engines == []


def test_the_platform_stays_while_a_session_is_open(monkeypatch):
    android = _android_engine(monkeypatch)
    open_session = create_session_state(
        android.config.cache.dir,
        goal="check the settings",
        serial="emulator-5554",
        owner=None,
        recommended_kind="analyze",
        recommended_cli="aua analyze",
        network_backup_preexisting=False,
        network_profile_preexisting=False,
    )
    android._session_id = open_session.session_id
    engines: list[Engine] = []
    server = mcp_server.build_server(android, on_engine_change=engines.append)

    failed, result = _start(server, {"platform": "web"})

    assert failed and "still open" in result["error"]["message"]
    assert "session_finish" in result["error"]["hint"]
    assert engines == []


def test_a_web_session_without_a_page_is_refused_with_the_fix(monkeypatch):
    engines: list[Engine] = []
    server = mcp_server.build_server(_android_engine(monkeypatch), on_engine_change=engines.append)

    failed, result = _start(server, {"platform": "web"})

    assert failed and "url" in json.dumps(result)
    assert engines == []


def test_a_url_belongs_to_the_web_platform(monkeypatch):
    engines: list[Engine] = []
    server = mcp_server.build_server(_android_engine(monkeypatch), on_engine_change=engines.append)

    failed, result = _start(server, {"platform": "android", "url": "https://example.com"})

    assert failed and "platform 'web'" in json.dumps(result)
    assert engines == []


def test_the_same_page_keeps_its_browser_and_a_new_page_gets_a_fresh_one(monkeypatch):
    engines: list[Engine] = []
    server = mcp_server.build_server(_android_engine(monkeypatch), on_engine_change=engines.append)

    _start(server, {"platform": "web", "url": "https://example.com"})
    _start(server, {"url": "https://example.com"})
    _start(server, {"url": "https://example.org"})

    assert [engine.config.platforms["web"]["url"] for engine in engines] == [
        "https://example.com",
        "https://example.org",
    ]
