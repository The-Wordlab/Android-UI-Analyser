"""One platform-neutral file selection path across CLI, MCP and adapters."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from typer.testing import CliRunner

from android_ui_analyser import cli, journal
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import (
    InvalidPlatformCapabilityError,
    UnsupportedPlatformCapabilityError,
    UsageError,
)
from android_ui_analyser.mcp_server import build_server
from android_ui_analyser.platforms.android import AndroidPlatform
from android_ui_analyser.platforms.base import NormalizedTree
from android_ui_analyser.platforms.ios import IOSPlatform
from android_ui_analyser.platforms.web import WebPlatform
from android_ui_analyser.schema import Element
from conftest import make_config
from test_platform_runtime import _NeutralAdapter, _NeutralRuntime
from test_select_option_contract import ChoicePlatform, ChoiceRuntime


class FileRuntime(ChoiceRuntime):
    received = True

    def set_files(self, files, *, element=None, point=None, name=None):
        self.choices.append((element, files, point, name))
        return {"received": self.received}


class FilePlatform(ChoicePlatform):
    capabilities = frozenset({"ui.tree", "ui.screenshot", "ui.files", "ui.input"})

    def normalize_tree(self, *args, **kwargs):
        return NormalizedTree([Element(
            id=0, type="FileInput", resource_id="attachment", content_desc="Attachment",
            bounds=(10, 10, 100, 50), center=(55, 30), clickable=True, enabled=True,
        )])


def _engine(tmp_path):
    config = make_config(device={"serial": "neutral-files"}, memory={"enabled": False},
                         lease={"enabled": False}, teardown={"enabled": False})
    config.cache.dir = str(tmp_path / "cache")
    config.daemon.enabled = False
    runtime = FileRuntime()
    return Engine(config, platform=FilePlatform(config, runtime)), runtime


TARGETS = {
    "handle": lambda handle: (["--id", handle], {"id": handle}),
    "point": lambda handle: (["--point", "12,34"], {"point": [12, 34]}),
    "hidden": lambda handle: (["--rid", "secret-input"], {"rid": "secret-input"}),
    "none": lambda handle: ([], {}),
}


@pytest.mark.parametrize("surface", ["cli", "mcp", "daemon"])
@pytest.mark.parametrize("target", list(TARGETS))
def test_transports_share_one_neutral_runtime_call(tmp_path, monkeypatch, surface, target):
    engine, runtime = _engine(tmp_path)
    file = tmp_path / "private.png"
    file.write_bytes(b"test data")
    try:
        handle = engine.analyze(source="hierarchy", with_ocr=False).elements[0].handle
        assert handle and handle.startswith("el:")
        argv, arguments = TARGETS[target](handle)
        if surface == "cli":
            monkeypatch.setattr(cli.GlobalOpts, "engine", lambda self: engine)
            monkeypatch.setattr(cli.GlobalOpts, "load", lambda self: engine.config)
            response = CliRunner().invoke(cli.app, ["upload-and-analyze", *argv, str(file)])
            assert response.exit_code == 0, response.output
            payload = json.loads(response.stdout)
        elif surface == "daemon":
            from android_ui_analyser.daemon import dispatch
            from android_ui_analyser.mcp_server import _selector_from_args

            response = dispatch(engine, {"cmd": "set_files", "args": {
                "selector": _selector_from_args(arguments), "point": arguments.get("point"),
                "files": [str(file)],
            }})
            assert response["ok"] is True, response
            payload = response["result"]
        else:
            async def invoke():
                async with create_connected_server_and_client_session(build_server(engine)) as client:
                    result = await client.call_tool(
                        "upload_and_analyze", {**arguments, "files": [str(file)]},
                    )
                    assert not result.isError, result
                    return json.loads(next(x.text for x in result.content if x.type == "text"))
            payload = asyncio.run(invoke())
        assert payload["ok"] is True and payload["action"] == "upload"
        assert "private.png (9 B)" in payload["detail"] and str(tmp_path) not in payload["detail"]
        assert "does not prove that a server stored them" in payload["detail"]
        assert payload["observation"]["elements"]
        [(element, files, point, name)] = runtime.choices
        assert files == [str(file)]
        assert (element is not None and element.resource_id == "attachment") is (target == "handle")
        assert point == ((12, 34) if target == "point" else None)
        assert name == ("secret-input" if target == "hidden" else None)
    finally:
        engine.close()


def test_clearing_and_a_different_selection_are_reported(tmp_path):
    engine, runtime = _engine(tmp_path)
    file = tmp_path / "a.png"
    file.write_bytes(b"x")
    try:
        assert "cleared" in engine.set_files(files=[], observe=False).detail
        runtime.received = False
        result = engine.set_files(files=[str(file)], observe=False)
        assert result.ok is False and "different selection" in result.detail
        runtime.received = None
        assert "did not say" in engine.set_files(files=[str(file)], observe=False).detail
    finally:
        engine.close()


@pytest.mark.parametrize("bad,problem", [
    (None, "list"), ("image.png", "list"), ([12], "list"), ([""], "list"),
    (["relative.png"], "not an absolute path"), (["/no/such/file"], "does not exist"),
    (["/tmp"], "not a regular file"), (["/tmp/\0"], "does not exist|cannot be read"),
])
def test_bad_files_rejected_before_connect_or_mutation(tmp_path, monkeypatch, bad, problem):
    engine, runtime = _engine(tmp_path)
    monkeypatch.setattr(engine.platform, "connect", lambda *a: pytest.fail("must validate before connect"))
    try:
        with pytest.raises(UsageError, match=problem):
            engine.set_files(selector={"rid": "attachment"}, files=bad)
        assert not runtime.choices
    finally:
        engine.close()


def test_a_remote_agent_can_only_upload_files_it_may_read(tmp_path, monkeypatch):
    from android_ui_analyser.mcp_http import WORKSPACE_ENV
    from android_ui_analyser.mcp_remote import confine

    monkeypatch.setenv(WORKSPACE_ENV, str(tmp_path))
    config = make_config()
    inside = confine("upload_and_analyze", {"files": ["a.png", "b.png"]}, config)
    assert inside["files"] == [str((tmp_path / name).resolve()) for name in ("a.png", "b.png")]
    with pytest.raises(UsageError):
        confine("upload_and_analyze", {"files": ["a.png", "/etc/hosts"]}, config)


def test_declared_file_capability_requires_runtime_implementation(tmp_path):
    engine, _ = _engine(tmp_path)
    try:
        with pytest.raises(InvalidPlatformCapabilityError):
            engine.platform.validate_runtime(_NeutralRuntime())
    finally:
        engine.close()


@pytest.mark.parametrize("adapter", [AndroidPlatform, IOSPlatform, _NeutralAdapter])
def test_unsupported_adapters_do_not_fall_back_to_native_tools(adapter, monkeypatch):
    platform = adapter(make_config())
    monkeypatch.setattr(platform, "connect", lambda *a: pytest.fail("unsupported operation must not connect"))
    engine = Engine(platform.config, platform=platform)
    try:
        with pytest.raises(UnsupportedPlatformCapabilityError):
            engine.set_files(selector={"rid": "attachment"}, files=[])
    finally:
        engine.close()


def test_every_browser_connection_takes_files():
    for connection in ("existing-chrome", "existing-cdp", "isolated"):
        config = make_config(platforms={"web": {"connection": connection}})
        assert WebPlatform(config).supports("ui.files")


@pytest.mark.parametrize("command", ["set_files", "upload_and_analyze"])
def test_file_arguments_and_transformed_response_are_private_in_both_journals(tmp_path, command):
    path = "/private/customer/identity.png"
    journal.record(cache_dir=tmp_path, serial="test", source="test", cmd=command,
                   args={"files": [path]}, ok=True, duration_ms=1,
                   result={"ok": True, "action": "upload", "observation": {
                       "text": "IDENTITY.PNG uploaded", "path": path}})
    for log in Path(tmp_path).rglob("*.jsonl"):
        data = log.read_text()
        assert path not in data
        assert "IDENTITY.PNG" not in data
        assert "identity.png" not in data
    assert "redacted" in str(journal.redact_args({"files": [path]}, cmd=command))
