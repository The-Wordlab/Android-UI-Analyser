"""Local CLI metadata probes. No prompts, thread creation, credential files or UI input."""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from . import __version__

# Only run metadata commands from normal installation directories, never a project,
# node_modules/.bin, a working-directory entry, a configured shell command or a plugin.
_BINARIES = {
    "codex": ("codex",),
    "claude": ("claude",),
    "cursor": ("cursor-agent",),
    "gemini": ("gemini",),
    "opencode": ("opencode",),
    "copilot": ("copilot",),
}
_MAX_RESPONSE = 1 << 20
_TIMEOUT = 8.0
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,95}")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")


def _paths() -> list[Path]:
    home = Path.home()
    system = [Path(p) for p in ("/usr/local/bin", "/opt/homebrew/bin", "/usr/bin", "/bin")]
    personal = [home / p for p in (".local/bin", ".npm-global/bin", ".bun/bin", ".opencode/bin")]
    # Preserve the user's version preference *within* the trusted directories.
    allowed = [*personal, *system, Path("/Applications/Codex.app/Contents/Resources")]
    for item in os.get_exec_path():
        path = Path(item)
        if (
            path.is_absolute()
            and ".." not in path.parts
            and path.match("*/.nvm/versions/node/*/bin")
        ) and path.is_relative_to(home / ".nvm/versions/node"):
            allowed.append(path)
    current = [Path(item) for item in os.get_exec_path() if Path(item) in allowed]
    return list(dict.fromkeys([*current, *allowed]))


def _trusted(binary: Path) -> bool:
    """Reject project-local shims, foreign owners and world-writable targets."""
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return False
    try:
        target = binary.resolve(strict=True)
        roots = (
            Path("/usr"),
            Path("/opt/homebrew"),
            Path("/Applications"),
            *(Path.home() / p for p in (".local", ".npm-global", ".bun", ".opencode", ".nvm")),
        )
        if not any(target.is_relative_to(root) for root in roots):
            return False
        if hasattr(os, "getuid"):
            for path in (binary.parent, target.parent, target):
                mode = path.stat()
                if mode.st_uid not in (0, os.getuid()) or mode.st_mode & 0o002:
                    return False
        return True
    except (OSError, RuntimeError):
        return False


def installed() -> dict[str, Path]:
    paths = _paths()
    result = {}
    for agent, commands in _BINARIES.items():
        for directory in paths:
            for command in commands:
                binary = directory / command
                if _trusted(binary):
                    result[agent] = binary
                    break
            if agent in result:
                break
    return result


def _environment() -> dict[str, str]:
    # The unmodified CLI can use its own login. No API keys, token variables, agent
    # context, inherited project hooks, NODE_OPTIONS or custom endpoint overrides.
    env = {
        k: os.environ[k]
        for k in ("HOME", "USER", "LOGNAME", "LANG", "TMPDIR", "SYSTEMROOT")
        if k in os.environ
    }
    env.update(
        PATH=os.pathsep.join(map(str, _paths())),
        TERM="dumb",
        NO_COLOR="1",
        NO_OPEN_BROWSER="1",
        NO_UPDATE_NOTIFIER="1",
        DISABLE_AUTOUPDATER="1",
        CI="1",
    )
    return env


def _stop(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()


@contextlib.contextmanager
def _metadata_process(command: list[str]) -> Iterator[subprocess.Popen[bytes]]:
    with (
        tempfile.TemporaryDirectory(prefix="aua-discovery-") as cwd,
        subprocess.Popen(
            command,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_environment(),
            start_new_session=True,
        ) as process,
    ):
        timer = threading.Timer(_TIMEOUT, _stop, (process,))
        timer.daemon = True
        timer.start()
        try:
            yield process
        finally:
            timer.cancel()
            if process.stdin:
                with contextlib.suppress(OSError):
                    process.stdin.close()
            try:
                process.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                _stop(process)


def _output(binary: Path, *args: str) -> str:
    with _metadata_process([str(binary), *args]) as process:
        assert process.stdin and process.stdout
        process.stdin.close()
        raw = process.stdout.read(_MAX_RESPONSE + 1)
        code = process.wait(timeout=0.5)
        if len(raw) > _MAX_RESPONSE:
            return ""
        if code != 0:
            # Claude emits structured logged-out status and exits 1. Never accept a
            # positive account claim from an unsuccessful metadata process.
            if (
                code == 1
                and args == ("auth", "status", "--json")
                and raw
                and json.loads(raw).get("loggedIn") is False
            ):
                return '{"loggedIn":false}'
            return ""
        return raw.decode("utf-8", errors="replace")


def _rpc(
    process: subprocess.Popen[bytes],
    method: str,
    params: dict[str, Any],
    index: int | None,
) -> dict[str, Any]:
    """The stdio App Server protocol, limited to startup and metadata reads."""
    assert process.stdin and process.stdout
    request: dict[str, Any] = {"method": method, "params": params}
    if index is not None:
        request["id"] = index
    process.stdin.write((json.dumps(request) + "\n").encode())
    process.stdin.flush()
    if index is None:
        return {}
    for _ in range(32):
        line = process.stdout.readline(_MAX_RESPONSE + 1)
        if not line or len(line) > _MAX_RESPONSE:
            break
        message = json.loads(line)
        if message.get("id") == index and isinstance(message.get("result"), dict):
            return message["result"]
        if message.get("id") == index:
            break
    raise ValueError("metadata unavailable")


def _codex_model(row: dict[str, Any]) -> dict[str, Any] | None:
    slug = row.get("model")
    if row.get("hidden") or not isinstance(slug, str) or not _MODEL.fullmatch(slug):
        return None
    efforts = {
        opt.get("reasoningEffort")
        for opt in row.get("supportedReasoningEfforts") or []
        if isinstance(opt, dict)
    }
    description = str(row.get("description", "")).casefold()
    # Persist only derived capabilities. Descriptions can contain arbitrary server text.
    return {
        "id": slug,
        "image": "image" in (row.get("inputModalities") or []),
        "default": row.get("isDefault") is True,
        "effort": next((x for x in ("low", "minimal", "none") if x in efforts), None),
        "previous": bool(row.get("upgrade"))
        or any(
            word in description
            for word in ("previous generation", "deprecated", "legacy", "retired")
        ),
        "fast": any(word in description for word in ("fast", "efficient", "low latency")),
        "economical": any(
            word in description for word in ("affordable", "inexpensive", "low-cost")
        ),
        "visual": any(word in description for word in ("visual", "computer use", "vision")),
    }


def _codex(binary: Path) -> dict[str, Any]:
    with _metadata_process([str(binary), "app-server", "--listen", "stdio://"]) as process:
        _rpc(
            process,
            "initialize",
            {"clientInfo": {"name": "aua", "title": "AuA", "version": __version__}},
            1,
        )
        _rpc(process, "initialized", {}, None)
        response = _rpc(process, "account/read", {"refreshToken": False}, 2)
        account = response.get("account")
        if not account:
            return {"status": "signed_out"}
        if account.get("type") != "chatgpt":
            return {"status": "other_auth"}
        models: list[dict[str, Any]] = []
        params: dict[str, Any] = {"limit": 100, "includeHidden": False}
        for page in range(4):
            catalog = _rpc(process, "model/list", params, 3 + page)
            for row in catalog.get("data") or []:
                if isinstance(row, dict) and (model := _codex_model(row)) is not None:
                    models.append(model)
            if not catalog.get("nextCursor"):
                break
            params["cursor"] = catalog["nextCursor"]
        return {"status": "listed" if models else "unverified", "models": models}


def _claude(binary: Path) -> dict[str, Any]:
    raw = _output(binary, "auth", "status", "--json")
    if not raw:
        return {"status": "unverified"}
    account = json.loads(raw)
    if account.get("loggedIn") is False:
        return {"status": "signed_out"}
    if account.get("loggedIn") is not True:
        return {"status": "unverified"}
    if account.get("authMethod") != "claude.ai":
        return {"status": "other_auth"}
    # A rolling alias is not evidence this subscription can use a particular release.
    return {"status": "signed_in", "alias": "haiku"}


def _cursor(binary: Path) -> dict[str, Any]:
    status = json.loads(_output(binary, "status", "--format", "json"))
    if status.get("isAuthenticated") is not True:
        return {"status": "signed_out" if status.get("isAuthenticated") is False else "unverified"}
    text = _ANSI.sub("", _output(binary, "--list-models"))
    # The text list confirms names only. Do not infer input modalities from a brand.
    names = re.findall(r"(?m)^\s*([\w./:+-]+)\s+[-–—]\s+\S", text)
    models = [{"id": name, "image": None} for name in names[:100] if _MODEL.fullmatch(name)]
    return {"status": "listed" if models else "unverified", "models": models}


def probe(agent: str, binary: Path) -> dict[str, Any]:
    try:
        if agent == "codex":
            return _codex(binary)
        if agent == "claude":
            return _claude(binary)
        if agent == "cursor":
            return _cursor(binary)
        # An installed binary or a provider's public catalogue alone cannot establish
        # account access. Never try a conversation, a login, or a guessed model.
        return {"status": "installed"}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        return {"status": "unverified"}
