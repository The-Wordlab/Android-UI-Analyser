"""`aua mcp --http`: tokens, one-time file links, the per-session relay and Google sign-in."""

from __future__ import annotations

import json
import os
import socket
import sys
import textwrap
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import anyio
import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.memory import create_connected_server_and_client_session
from typer.testing import CliRunner

from android_ui_analyser import mcp_http, mcp_server, report
from android_ui_analyser.cli import app
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import UsageError
from android_ui_analyser.mcp_http_auth import GoogleAuthProvider, GoogleSettings, SignInRefused
from conftest import FakeDevice, make_config

# A stand-in for `aua mcp`: one tool that echoes the environment the relay gave it.
_FAKE_SERVER = textwrap.dedent(
    """
    import json
    import os
    import anyio
    from mcp import types
    from mcp.server.lowlevel import Server
    from mcp.server.stdio import stdio_server

    server = Server("fake-aua")

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name="whoami", description="", inputSchema={"type": "object"})]

    @server.call_tool()
    async def call_tool(name, arguments):
        text = json.dumps(
            {
                "url": os.environ.get("AUA_MCP_PUBLIC_URL"),
                "pid": os.getpid(),
                "cwd": os.getcwd(),
                "workspace": os.environ.get("AUA_REMOTE_WORKSPACE"),
                "mode": os.stat(".").st_mode & 0o777,
            }
        )
        return [types.TextContent(type="text", text=text)]

    async def main():
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    anyio.run(main)
    """
)


# ------------------------------------------------------------------------------- tokens


def test_tokens_are_stored_as_hashes_in_a_private_file(tmp_path):
    path = tmp_path / "tokens.json"
    token = mcp_http.add_token("ci", path)

    assert token not in path.read_text()
    assert path.stat().st_mode & 0o777 == 0o600
    assert mcp_http.token_owner(token, mcp_http.load_tokens(path)) == "ci"
    assert mcp_http.token_owner(token + "x", mcp_http.load_tokens(path)) is None
    with pytest.raises(ValueError, match="already exists"):
        mcp_http.add_token("ci", path)

    assert mcp_http.revoke_token("ci", path) is True
    assert mcp_http.token_owner(token, mcp_http.load_tokens(path)) is None
    assert mcp_http.revoke_token("ci", path) is False


def test_a_token_with_a_ttl_stops_working_when_it_expires(tmp_path, monkeypatch):
    path = tmp_path / "tokens.json"
    now = 1_800_000_000.0
    monkeypatch.setattr(mcp_http.time, "time", lambda: now)
    forever = mcp_http.add_token("ci", path)
    day = mcp_http.add_token("alice-1", path, ttl_s=24 * 3600)

    assert mcp_http.token_owner(day, mcp_http.load_tokens(path)) == "alice-1"
    assert mcp_http.token_expiries(path) == {"alice-1": now + 24 * 3600}

    now += 24 * 3600
    assert mcp_http.token_owner(day, mcp_http.load_tokens(path)) is None
    assert mcp_http.token_owner(forever, mcp_http.load_tokens(path)) == "ci"
    assert mcp_http.token_expiries(path) == {}

    mcp_http.add_token("bob-1", path, ttl_s=3600)
    assert "alice-1" not in json.loads(path.read_text())


def test_tokens_written_before_expiry_existed_still_work(tmp_path):
    path = tmp_path / "tokens.json"
    token = "old-token"
    path.write_text(json.dumps({"ci": mcp_http._digest(token)}))

    assert mcp_http.token_owner(token, mcp_http.load_tokens(path)) == "ci"
    assert mcp_http.token_expiries(path) == {}


def test_token_cli_prints_when_a_token_expires(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    runner = CliRunner()

    added = runner.invoke(app, ["mcp-token", "add", "alice-1", "--ttl", "24h"])
    assert added.exit_code == 0, added.output
    assert "expires_at" in json.loads(added.output)
    listed = json.loads(runner.invoke(app, ["mcp-token", "list"]).output)
    assert listed["names"] == ["alice-1"]
    assert set(listed["expires"]) == {"alice-1"}

    refused = runner.invoke(app, ["mcp-token", "add", "bob-1", "--ttl", "soon"])
    assert refused.exit_code == 2


def test_token_cli_prints_the_token_once_and_lists_names(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    runner = CliRunner()

    added = runner.invoke(app, ["mcp-token", "add", "ci"])
    assert added.exit_code == 0, added.output
    token = json.loads(added.output)["token"]
    assert token not in mcp_http.token_file().read_text()

    assert json.loads(runner.invoke(app, ["mcp-token", "list"]).output) == {"names": ["ci"]}
    assert runner.invoke(app, ["mcp-token", "revoke", "ci"]).exit_code == 0
    assert runner.invoke(app, ["mcp-token", "revoke", "ci"]).exit_code == 2


def test_http_mode_refuses_to_start_when_nobody_could_connect(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv(mcp_http.GOOGLE_CLIENT_ID_ENV, raising=False)
    monkeypatch.delenv(mcp_http.GOOGLE_CLIENT_SECRET_ENV, raising=False)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: pytest.fail("started the server"))

    result = CliRunner().invoke(app, ["mcp", "--http"])
    assert result.exit_code != 0
    assert "no Google sign-in and no machine tokens" in result.output


def test_http_mode_starts_each_session_on_the_servers_platform(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    seen: dict = {}
    monkeypatch.setattr(mcp_http, "serve", lambda config, **kwargs: seen.update(kwargs))

    result = CliRunner().invoke(app, ["--platform", "web", "mcp", "--http"])

    assert result.exit_code == 0, result.output
    assert seen["global_args"] == ["--platform", "web"]


def test_google_sign_in_requires_an_allowed_domain(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv(mcp_http.GOOGLE_CLIENT_ID_ENV, "id")
    monkeypatch.setenv(mcp_http.GOOGLE_CLIENT_SECRET_ENV, "secret")
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: pytest.fail("started the server"))

    result = CliRunner().invoke(app, ["mcp", "--http"])
    assert result.exit_code != 0
    assert "allowed domain" in result.output


# ------------------------------------------------------------------------------ uploads


def test_an_upload_link_works_once_and_only_for_its_name(tmp_path):
    link = mcp_http.create_upload_link(tmp_path, "app.apk", "https://aua.example.com/")
    grant, secret, name = urlparse(link["url"]).path.split("/")[2:]

    assert link["url"].startswith("https://aua.example.com/files/")
    remote = tmp_path / "remote"
    assert mcp_http.claim_upload(tmp_path, remote, grant, secret + "x", name) is None
    assert mcp_http.claim_upload(tmp_path, remote, grant, secret, "other.apk") is None
    claimed = mcp_http.claim_upload(tmp_path, remote, grant, secret, name)
    assert claimed is not None and str(claimed[0]) == link["path"] and claimed[1] is False
    assert mcp_http.claim_upload(tmp_path, remote, grant, secret, name) is None


def test_an_upload_link_expires(tmp_path):
    link = mcp_http.create_upload_link(tmp_path, "app.apk", "http://h", now=1000.0)
    grant, secret, name = urlparse(link["url"]).path.split("/")[2:]

    later = 1000.0 + mcp_http.UPLOAD_LINK_SECONDS + 1
    assert mcp_http.claim_upload(tmp_path, tmp_path, grant, secret, name, now=later) is None


def test_an_upload_lands_in_a_folder_of_the_workspace(tmp_path):
    workspace = tmp_path / "remote" / "session"
    workspace.mkdir(parents=True)
    link = mcp_http.create_upload_link(
        tmp_path / "uploads", "app.apk", "http://h", workspace=workspace, folder="builds"
    )
    grant, secret, name = urlparse(link["url"]).path.split("/")[2:]

    claimed = mcp_http.claim_upload(tmp_path / "uploads", tmp_path / "remote", grant, secret, name)

    assert link["path"] == str(workspace.resolve() / "builds" / "app.apk")
    assert claimed is not None and str(claimed[0]) == link["path"]


@pytest.mark.parametrize(
    ("folder", "name", "unzip"), [("../elsewhere", "app.apk", False), ("", "app.apk", True)]
)
def test_an_upload_stays_in_the_workspace_and_unzips_only_zips(tmp_path, folder, name, unzip):
    workspace = tmp_path / "remote" / "session"
    workspace.mkdir(parents=True)
    with pytest.raises(ValueError):
        mcp_http.create_upload_link(
            tmp_path / "uploads", name, "http://h", workspace=workspace, folder=folder, unzip=unzip
        )


@pytest.mark.parametrize("name", ["../x.apk", ".hidden", "a/b.apk", ""])
def test_upload_names_cannot_escape_the_upload_folder(tmp_path, name):
    with pytest.raises(ValueError):
        mcp_http.create_upload_link(tmp_path, name, "http://h")


def test_over_http_the_catalogue_swaps_the_desktop_dialog_for_uploads(tmp_path, monkeypatch):
    monkeypatch.setenv(mcp_http.PUBLIC_URL_ENV, "https://aua.example.com")
    config = make_config()
    config.cache.dir = str(tmp_path)
    server = mcp_server.build_server(Engine(config, device=FakeDevice()))

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert "upload_url" in names and "credential_request" not in names
            result = await client.call_tool("upload_url", {"name": "app.apk"})
            link = json.loads(result.content[0].text)
            assert link["url"].startswith("https://aua.example.com/files/")
            assert link["path"].startswith(str(tmp_path / "uploads"))
            refused = await client.call_tool("credential_request", {"name": "API_KEY"})
            assert refused.isError

    anyio.run(run)
    assert "credential_request" not in server.instructions
    assert "aua config exec" not in server.instructions
    assert "download_url" in server.instructions


def test_over_http_the_web_profile_also_moves_files(monkeypatch):
    monkeypatch.setenv(mcp_http.PUBLIC_URL_ENV, "https://aua.example.com")
    server = mcp_server.build_server(Engine(make_config(), device=FakeDevice()), tool_profile="web")

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            return {tool.name for tool in (await client.list_tools()).tools}

    names = anyio.run(run)
    assert {"upload_url", "download_url"} <= names and "credential_request" not in names
    assert "download_url" in server.instructions


def test_a_capture_sheet_comes_back_as_an_image(tmp_path):
    sheet = tmp_path / "sheet.png"
    sheet.write_bytes(b"png-bytes")

    block = mcp_server._image_block("capture_sheet", {"ok": True, "path": str(sheet)})

    assert block is not None and block.mimeType == "image/png"


# ---------------------------------------------------------------------------- downloads


def _workspace_with_a_recording(tmp_path: Path) -> Path:
    workspace = tmp_path / "remote" / "session"
    workspace.mkdir(parents=True)
    (workspace / "flow.mp4").write_bytes(b"video-bytes")
    return workspace


def test_a_download_link_works_once_and_only_for_its_name(tmp_path):
    workspace = _workspace_with_a_recording(tmp_path)
    downloads, remote = tmp_path / "downloads", tmp_path / "remote"
    link = mcp_http.create_download_link(
        downloads, workspace, "flow.mp4", "https://aua.example.com/"
    )
    grant, secret, name = urlparse(link["url"]).path.split("/")[2:]

    assert link["url"].startswith("https://aua.example.com/files/")
    assert link["curl"] == f"curl -fsS -o <local file> '{link['url']}'"
    assert mcp_http.claim_download(downloads, remote, grant, secret + "x", name) is None
    assert mcp_http.claim_download(downloads, remote, grant, secret, "other.mp4") is None
    source = mcp_http.claim_download(downloads, remote, grant, secret, name)
    assert source == (workspace / "flow.mp4").resolve()
    assert mcp_http.claim_download(downloads, remote, grant, secret, name) is None


def test_a_download_link_expires(tmp_path):
    workspace = _workspace_with_a_recording(tmp_path)
    downloads = tmp_path / "downloads"
    link = mcp_http.create_download_link(downloads, workspace, "flow.mp4", "http://h", now=1000.0)
    grant, secret, name = urlparse(link["url"]).path.split("/")[2:]

    later = 1000.0 + mcp_http.UPLOAD_LINK_SECONDS + 1
    claimed = mcp_http.claim_download(
        downloads, tmp_path / "remote", grant, secret, name, now=later
    )
    assert claimed is None


def test_a_download_link_refuses_a_file_swapped_for_a_link_out_of_the_workspace(tmp_path):
    workspace = _workspace_with_a_recording(tmp_path)
    downloads = tmp_path / "downloads"
    link = mcp_http.create_download_link(downloads, workspace, "flow.mp4", "http://h")
    grant, secret, name = urlparse(link["url"]).path.split("/")[2:]
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("private key")
    (workspace / "flow.mp4").unlink()
    (workspace / "flow.mp4").symlink_to(secret_file)

    assert mcp_http.claim_download(downloads, tmp_path / "remote", grant, secret, name) is None


@pytest.mark.parametrize("path", ["../../secret.txt", "{secret}", "escape.txt", "missing.mp4"])
def test_download_links_cannot_reach_files_outside_the_workspace(tmp_path, path):
    workspace = _workspace_with_a_recording(tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("private key")
    (workspace / "escape.txt").symlink_to(secret)
    (workspace / "runs").mkdir()

    with pytest.raises(ValueError, match="not a file or folder in this connection's workspace"):
        mcp_http.create_download_link(
            tmp_path / "downloads", workspace, path.format(secret=secret), "http://h"
        )
    assert not (tmp_path / "downloads").exists()


def test_a_zip_that_unpacks_past_the_cap_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_http, "UNZIP_MAX_BYTES", 10)
    archive = tmp_path / "big.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr("big.bin", b"0" * 11)

    with pytest.raises(ValueError, match="unpacks to more than"):
        mcp_http.unzip_next_to(archive)
    assert not (tmp_path / "big.bin").exists()


def test_a_folder_downloads_as_a_zip_without_the_links_in_it(tmp_path):
    workspace = _workspace_with_a_recording(tmp_path)
    run = workspace / ".aua-runs" / "smoke"
    (run / "screens").mkdir(parents=True)
    (run / "verdict.json").write_text("{}")
    (run / "screens" / "01.png").write_bytes(b"png")
    (tmp_path / "secret.txt").write_text("private key")
    (run / "key.txt").symlink_to(tmp_path / "secret.txt")
    (run / "home").symlink_to(tmp_path)
    downloads = tmp_path / "downloads"

    link = mcp_http.create_download_link(downloads, workspace, ".aua-runs/smoke", "http://h")
    grant, secret, name = urlparse(link["url"]).path.split("/")[2:]
    archive = mcp_http.claim_download(downloads, tmp_path / "remote", grant, secret, name)

    assert name == "smoke.zip" and archive is not None
    with zipfile.ZipFile(archive) as zipped:
        assert sorted(zipped.namelist()) == ["screens/01.png", "verdict.json"]


def _child_engine(tmp_path: Path, monkeypatch, workspace: Path) -> Engine:
    monkeypatch.setenv(mcp_http.PUBLIC_URL_ENV, "https://aua.example.com")
    monkeypatch.setenv(mcp_http.WORKSPACE_ENV, str(workspace))
    config = make_config()
    config.cache.dir = str(tmp_path / "cache")
    return Engine(config, device=FakeDevice())


def test_over_http_a_session_hands_out_download_links_for_its_workspace(tmp_path, monkeypatch):
    workspace = _workspace_with_a_recording(tmp_path)
    (tmp_path / "secret.txt").write_text("private key")
    server = mcp_server.build_server(_child_engine(tmp_path, monkeypatch, workspace))

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert "download_url" in names
            for path in ("flow.mp4", str(workspace / "flow.mp4")):
                result = await client.call_tool("download_url", {"path": path})
                assert json.loads(result.content[0].text)["url"].startswith(
                    "https://aua.example.com/files/"
                )
            refused = await client.call_tool("download_url", {"path": "../../secret.txt"})
            assert "workspace" in json.loads(refused.content[0].text)["error"]["message"]

    anyio.run(run)
    assert len(list((tmp_path / "cache" / "downloads").glob("*.json"))) == 2


def _frame(tmp_path: Path, name: str = "emulator-5554_screen_1.png") -> Path:
    frame = tmp_path / "cache" / "runs" / name
    frame.parent.mkdir(parents=True, exist_ok=True)
    frame.write_bytes(b"frame-bytes")
    return frame


def test_a_frame_link_works_once_and_only_for_that_frame(tmp_path):
    workspace = _workspace_with_a_recording(tmp_path)
    downloads, frames = tmp_path / "downloads", tmp_path / "cache" / "runs"
    frame = _frame(tmp_path)
    url = mcp_http.create_frame_link(downloads, frames, workspace, str(frame), "https://h/")
    grant, secret, name = urlparse(url).path.split("/")[2:]

    assert name == frame.name
    assert mcp_http.claim_download(downloads, workspace, grant, secret, name) is None
    url = mcp_http.create_frame_link(downloads, frames, workspace, str(frame), "https://h/")
    grant, secret, name = urlparse(url).path.split("/")[2:]
    claim = (downloads, workspace, grant, secret)
    assert mcp_http.claim_download(*claim, "other.png", frame_root=frames) is None
    assert mcp_http.claim_download(*claim, name, frame_root=frames) == frame.resolve()
    assert mcp_http.claim_download(*claim, name, frame_root=frames) is None


def test_a_frame_link_refuses_a_frame_swapped_for_another_file(tmp_path):
    workspace = _workspace_with_a_recording(tmp_path)
    downloads, frames = tmp_path / "downloads", tmp_path / "cache" / "runs"
    frame = _frame(tmp_path)
    secret_file = tmp_path / "secret.png"
    secret_file.write_text("private key")
    url = mcp_http.create_frame_link(downloads, frames, workspace, str(frame), "http://h")
    grant, secret, name = urlparse(url).path.split("/")[2:]
    frame.unlink()
    frame.symlink_to(secret_file)

    claimed = mcp_http.claim_download(downloads, workspace, grant, secret, name, frame_root=frames)
    assert claimed is None


@pytest.mark.parametrize(
    "path",
    [
        "{tmp}/secret.png",
        "{frames}/escape.png",
        "{frames}/notes.json",
        "emulator-5554_screen_1.png",
    ],
)
def test_frame_links_reach_only_pngs_in_the_frames_folder(tmp_path, path):
    workspace = _workspace_with_a_recording(tmp_path)
    frames = _frame(tmp_path).parent
    (tmp_path / "secret.png").write_text("private key")
    (frames / "escape.png").symlink_to(tmp_path / "secret.png")
    (frames / "notes.json").write_text("{}")
    path = path.format(tmp=tmp_path, frames=frames)

    assert mcp_http.create_frame_link(tmp_path / "downloads", frames, workspace, path, "h") is None
    assert not (tmp_path / "downloads").exists()


def test_download_url_still_refuses_a_frame_outside_the_workspace(tmp_path):
    workspace = _workspace_with_a_recording(tmp_path)
    frame = _frame(tmp_path)

    with pytest.raises(ValueError, match="not a file or folder in this connection's workspace"):
        mcp_http.create_download_link(tmp_path / "downloads", workspace, str(frame), "http://h")


def test_over_http_an_observed_frame_comes_as_a_link_not_as_an_image(tmp_path, monkeypatch):
    workspace = _workspace_with_a_recording(tmp_path)
    engine = _child_engine(tmp_path, monkeypatch, workspace)
    server = mcp_server.build_server(engine)
    downloads, frames = tmp_path / "cache" / "downloads", tmp_path / "cache" / "runs"

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            analyzed = await client.call_tool(
                "analyze_screen", {"source": "hierarchy", "with_image": True}
            )
            acted = await client.call_tool("key_and_analyze", {"name": "back", "with_image": True})
            frame = json.loads(analyzed.content[0].text)["meta"]["raw_image"]
            refused = await client.call_tool("download_url", {"path": frame})
            return analyzed, acted, refused

    analyzed, acted, refused = anyio.run(run)
    assert "workspace" in json.loads(refused.content[0].text)["error"]["message"]
    metas = [
        json.loads(analyzed.content[0].text)["meta"],
        json.loads(acted.content[0].text)["observation"]["meta"],
    ]
    for result, meta in zip((analyzed, acted), metas, strict=True):
        assert [block.type for block in result.content] == ["text"]
        frame = Path(meta["raw_image"])
        assert frame.parent == frames
        assert meta["raw_image_url"].startswith("https://aua.example.com/files/")
        grant, secret, name = meta["raw_image_url"].split("/")[-3:]
        fetched = mcp_http.claim_download(
            downloads, workspace, grant, secret, name, frame_root=frames
        )
        assert fetched == frame.resolve()
    kept = [f for f in (tmp_path / "cache").rglob("*") if f.is_file() and f.parent != downloads]
    assert kept and not any(b"/files/" in f.read_bytes() for f in kept)


def test_over_http_a_screenshot_still_comes_back_as_an_image(tmp_path, monkeypatch):
    workspace = _workspace_with_a_recording(tmp_path)
    server = mcp_server.build_server(_child_engine(tmp_path, monkeypatch, workspace))

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            return await client.call_tool("screenshot", {"path": str(workspace / "shot.png")})

    result = anyio.run(run)
    assert not result.isError, result
    assert [block.type for block in result.content] == ["text", "image"]


def test_over_http_files_stay_after_finish_and_go_at_the_next_session_start(tmp_path, monkeypatch):
    workspace = _workspace_with_a_recording(tmp_path)
    (workspace / ".aua-runs" / "smoke").mkdir(parents=True)
    kept = tmp_path / "elsewhere"
    kept.mkdir()
    (kept / "notes.txt").write_text("not the session's")
    (workspace / "linked").symlink_to(kept)
    engine = _child_engine(tmp_path, monkeypatch, workspace)
    monkeypatch.setattr(mcp_server, "_LAST_SESSION_FINISHED_AT", None)
    monkeypatch.setattr(engine, "session_start", lambda goal, **_: {"ok": True})
    monkeypatch.setattr(engine, "session_finish", lambda **_: {"ok": True, "terminated": True})
    server = mcp_server.build_server(engine)
    uploaded = workspace / "builds" / "app.apk"

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            await client.call_tool("session_start", {"goal": "record a flow"})
            assert (workspace / "flow.mp4").exists()
            await client.call_tool("session_finish", {})
            assert (workspace / "flow.mp4").exists()
            uploaded.write_bytes(b"apk")
            later = time.time() + 5
            os.utime(uploaded, (later, later))
            result = await client.call_tool("session_start", {"goal": "record a flow"})
            started = json.loads(result.content[0].text)
            assert started["remote_files"]["workspace"] == str(workspace)
            assert "next session_start" in started["remote_files"]["note"]

    (workspace / "builds").mkdir()
    anyio.run(run)
    assert [path.name for path in workspace.rglob("*")] == ["builds", "app.apk"]
    assert (kept / "notes.txt").exists()


def test_the_server_keeps_idle_connections_longer_than_a_proxy_does(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv(mcp_http.GOOGLE_CLIENT_ID_ENV, raising=False)
    monkeypatch.delenv(mcp_http.GOOGLE_CLIENT_SECRET_ENV, raising=False)
    started: dict[str, object] = {}
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: started.update(kw))
    mcp_http.add_token("ci")
    config = make_config()
    config.cache.dir = str(tmp_path / "cache")

    mcp_http.serve(config, host="127.0.0.1", port=8765, tool_profile="full")

    assert started["timeout_keep_alive"] > 90


def test_the_server_removes_workspaces_a_crashed_server_left_behind(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv(mcp_http.GOOGLE_CLIENT_ID_ENV, raising=False)
    monkeypatch.delenv(mcp_http.GOOGLE_CLIENT_SECRET_ENV, raising=False)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: None)
    mcp_http.add_token("ci")
    config = make_config()
    config.cache.dir = str(tmp_path / "cache")
    stale = tmp_path / "cache" / "remote" / "stale"
    live = tmp_path / "cache" / "remote" / "live"
    stale.mkdir(parents=True)
    live.mkdir()
    day_ago = time.time() - mcp_http.WORKSPACE_KEEP_SECONDS - 60
    os.utime(stale, (day_ago, day_ago))

    mcp_http.serve(config, host="127.0.0.1", port=8765, tool_profile="full")

    assert not stale.exists() and live.is_dir()


def test_a_local_session_start_has_no_remote_files(monkeypatch):
    monkeypatch.delenv(mcp_http.PUBLIC_URL_ENV, raising=False)
    monkeypatch.delenv(mcp_http.WORKSPACE_ENV, raising=False)
    engine = Engine(make_config(), device=FakeDevice())
    monkeypatch.setattr(engine, "session_start", lambda goal, **_: {"ok": True})
    server = mcp_server.build_server(engine)

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool("session_start", {"goal": "record a flow"})
            return json.loads(result.content[0].text)

    assert "remote_files" not in anyio.run(run)


# ------------------------------------------------------------------------- the relay


@pytest.mark.parametrize("closed", ["client_input", "client_output", "client_receiver"])
def test_remote_disconnect_stops_both_directions_and_removes_workspace(tmp_path, closed):
    child = (
        "import sys\n"
        "print('{\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{}}', flush=True)\n"
        "sys.stdin.read()"
    )
    app = mcp_http._StdioChildApp(
        [sys.executable, "-c", child], workspace_root=tmp_path, exit_grace=2,
    )

    async def simulate():
        send, receive = anyio.create_memory_object_stream(1)
        output, reader = anyio.create_memory_object_stream(1)
        async with send, receive, output, reader:
            if closed == "client_input":
                await receive.aclose()
            elif closed == "client_output":
                await output.aclose()
            else:
                await reader.aclose()
            with anyio.fail_after(5):
                await app.run(receive, output, None)

    anyio.run(simulate)
    assert not list(tmp_path.iterdir())


def test_remote_relay_preserves_unexpected_reader_error(tmp_path):
    class FailedReader:
        async def receive(self):
            raise RuntimeError("test receiver fault")

    app = mcp_http._StdioChildApp(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], workspace_root=tmp_path,
    )
    with pytest.raises(ExceptionGroup) as error:
        anyio.run(app.run, FailedReader(), None, None)
    assert error.value.subgroup(RuntimeError) is not None
    assert "test receiver fault" in repr(error.value)
    assert not list(tmp_path.iterdir())


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def http_server(tmp_path):
    script = tmp_path / "fake_aua.py"
    script.write_text(_FAKE_SERVER)
    token_path = tmp_path / "tokens.json"
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    asgi = mcp_http.build_app(
        child_command=[sys.executable, str(script)],
        upload_root=tmp_path / "uploads",
        download_root=tmp_path / "downloads",
        workspace_root=tmp_path / "remote",
        frame_root=tmp_path / "cache" / "runs",
        public_url=base,
        token_path=token_path,
        child_exit_grace=5,
    )
    server = uvicorn.Server(uvicorn.Config(asgi, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        assert time.time() < deadline, "server did not start"
        time.sleep(0.05)
    yield base, token_path, tmp_path / "uploads"
    server.should_exit = True
    thread.join(timeout=15)


def _session_text(base: str, token: str) -> tuple[list[str], dict]:
    async def run():
        headers = {"Authorization": f"Bearer {token}"}
        async with (
            streamablehttp_client(f"{base}/mcp", headers=headers) as (read, write, _),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            tools = [tool.name for tool in (await session.list_tools()).tools]
            result = await session.call_tool("whoami", {})
            return tools, json.loads(result.content[0].text)

    return anyio.run(run)


def test_each_session_gets_its_own_aua_mcp_process(http_server):
    base, token_path, _ = http_server
    token = mcp_http.add_token("alice", token_path)

    tools, first = _session_text(base, token)
    _, second = _session_text(base, token)

    assert tools == ["whoami"]
    assert first["url"] == base
    assert first["pid"] != second["pid"]


def test_each_session_runs_in_its_own_workspace_removed_when_it_ends(http_server, tmp_path):
    base, token_path, _ = http_server
    token = mcp_http.add_token("alice", token_path)

    _, first = _session_text(base, token)
    _, second = _session_text(base, token)

    workspace = Path(first["workspace"])
    assert workspace.parent == tmp_path / "remote"
    assert Path(first["cwd"]).resolve() == workspace.resolve()
    assert first["mode"] == 0o700
    assert second["workspace"] != first["workspace"]
    deadline = time.time() + 10
    while workspace.exists() or Path(second["workspace"]).exists():
        assert time.time() < deadline, "a workspace outlived its session"
        time.sleep(0.05)


def test_mcp_needs_a_known_token(http_server):
    base, token_path, _ = http_server
    mcp_http.add_token("alice", token_path)
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

    missing = httpx.post(f"{base}/mcp", json=body)
    wrong = httpx.post(f"{base}/mcp", json=body, headers={"Authorization": "Bearer nope"})

    assert missing.status_code == 401 and wrong.status_code == 401
    assert missing.headers["www-authenticate"].startswith("Bearer")


def test_a_file_arrives_through_its_upload_link_once(http_server):
    base, _, upload_root = http_server
    link = mcp_http.create_upload_link(upload_root, "app.apk", base)

    first = httpx.put(link["url"], content=b"apk-bytes")
    again = httpx.put(link["url"], content=b"other")

    assert first.status_code == 200, first.text
    assert Path(link["path"]).read_bytes() == b"apk-bytes"
    assert again.status_code == 404
    assert httpx.get(f"{base}/healthz").json()["status"] == "ok"


def _zip(path: Path, members: dict[str, tuple[bytes, int]]) -> Path:
    with zipfile.ZipFile(path, "w") as zipped:
        for name, (data, mode) in members.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            zipped.writestr(info, data)
    return path


def test_an_uploaded_app_bundle_is_unzipped_in_the_workspace(http_server, tmp_path):
    base, _, upload_root = http_server
    workspace = tmp_path / "remote" / "session"
    workspace.mkdir(parents=True)
    bundle = _zip(
        tmp_path / "MyApp.app.zip",
        {"MyApp.app/MyApp": (b"binary", 0o755), "MyApp.app/Info.plist": (b"plist", 0o644)},
    )
    link = mcp_http.create_upload_link(
        upload_root, "MyApp.app.zip", base, workspace=workspace, unzip=True
    )

    response = httpx.put(link["url"], content=bundle.read_bytes())

    assert response.status_code == 200, response.text
    assert response.json()["extracted"] == [str(workspace.resolve() / "MyApp.app")]
    assert (workspace / "MyApp.app" / "MyApp").stat().st_mode & 0o111


def test_an_upload_whose_members_escape_is_not_unzipped(http_server, tmp_path):
    base, _, upload_root = http_server
    workspace = tmp_path / "remote" / "session"
    workspace.mkdir(parents=True)
    bad = _zip(tmp_path / "bad.zip", {"../escaped.txt": (b"x", 0o644)})
    link = mcp_http.create_upload_link(
        upload_root, "bad.zip", base, workspace=workspace, unzip=True
    )

    response = httpx.put(link["url"], content=bad.read_bytes())

    assert response.status_code == 400
    assert not (workspace.parent / "escaped.txt").exists()


def test_a_file_leaves_through_its_download_link_once(http_server, tmp_path):
    base, _, _ = http_server
    workspace = _workspace_with_a_recording(tmp_path)
    (workspace / "flow 2.mp4").write_bytes(b"second take")
    link = mcp_http.create_download_link(tmp_path / "downloads", workspace, "flow 2.mp4", base)

    first = httpx.get(link["url"])
    again = httpx.get(link["url"])

    assert first.status_code == 200, first.text
    assert first.content == b"second take"
    assert again.status_code == 404
    assert "download_url" in again.json()["hint"]


def test_a_frame_leaves_through_its_link_once(http_server, tmp_path):
    base, _, _ = http_server
    workspace = _workspace_with_a_recording(tmp_path)
    frame = _frame(tmp_path)
    url = mcp_http.create_frame_link(
        tmp_path / "downloads", frame.parent, workspace, str(frame), base
    )

    first = httpx.get(url)
    again = httpx.get(url)

    assert first.status_code == 200, first.text
    assert first.content == b"frame-bytes"
    assert first.headers["cache-control"] == "no-store"
    assert again.status_code == 404


# ------------------------------------------------------------------------ Google sign-in


class _FakeGoogle:
    """Answers the token and userinfo calls the provider makes."""

    def __init__(self, account: dict):
        self.account = account

    def __call__(self):
        account = self.account

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/token":
                assert parse_qs(request.content.decode())["code"] == ["google-code"]
                return httpx.Response(200, json={"access_token": "google-access"})
            assert request.headers["authorization"] == "Bearer google-access"
            return httpx.Response(200, json=account)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _provider(tmp_path, account: dict) -> GoogleAuthProvider:
    return GoogleAuthProvider(
        GoogleSettings(client_id="gid", client_secret="gsecret", allowed_domains=("example.com",)),
        public_url="https://aua.example.com",
        token_path=tmp_path / "tokens.json",
        state_path=tmp_path / "oauth.json",
        http_client=_FakeGoogle(account),
    )


async def _sign_in(provider: GoogleAuthProvider) -> tuple[object, str]:
    from mcp.server.auth.provider import AuthorizationParams
    from mcp.shared.auth import OAuthClientInformationFull
    from pydantic import AnyUrl

    client = OAuthClientInformationFull(
        client_id="claude", redirect_uris=[AnyUrl("http://localhost:9999/cb")]
    )
    await provider.register_client(client)
    params = AuthorizationParams(
        state="client-state",
        scopes=[],
        code_challenge="challenge",
        redirect_uri=AnyUrl("http://localhost:9999/cb"),
        redirect_uri_provided_explicitly=True,
    )
    google_url = await provider.authorize(client, params)
    query = parse_qs(urlparse(google_url).query)
    assert query["hd"] == ["example.com"]
    assert query["redirect_uri"] == ["https://aua.example.com/oauth/google/callback"]
    back = await provider.complete_google_login(query["state"][0], "google-code")
    return client, back


def test_an_allowed_workspace_account_signs_in_and_keeps_its_tokens(tmp_path):
    account = {"email": "Alice@Example.com", "email_verified": True, "hd": "example.com"}
    provider = _provider(tmp_path, account)

    async def run():
        client, back = await _sign_in(provider)
        query = parse_qs(urlparse(back).query)
        assert back.startswith("http://localhost:9999/cb") and query["state"] == ["client-state"]
        code = await provider.load_authorization_code(client, query["code"][0])
        tokens = await provider.exchange_authorization_code(client, code)
        assert await provider.load_authorization_code(client, query["code"][0]) is None

        restarted = _provider(tmp_path, account)
        access = await restarted.load_access_token(tokens.access_token)
        assert access.subject == "alice@example.com"
        refresh = await restarted.load_refresh_token(client, tokens.refresh_token)
        renewed = await restarted.exchange_refresh_token(client, refresh, [])
        assert await restarted.load_refresh_token(client, tokens.refresh_token) is None
        assert (
            await restarted.load_access_token(renewed.access_token)
        ).subject == "alice@example.com"
        assert tokens.access_token not in (tmp_path / "oauth.json").read_text()

    anyio.run(run)


@pytest.mark.parametrize(
    "account",
    [
        {"email": "bob@gmail.com", "email_verified": True},
        {"email": "eve@other.com", "email_verified": True, "hd": "other.com"},
        {"email": "carol@example.com", "email_verified": False, "hd": "example.com"},
        {"email": "dave@elsewhere.com", "email_verified": True, "hd": "example.com"},
    ],
)
def test_other_google_accounts_are_refused(tmp_path, account):
    provider = _provider(tmp_path, account)

    with pytest.raises(SignInRefused):
        anyio.run(_sign_in, provider)


def test_machine_tokens_still_work_beside_google_sign_in(tmp_path):
    provider = _provider(tmp_path, {})
    token = mcp_http.add_token("ci", tmp_path / "tokens.json")

    access = anyio.run(provider.load_access_token, token)
    assert access.subject == "token:ci"
    assert anyio.run(provider.load_access_token, "unknown") is None


def test_clients_find_the_sign_in_from_the_mcp_endpoint(tmp_path):
    from starlette.testclient import TestClient

    google = GoogleSettings(
        client_id="gid", client_secret="gsecret", allowed_domains=("example.com",)
    )
    asgi = mcp_http.build_app(
        child_command=["true"],
        upload_root=tmp_path / "uploads",
        download_root=tmp_path / "downloads",
        workspace_root=tmp_path / "remote",
        public_url="https://aua.example.com",
        token_path=tmp_path / "tokens.json",
        google=google,
    )
    with TestClient(asgi, base_url="https://aua.example.com") as client:
        denied = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert denied.status_code == 401
        assert "/.well-known/oauth-protected-resource/mcp" in denied.headers["www-authenticate"]
        resource = client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert resource["authorization_servers"] == ["https://aua.example.com/"]
        server = client.get("/.well-known/oauth-authorization-server").json()
        assert server["registration_endpoint"] == "https://aua.example.com/register"
        callback = client.get("/oauth/google/callback?state=unknown&code=x")
        assert callback.status_code == 403


def test_a_pinned_owner_process_separates_sessions_of_one_server(monkeypatch) -> None:
    import os

    from android_ui_analyser import leases

    monkeypatch.setenv(leases.OWNER_PID_ENV, str(os.getpid()))

    owner = leases.resolve_owner()

    assert owner.startswith(f"pid-{os.getpid()}-")
    assert owner.pid == os.getpid()


def test_over_http_report_player_links_the_player_for_pages_on_the_agents_machine(
    tmp_path, monkeypatch
):
    workspace = _workspace_with_a_recording(tmp_path)
    engine = _child_engine(tmp_path, monkeypatch, workspace)

    result = mcp_server._dispatch(engine, "report_player", {"pages": ["/agent/report/index.html"]})

    assert result["player"]["url"].startswith("https://aua.example.com/files/")
    assert "</body>" in result["inline"]
    grant, secret, name = result["player"]["url"].split("/")[-3:]
    fetched = mcp_http.claim_download(
        tmp_path / "cache" / "downloads", workspace, grant, secret, name
    )
    assert fetched is not None and fetched.read_bytes() == report.PLAYER.read_bytes()


def test_over_http_report_player_still_edits_a_page_in_the_workspace(tmp_path, monkeypatch):
    workspace = _workspace_with_a_recording(tmp_path)
    page = workspace / "index.html"
    page.write_text("<html><body><video src='flow.mp4' controls></video></body></html>")
    engine = _child_engine(tmp_path, monkeypatch, workspace)

    result = mcp_server._dispatch(engine, "report_player", {"pages": [str(page)]})

    assert result["pages"] == [{"page": str(page), "player": "inlined"}]
    assert "<script data-video-player>" in page.read_text()


def test_over_http_report_publish_is_refused(tmp_path, monkeypatch):
    engine = _child_engine(tmp_path, monkeypatch, _workspace_with_a_recording(tmp_path))

    with pytest.raises(UsageError) as refused:
        mcp_server._dispatch(engine, "report_publish", {"folder": "report"})

    assert "aua report publish" in str(refused.value.hint)
