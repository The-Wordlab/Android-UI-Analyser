"""Over aua mcp --http, a remote agent's paths stay on the files its connection owns."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from android_ui_analyser import mcp_http, mcp_server
from android_ui_analyser.config import Config
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import DeviceError, UsageError
from android_ui_analyser.mcp_remote import (
    DESKTOP_WINDOWS,
    INPUT_PATHS,
    OUTPUT_PATHS,
    check_link,
    confine,
)
from android_ui_analyser.platforms.macos import MacPlatform
from android_ui_analyser.platforms.web import WebPlatform
from conftest import FakeDevice, make_config

COVERED_OUTPUTS = {
    ("save_as_and_analyze", "path"),
    ("screenshot", "path"),
    ("screen_record_start", "path"),
    ("screen_record_stop", "path"),
    ("record_start", "path"),
    ("record_stop", "path"),
    ("capture_export", "path"),
    ("capture_sheet", "path"),
    ("browser_trace", "path"),
    ("browser_har", "path"),
    ("browser_storage", "path"),
    ("session_start", "artifacts_dir"),
    ("journey_start", "artifacts_dir"),
    ("flow_run", "artifacts_dir"),
    ("prepare_answer", "artifacts_dir"),
    ("prepare_run", "output"),
    ("preview_render", "output"),
}
COVERED_INPUTS = {
    ("upload_and_analyze", "files"),
    ("session_start", "apk"),
    ("journey_start", "apk"),
    ("journey_start", "file"),
    ("journey_validate", "file"),
    ("flow_run", "file"),
    ("install_app", "bundle"),
    ("media_add", "path"),
    ("mic_inject_and_analyze", "path"),
    ("flags_apply_and_analyze", "path"),
    ("suite_run", "path"),
    ("preview_inspect", "path"),
    ("preview_check", "path"),
    ("preview_list", "project_dir"),
    ("preview_render", "project_dir"),
    ("development_tool", "project_dir"),
}


def _pairs(table: dict[str, tuple[str, ...]]) -> set[tuple[str, str]]:
    return {(tool, arg) for tool, args in table.items() for arg in args}


def test_the_covered_tools_and_arguments_exist_in_the_catalogue() -> None:
    schemas = {tool.name: tool.inputSchema["properties"] for tool in mcp_server._tool_definitions()}

    assert _pairs(OUTPUT_PATHS) == COVERED_OUTPUTS
    assert _pairs(INPUT_PATHS) == COVERED_INPUTS
    for tool, arg in COVERED_OUTPUTS | COVERED_INPUTS:
        assert arg in schemas[tool], (tool, arg)
    for tool, (arg, _) in DESKTOP_WINDOWS.items():
        assert arg in schemas[tool], (tool, arg)


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "remote" / "session"
    folder.mkdir(parents=True)
    monkeypatch.setenv(mcp_http.WORKSPACE_ENV, str(folder))
    return folder


def _config(tmp_path: Path, **remote: Any) -> Config:
    config = make_config(remote=remote)
    config.cache.dir = str(tmp_path / "cache")
    return config


def test_outputs_land_in_the_workspace_and_cannot_leave_it(tmp_path: Path, workspace: Path) -> None:
    config = _config(tmp_path)

    kept = confine("screen_record_stop", {"path": "runs/flow.mp4"}, config)

    assert kept == {"path": str(workspace.resolve() / "runs" / "flow.mp4")}
    for outside in ("../flow.mp4", str(tmp_path / "flow.mp4"), "~/flow.mp4"):
        with pytest.raises(UsageError, match="outside the files this connection may use"):
            confine("screen_record_stop", {"path": outside}, config)


def test_inputs_come_from_the_workspace_the_uploads_or_a_listed_root(
    tmp_path: Path, workspace: Path
) -> None:
    builds = tmp_path / "ci" / "builds"
    config = _config(tmp_path, input_roots=[str(builds)])
    uploaded = mcp_http.uploads_dir(config) / "grant" / "app.apk"

    for allowed in ("app.apk", str(uploaded), str(builds / "app.apk")):
        assert confine("install_app", {"bundle": allowed}, config)["bundle"].endswith("app.apk")
    for refused in ("~/.ssh/id_ed25519", str(tmp_path / "ci" / "secret.env"), "../../x.apk"):
        with pytest.raises(UsageError, match="bundle"):
            confine("install_app", {"bundle": refused}, config)


def test_a_replayed_cassette_file_is_an_input_but_a_saved_name_is_not(
    tmp_path: Path, workspace: Path
) -> None:
    config = _config(tmp_path)

    assert confine("mock_replay", {"name": "login"}, config)["name"] == "login"
    assert confine("mock_replay", {"name": "cassettes/login.yaml"}, config)["name"] == str(
        workspace.resolve() / "cassettes" / "login.yaml"
    )
    with pytest.raises(UsageError, match="name"):
        confine("mock_replay", {"name": "~/.config/secrets.yaml"}, config)


def test_a_link_in_the_workspace_does_not_lead_out_of_it(tmp_path: Path, workspace: Path) -> None:
    (tmp_path / "secret.txt").write_text("private key")
    (workspace / "notes.txt").symlink_to(tmp_path / "secret.txt")

    with pytest.raises(UsageError):
        confine("media_add", {"path": "notes.txt"}, _config(tmp_path))


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("session_start", {"goal": "watch", "headed": True}),
        ("emulator_start", {"headless": False}),
        ("virtual_target_start", {"headless": False}),
    ],
)
def test_windows_on_the_server_desktop_are_refused(
    tmp_path: Path, workspace: Path, name: str, args: dict[str, Any]
) -> None:
    with pytest.raises(UsageError, match="server's desktop"):
        confine(name, args, _config(tmp_path))


def test_only_a_served_session_is_confined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "remote" / "session"
    workspace.mkdir(parents=True)
    monkeypatch.setenv(mcp_http.WORKSPACE_ENV, str(workspace))
    secret = tmp_path / "secret.apk"
    config = make_config()
    config.cache.dir = str(tmp_path / "cache")
    engine = Engine(config, device=FakeDevice())
    installed: list[str] = []
    monkeypatch.setattr(
        engine, "install_app", lambda bundle, **_: installed.append(bundle) or {"ok": True}
    )

    async def install() -> dict[str, Any]:
        server = mcp_server.build_server(engine)
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool("install_app", {"bundle": str(secret)})
            return json.loads(result.content[0].text)

    assert anyio.run(install)["ok"] is True
    assert installed == [str(secret)]

    monkeypatch.setenv(mcp_http.PUBLIC_URL_ENV, "https://aua.example.com")
    refused = anyio.run(install)
    assert refused["error"]["code"] == "usage" and "bundle" in refused["error"]["message"]
    assert installed == [str(secret)]


def _platform_config(tmp_path: Path, platform: str) -> Config:
    config = make_config(device={"platform": platform})
    config.cache.dir = str(tmp_path / "cache")
    return config


@pytest.mark.parametrize(
    "options",
    [{"connection": "existing-chrome"}, {"connection": "existing-cdp"}, {"headless": False}],
)
def test_a_served_browser_stays_headless_and_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: dict[str, Any]
) -> None:
    monkeypatch.setenv(mcp_http.PUBLIC_URL_ENV, "https://aua.example.com")
    platform = WebPlatform(_platform_config(tmp_path, "web"))
    platform.options = options

    with pytest.raises(UsageError, match="headless and isolated"):
        platform.connect()

    platform.options = {}
    with pytest.raises(DeviceError, match="no web URL"):
        platform.connect()


def test_the_mac_desktop_is_not_served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(mcp_http.PUBLIC_URL_ENV, "https://aua.example.com")

    with pytest.raises(UsageError, match="macOS"):
        MacPlatform(_platform_config(tmp_path, "macos")).connect()


@pytest.mark.parametrize(
    "uri",
    ["file:///etc/hosts", "FILE:///Users/someone/.ssh/id_ed25519", "view-source:file:///etc/hosts"],
)
def test_a_server_file_link_outside_the_workspace_is_refused(tmp_path, monkeypatch, uri):
    monkeypatch.setenv(mcp_http.WORKSPACE_ENV, str(tmp_path))

    with pytest.raises(UsageError, match="outside this connection's folder"):
        check_link(uri)


def test_links_to_the_web_and_to_the_workspace_open(tmp_path, monkeypatch):
    monkeypatch.setenv(mcp_http.WORKSPACE_ENV, str(tmp_path))

    check_link("https://example.com/page")
    check_link("myapp://settings")
    check_link((tmp_path / "page.html").as_uri())


def test_without_a_remote_workspace_any_link_opens(monkeypatch):
    monkeypatch.delenv(mcp_http.WORKSPACE_ENV, raising=False)

    check_link("file:///etc/hosts")
