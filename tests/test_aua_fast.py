"""Smoke tests for the C ``aua-fast`` daemon shim (no real device required)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "native" / "aua-fast"
BINARY = NATIVE / "aua-fast"


@pytest.fixture(scope="module")
def aua_fast() -> Path:
    subprocess.run(["make", "-C", str(NATIVE)], check=True)
    assert BINARY.is_file()
    return BINARY


def _serve_once(sock_path: Path, handler) -> threading.Event:
    """Bind a one-shot unix server; return an Event that is set once listening."""
    if sock_path.exists():
        sock_path.unlink()
    ready = threading.Event()

    def run() -> None:
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(sock_path))
            srv.listen(1)
            srv.settimeout(5.0)
            ready.set()
            conn, _ = srv.accept()
            with conn:
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                line = buf.split(b"\n", 1)[0]
                req = json.loads(line.decode())
                resp = handler(req)
                conn.sendall((json.dumps(resp) + "\n").encode())
        finally:
            srv.close()
            if sock_path.exists():
                sock_path.unlink()

    threading.Thread(target=run, daemon=True).start()
    assert ready.wait(timeout=2.0), f"mock daemon failed to bind {sock_path}"
    # Brief settle so the accept() is armed after listen().
    time.sleep(0.02)
    return ready


def test_aua_fast_ping(aua_fast: Path) -> None:
    sock = Path(f"/tmp/aua-fast-test-{os.getpid()}-ping.sock")

    def handler(req: dict) -> dict:
        assert req["cmd"] == "ping"
        return {"ok": True, "result": {"pong": True, "version": "test"}}

    _serve_once(sock, handler)
    env = {**os.environ, "AUA_DAEMON_SOCKET": str(sock)}
    proc = subprocess.run(
        [str(aua_fast), "ping"], capture_output=True, text=True, env=env, timeout=5
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    data = json.loads(proc.stdout)
    assert data["pong"] is True


def test_aua_fast_tap_request_shape(aua_fast: Path) -> None:
    sock = Path(f"/tmp/aua-fast-test-{os.getpid()}-tap.sock")
    seen: dict = {}

    def handler(req: dict) -> dict:
        seen.update(req)
        return {"ok": True, "result": {"ok": True, "action": "tap", "id": 4}}

    _serve_once(sock, handler)
    env = {**os.environ, "AUA_DAEMON_SOCKET": str(sock)}
    proc = subprocess.run(
        [str(aua_fast), "tap", "4"], capture_output=True, text=True, env=env, timeout=5
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert seen["cmd"] == "tap"
    assert seen["args"]["element_id"] == 4
    out = json.loads(proc.stdout)
    assert out["action"] == "tap"


def test_aua_fast_has_miss_exit_1(aua_fast: Path) -> None:
    sock = Path(f"/tmp/aua-fast-test-{os.getpid()}-has.sock")

    def handler(req: dict) -> dict:
        return {"ok": True, "result": {"found": False, "source": None}}

    _serve_once(sock, handler)
    env = {**os.environ, "AUA_DAEMON_SOCKET": str(sock)}
    proc = subprocess.run(
        [str(aua_fast), "has", "Nope"], capture_output=True, text=True, env=env, timeout=5
    )
    assert proc.returncode == 1


def test_aua_fast_analyze_default_source(aua_fast: Path) -> None:
    sock = Path(f"/tmp/aua-fast-test-{os.getpid()}-analyze.sock")
    seen: dict = {}

    def handler(req: dict) -> dict:
        seen.update(req)
        return {"ok": True, "result": {"elements": [], "meta": {}}}

    _serve_once(sock, handler)
    env = {**os.environ, "AUA_DAEMON_SOCKET": str(sock)}
    proc = subprocess.run(
        [str(aua_fast), "analyze"], capture_output=True, text=True, env=env, timeout=5
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert seen["cmd"] == "analyze"
    assert seen["args"]["source"] == "auto"


@pytest.mark.parametrize("command", ["tap", "input", "tap-and-analyze", "input-and-analyze"])
def test_fast_actions_preserve_stable_identity_and_text(aua_fast, command):
    sock = Path(f"/tmp/aua-fast-test-{os.getpid()}-stable.sock")
    seen = {}
    handle = "el:" + "ed" * 16
    value = 'A "quote" and a newline\n'

    def handler(req):
        seen.update(req)
        return {"ok": True, "result": {"child": {"ok": False}, "id": handle}}

    _serve_once(sock, handler)
    args = [value] if command.startswith("input") else []
    proc = subprocess.run(
        [aua_fast, command, handle, *args], env={**os.environ, "AUA_DAEMON_SOCKET": str(sock)},
        capture_output=True, text=True, timeout=5,
    )
    assert proc.returncode == 0 and json.loads(proc.stdout)["id"] == handle
    assert seen == {"cmd": command.split("-")[0], "args": {
        "selector": {"key": handle}, "observe": True, **({"text": value} if args else {}),
    }}


def test_fast_read_keeps_large_frames_and_only_the_outer_result(aua_fast):
    sock = Path(f"/tmp/aua-fast-test-{os.getpid()}-large.sock")
    result = {"elements": [{"text": '}}}"\\' + "z" * 1_200_000}], "ok": True}
    _serve_once(sock, lambda _: {"ok": True, "meta": {"result": "wrong"}, "result": result})
    proc = subprocess.run(
        [aua_fast, "analyze"], env={**os.environ, "AUA_DAEMON_SOCKET": str(sock)},
        capture_output=True, text=True, timeout=5,
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == result


def test_fast_does_not_repeat_an_action_after_losing_the_reply(aua_fast, tmp_path):
    # macOS temp paths can exceed the unix socket limit.
    sock = Path(f"/tmp/aua-fast-test-{os.getpid()}-lost.sock")
    marker = tmp_path / "aua"
    marker.write_text("#!/bin/sh\necho repeated\n")
    marker.chmod(0o700)
    try:
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(sock))
            server.listen(1)
            server.settimeout(4)
            with subprocess.Popen(
                [aua_fast, "tap", "4"],
                env={**os.environ, "AUA_DAEMON_SOCKET": str(sock), "PATH": str(tmp_path)},
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ) as child:
                conn, _ = server.accept()
                with conn:
                    assert json.loads(conn.makefile().readline())["cmd"] == "tap"
                    conn.sendall(b'{"ok":true,"result":{"ok":true}')
                stdout, stderr = child.communicate(timeout=4)
                assert not stdout and child.returncode != 0 and "outcome unknown" in stderr
    finally:
        sock.unlink(missing_ok=True)


@pytest.mark.parametrize("args", [
    ["tap", "4bad"], ["tap", "4", "--until", "text:Done", "--with-image"],
    ["tap", "1", "--until", "text:One", "--until", "text:Two"],
    ["input", "1", "fixture", "--until-poll", "60"],
    ["click", "2", "--until", "text:Ready", "--until-timeout", "999999999999"],
    ["analyze", "--no-cache"], ["input", "--rid", "field", "text"],
])
def test_fast_preserves_flags_and_does_not_guess_at_partial_numbers(aua_fast, tmp_path, args):
    cli = tmp_path / "aua"
    cli.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    cli.chmod(0o700)
    # A too-long socket would be refused by the fast path. The CLI must run before connecting.
    result = subprocess.run(
        [aua_fast, *args], env={**os.environ, "PATH": str(tmp_path), "AUA_DAEMON_SOCKET": "x"*150},
        capture_output=True, text=True, timeout=5, check=True,
    )
    assert result.stdout.splitlines()[1:] == args[1:]


@pytest.mark.parametrize(
    "command", ["tap", "click-and-analyze", "input", "key", "scroll-and-analyze", "select-option"]
)
def test_fast_verified_actions_send_one_guarded_request(aua_fast, command):
    sock = Path(f"/tmp/aua-fast-test-{os.getpid()}-verify.sock")
    seen = {}
    handle = "el:" + "fedc" * 8
    condition = 'text:Saved "ok",!text:Saving'
    values = {
        "input": [handle, 'a quote " and \nnewline'],
        "key": ["ArrowRight"],
        "scroll-and-analyze": ["page-down", "--from", handle],
        "select-option": [handle, "--value", ""],
    }
    args = values.get(command, [handle])

    def handler(req):
        seen.update(req)
        return {"ok": True, "result": {"ok": True, "await_outcome": "satisfied"}}

    _serve_once(sock, handler)
    proc = subprocess.run(
        [aua_fast, command, *args, "--until", condition, "--until-poll", "45",
         "--until-timeout", "2000"],
        env={**os.environ, "AUA_DAEMON_SOCKET": str(sock), "AUA_FAST_COMPACT": "1"},
        capture_output=True, text=True, timeout=5,
    )
    assert proc.returncode == 0 and json.loads(proc.stdout)["await_outcome"] == "satisfied"
    op = "tap" if command.startswith("click") else command.split("-")[0]
    if command == "select-option":
        op = "select_option"
        assert seen["args"]["value"] == ""
    assert seen["cmd"] == f"verify_{op}" and seen["compact"] is True
    assert seen["until"] == condition and seen["until_timeout"] == 2000 and seen["until_poll"] == 45
    assert seen["args"]["observe"] is True
    if op != "key":
        assert seen["args"]["selector"] == {"key": handle}
    if op == "scroll":
        assert seen["args"]["direction"] == "page-down"
    if op == "input":
        assert seen["args"]["text"] == args[1]


@pytest.mark.parametrize("command,cmd,key", [
    ("open", "open_link", "uri"), ("menu", "menu", "path"),
    ("menu-and-analyze", "menu", "path"), ("window", "app_window", "title"),
])
def test_fast_desktop_commands_send_one_name(aua_fast, command, cmd, key):
    sock = Path(f"/tmp/aua-fast-test-{os.getpid()}-desktop.sock")
    seen = {}

    def handler(req):
        seen.update(req)
        return {"ok": True, "result": {"ok": True}}

    _serve_once(sock, handler)
    proc = subprocess.run(
        [aua_fast, command, 'File > "Export"…'],
        env={**os.environ, "AUA_DAEMON_SOCKET": str(sock)}, capture_output=True, text=True, timeout=5,
    )
    assert proc.returncode == 0, proc.stderr
    assert seen["cmd"] == cmd and seen["args"] == {key: 'File > "Export"…', "observe": True}


def test_legacy_daemon_cannot_cause_a_second_unverified_action(aua_fast, tmp_path):
    sock = Path(f"/tmp/aua-fast-test-{os.getpid()}-old.sock")
    cli = tmp_path / "aua"
    cli.write_text("#!/bin/sh\necho unverified\n")
    cli.chmod(0o700)
    _serve_once(sock, lambda _: {"ok": False, "error": {"code": "unknown_command"}})
    proc = subprocess.run(
        [aua_fast, "tap", "1", "--until", "text:Ready"],
        env={**os.environ, "AUA_DAEMON_SOCKET": str(sock), "PATH": str(tmp_path)},
        capture_output=True, text=True, timeout=5,
    )
    assert proc.returncode != 0 and not proc.stdout
    assert json.loads(proc.stderr)["error"]["code"] == "unknown_command"


@pytest.mark.parametrize("args", [["click","4","--until","text:Done"], ["tap", "--rid", "button"]])
def test_strict_warm_mode_never_launches_another_client(aua_fast, tmp_path, args):
    cli = tmp_path / "aua"
    cli.write_text("#!/bin/sh\necho fallback\n")
    cli.chmod(0o700)
    env = {**os.environ, "PATH": str(tmp_path), "AUA_DAEMON_SOCKET":f"/tmp/missing-{os.getpid()}.sock",
           "AUA_FAST_REQUIRE_DAEMON":"1"}
    proc = subprocess.run([aua_fast, *args], env=env, capture_output=True, text=True, timeout=5)
    assert proc.returncode != 0 and not proc.stdout and "no action sent" in proc.stderr
