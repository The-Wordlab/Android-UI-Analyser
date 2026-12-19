"""CLI discovery stays out of UI turns and never launches a model or a login."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from typer.testing import CliRunner

from android_ui_analyser import companion_probes as probes
from android_ui_analyser import companions, mcp_server
from android_ui_analyser.cli import app
from android_ui_analyser.mcp_profiles import ToolProfile
from conftest import make_engine

pytestmark = pytest.mark.skipif(os.name != "posix", reason="local CLI probes use POSIX isolation")


@pytest.fixture
def local(tmp_path, monkeypatch):
    folder = tmp_path / "companions"
    monkeypatch.setattr(companions, "_directory", lambda: folder)
    monkeypatch.setenv("AUA_AGENT_DISCOVERY", "on")
    monkeypatch.setattr(probes, "installed", lambda: {})
    monkeypatch.delenv("AUA_MCP_PUBLIC_URL", raising=False)
    monkeypatch.delenv("AUA_REMOTE_WORKSPACE", raising=False)
    return folder


def _script(path, body):
    path.write_text(f"#!{sys.executable}\n" + body)
    path.chmod(0o700)
    return path


def _server(path, *, account="chatgpt"):
    return _script(
        path,
        """
import json, sys, os
assert sys.argv[1:] == ["app-server", "--listen", "stdio://"]
for key in ("OPENAI_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "NODE_OPTIONS", "PYTHONPATH", "AUA_CONFIG"):
    assert key not in os.environ, key
for line in sys.stdin:
    obj = json.loads(line)
    op = obj["method"]
    if op == "initialize":
        result = {}
    elif op == "initialized":
        continue
    elif op == "account/read":
        assert obj["params"] == {"refreshToken": False}
        result = {"account": {"type": "ACCOUNT_TYPE", "email": "private@example.test"}}
    elif op == "model/list":
        assert obj["params"]["includeHidden"] is False
        if not obj["params"].get("cursor"):
            result = {"data": [
                {"model":"legacy", "inputModalities":["image"], "description":"Legacy fast visual"},
                {"model":"text", "inputModalities":["text"], "description":"Fast affordable"},
                {"model":"hidden", "hidden":True, "inputModalities":["image"]},
                {"model":"-bad", "inputModalities":["image"]},
                {"model":"new-economy", "description":"Fast, affordable; private metadata",
                 "supportedReasoningEfforts":[{"reasoningEffort":"low"}],
                 "inputModalities":["text","image"]},
            ], "nextCursor":"secretcursor"}
        else:
            assert obj["params"]["cursor"] == "secretcursor"
            result = {"data": [
                {"model":"vision-next", "description":"Best for visual work",
                 "supportedReasoningEfforts":[{"reasoningEffort":"minimal"}],
                 "inputModalities":["image"]}
            ]}
    else:
        sys.exit(12)
    print(json.dumps({"id":obj["id"], "result":result}),flush=True)
""".replace("ACCOUNT_TYPE", account),
    )


def test_model_list_supports_new_releases_pagination_and_private_storage(
    local, tmp_path, monkeypatch
):
    cli = _server(tmp_path / "codex")
    monkeypatch.setattr(probes, "installed", lambda: {"codex": cli})
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-key")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-token")
    monkeypatch.setenv("NODE_OPTIONS", "unsafe")
    companions.refresh()
    s = companions.status()
    assert s["status"] == "ready"
    assert s["choices"] == {
        "labels": {"agent": "codex", "model": "new-economy", "effort": "low"},
        "visual": {"agent": "codex", "model": "vision-next", "effort": "minimal"},
    }
    assert s["agents"]["codex"]["models"] == 4
    path = local / "catalog.json"
    assert path.stat().st_mode & 0o777 == 0o600
    for secret in (
        "@example",
        "private",
        "secretcursor",
        "not-a-key",
        "test-token",
        "hidden",
        "-bad",
    ):
        assert secret not in path.read_text()
    assert s["expires_at"] - s["checked_at"] == 3600
    cli.unlink()
    companions.refresh()
    assert companions.status() == s
    companions.refresh(force=True)
    assert companions.status()["choices"] == {}


def test_public_or_legacy_catalogs_cannot_supply_a_paid_fallback(local, tmp_path):
    api = _server(tmp_path / "codex", account="apiKey")
    assert probes.probe("codex", api) == {"status": "other_auth"}
    assert (
        companions._choices(
            {
                "other": {
                    "status": "listed",
                    "models": [
                        {"id": "legacy", "image": True, "previous": True},
                        {"id": "text-only", "image": False, "default": True},
                        {"id": "mystery"},
                    ],
                }
            }
        )
        == {}
    )


def test_partial_results_available_before_slow_probe_and_single_flight(local, monkeypatch):
    release = threading.Event()
    entered = threading.Event()
    called = []

    def probe(name, path):
        called.append(name)
        if name == "slow":
            entered.set()
            assert release.wait(5)
            return {"status": "unverified"}
        return {"status": "listed", "models": [{"id": "test", "image": True}]}

    monkeypatch.setattr(probes, "installed", lambda: {"codex": Path("test"), "slow": Path("test")})
    monkeypatch.setattr(probes, "probe", probe)
    worker = threading.Thread(target=companions.refresh)
    worker.start()
    try:
        assert entered.wait(1)
        deadline = time.monotonic() + 2
        while not companions.status().get("choices") and time.monotonic() < deadline:
            time.sleep(0.005)
        s = companions.status()
        assert s["refreshing"] and s["choices"]["visual"]["model"] == "test"
        assert s["expires_at"] - s["checked_at"] <= 30
        for _ in range(3):
            companions.refresh(force=True)
        assert sorted(called) == ["codex", "slow"]
    finally:
        release.set()
        worker.join(timeout=3)
    assert not worker.is_alive() and not companions.status()["refreshing"]


def test_cache_miss_stale_and_future_never_spawn_on_demand(local, monkeypatch):
    def block(*args, **kwargs):
        pytest.fail("no metadata process in the read path")

    monkeypatch.setattr(probes, "installed", block)
    monkeypatch.setattr(companions.subprocess, "Popen", block)
    assert companions.status()["status"] == "pending"
    local.mkdir(mode=0o700)
    for when in (time.time() - 3601, time.time() + 60):
        companions._publish(
            local,
            {
                "schema": 1,
                "checked_at": int(when),
                "agents": {},
                "choices": {"visual": {"agent": "codex", "model": "old"}},
            },
        )
        assert companions.status()["status"] == "stale"
        assert not companions.status()["choices"]
    path = local / "catalog.json"
    path.write_text("{bad")
    assert companions.status()["status"] == "pending"
    path.chmod(0o644)
    assert not companions.status()["choices"]


@pytest.mark.parametrize("key", ["AUA_MCP_PUBLIC_URL", "AUA_REMOTE_WORKSPACE"])
def test_remote_workers_never_probe_or_publish_inventory(local, monkeypatch, key):
    monkeypatch.setenv(key, "test")
    monkeypatch.setattr(
        companions.subprocess, "Popen", lambda *a, **kw: pytest.fail("remote worker")
    )
    companions.start_background().set()
    companions.warm_once()
    companions.refresh(force=True)
    assert companions.status()["status"] == "disabled" and not local.exists()
    engine = make_engine()

    async def run():
        server = mcp_server.build_server(engine)
        async with create_connected_server_and_client_session(server) as client:
            assert "companion_status" not in {t.name for t in (await client.list_tools()).tools}
            assert (await client.call_tool("companion_status", {})).isError

    try:
        anyio.run(run)
    finally:
        engine.close()


@pytest.mark.parametrize("profile", list(ToolProfile))
def test_cli_and_mcp_share_cache_and_dont_touch_device(local, monkeypatch, profile):
    result = CliRunner().invoke(app, ["companions", "--refresh"])
    assert result.exit_code == 0, result.output
    state = json.loads(result.stdout)
    assert state["status"] == "unavailable"
    monkeypatch.setattr(probes, "installed", lambda: pytest.fail("re-probed"))
    engine = make_engine()
    monkeypatch.setattr(engine, "begin_device_use", lambda: pytest.fail("unexpected lease"))

    async def run():
        server = mcp_server.build_server(engine, tool_profile=profile)
        async with create_connected_server_and_client_session(server) as client:
            got = await client.call_tool("companion_status", {})
            assert not got.isError
            assert json.loads(got.content[0].text) == state
            assert (await client.call_tool("companion_status", {"refresh": True})).isError

    try:
        anyio.run(run)
    finally:
        engine.close()


def test_when_already_hot_nothing_spawns(local, monkeypatch):
    companions.refresh()
    monkeypatch.setattr(
        companions.subprocess, "Popen", lambda *a, **kw: pytest.fail("already fresh")
    )
    companions.warm_once()


def test_background_only_launches_an_isolated_worker(local, monkeypatch):
    calls = []
    started = threading.Event()

    def spawn(args, **kw):
        calls.append((args, kw))
        started.set()
        return SimpleNamespace(wait=lambda: 0)

    monkeypatch.setattr(companions.subprocess, "Popen", spawn)
    monkeypatch.setenv("OPENAI_API_KEY", "redacted")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "redacted")
    stop = companions.start_background()
    try:
        assert started.wait(1)
    finally:
        stop.set()
    command, kw = calls[0]
    assert command[1:] == ["-I", "-m", "android_ui_analyser.companions", "--if-due"]
    assert kw["cwd"] == Path.home() and kw["start_new_session"]
    assert "redacted" not in str(kw) and "PYTHONPATH" not in kw["env"]


def test_malformed_and_timed_out_probes_fail_closed(local, monkeypatch, tmp_path):
    forever = _script(tmp_path / "hung", "import time; time.sleep(120)")
    monkeypatch.setattr(probes, "_TIMEOUT", 0.15)
    start = time.monotonic()
    assert probes.probe("codex", forever) == {"status": "unverified"}
    assert time.monotonic() - start < 3
    garbage = _script(tmp_path / "bad", "print('not JSON')")
    assert probes.probe("claude", garbage) == {"status": "unverified"}


def test_cursor_and_claude_status_are_not_model_lists(local, tmp_path):
    signedout = _script(
        tmp_path / "claude",
        """import json, sys
assert sys.argv[1:] == ["auth","status","--json"]
print(json.dumps({"loggedIn":False}))
sys.exit(1)""",
    )
    assert probes.probe("claude", signedout) == {"status": "signed_out"}
    cli = _script(
        tmp_path / "cursor-agent",
        """import json, sys
if sys.argv[1:] == ["status","--format","json"]:
    print(json.dumps({"isAuthenticated":True}))
elif sys.argv[1:] == ["--list-models"]:
    sys.exit(1)
else:
    raise RuntimeError("unexpected command")""",
    )
    assert probes.probe("cursor", cli)["status"] == "unverified"
    assert probes.probe("gemini", cli) == {"status": "installed"}


def test_project_cli_shim_not_in_discovery_path(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + ".")
    command = _script(tmp_path / "codex", "raise RuntimeError('untrusted command')")
    assert tmp_path not in probes._paths()
    assert not probes._trusted(command)
