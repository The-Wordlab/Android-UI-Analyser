"""Private, expiring CLI catalogue shared by local AuA processes.

Discovery starts at session startup, outside the UI path. Model selection reads only
the last complete snapshot. A missing, failed or expired result means no companion.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

_TTL = 3600
_PROVISIONAL_TTL = 30
_SCHEMA = 1
_LIMIT = 256 * 1024
_SWITCH = "AUA_AGENT_DISCOVERY"


def remote() -> bool:
    return bool(os.environ.get("AUA_MCP_PUBLIC_URL") or os.environ.get("AUA_REMOTE_WORKSPACE"))


def enabled() -> bool:
    if remote() or os.name != "posix":
        return False
    value = os.environ.get(_SWITCH, "auto").lower()
    return value in {"on", "1", "true"} or (value == "auto" and not os.environ.get("CI"))


def _directory() -> Path:
    # Never use the working tree or a project-controlled cache override for host metadata.
    return Path.home() / ".cache" / "android-ui-analyser" / "companions"


def _snapshot() -> dict[str, Any]:
    path = _directory() / "catalog.json"
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _LIMIT:
            return {}
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            return {}
        data = json.loads(path.read_bytes())
        if (
            isinstance(data, dict)
            and data.get("schema") == _SCHEMA
            and type(data.get("checked_at")) is int
            and isinstance(data.get("choices"), dict)
            and isinstance(data.get("agents"), dict)
        ):
            return data
    except (ValueError, OSError, RecursionError):
        pass
    return {}


def _expires(snapshot: dict[str, Any]) -> int:
    return snapshot.get("checked_at", 0) + (
        _PROVISIONAL_TTL if snapshot.get("refreshing") else _TTL
    )


def _fresh(snapshot: dict[str, Any]) -> bool:
    return bool(snapshot) and snapshot["checked_at"] <= time.time() < _expires(snapshot)


def status(*, details: bool = False) -> dict[str, Any]:
    """Non-blocking local metadata. Never poll, run an agent or discover on a miss."""
    if not enabled():
        return {"status": "disabled", "choices": {}}
    data = _snapshot()
    if not data:
        return {"status": "pending", "choices": {}}
    fresh = _fresh(data)
    choices = data["choices"] if fresh else {}
    refreshing = bool(fresh and data.get("refreshing"))
    if not fresh:
        state = "stale"
    elif choices:
        state = "ready"
    else:
        state = "pending" if refreshing else "unavailable"
    result = {
        "status": state,
        "refreshing": refreshing,
        "checked_at": data["checked_at"],
        "expires_at": _expires(data),
        "choices": choices,
        "agents": data["agents"]
        if details
        else {
            name: {"status": record["status"], "models": len(record.get("models") or [])}
            for name, record in data["agents"].items()
            if isinstance(record, dict)
            and isinstance(record.get("status"), str)
            and isinstance(record.get("models", []), list)
        },
    }
    return result


def _choices(agents: dict[str, Any]) -> dict[str, Any]:
    """Prefer current, explicitly image-capable entries. Preserve provider order on a tie."""
    choices = {}
    candidates = [
        (agent, model)
        for agent, record in agents.items()
        if record.get("status") == "listed"
        for model in record["models"]
        if model.get("image") is True and not model.get("previous")
    ]
    for task in ("labels", "visual"):
        if not candidates:
            break

        def rank(pair: tuple[str, dict[str, Any]], task: str = task) -> tuple[bool, ...]:
            model = pair[1]
            return (
                bool(model.get("visual" if task == "visual" else "economical")),
                bool(model.get("fast")),
                bool(model.get("effort")),
                bool(model.get("default")),
            )

        agent, best = max(candidates, key=rank)
        selection = {"agent": agent, "model": best["id"]}
        if best.get("effort"):
            selection["effort"] = best["effort"]
        choices[task] = selection
    return choices


def _publish(root: Path, data: dict[str, Any]) -> None:
    raw = json.dumps(data, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > _LIMIT:
        raise ValueError("catalog too large")
    fd, temp = tempfile.mkstemp(dir=root, prefix=".catalog-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        os.replace(temp, root / "catalog.json")
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)


def refresh(*, force: bool = False) -> None:
    """One bounded lookup across concurrent sessions. Only a diagnostic can force one."""
    if not enabled() or (not force and _fresh(_snapshot())):
        return
    import fcntl
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from .companion_probes import installed, probe

    root = _directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise OSError("private cache directory required")
    fd = os.open(root / "catalog.lock", os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if not force and _fresh(_snapshot()):
            return
        binaries = installed()
        agents: dict[str, Any] = {name: {"status": "pending"} for name in binaries}

        def publish(refreshing: bool) -> None:
            _publish(
                root,
                {
                    "schema": _SCHEMA,
                    "checked_at": int(time.time()),
                    "refreshing": refreshing,
                    "choices": _choices(agents),
                    "agents": agents,
                },
            )

        # A slow companion must not hide an available one. A short provisional lifetime
        # also prevents a crashed refresh from freezing the entire catalogue for an hour.
        publish(bool(binaries))
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="aua-discovery") as pool:
            jobs = {pool.submit(probe, name, path): name for name, path in binaries.items()}
            for index, completed in enumerate(as_completed(jobs), start=1):
                agents[jobs[completed]] = completed.result()
                publish(index < len(jobs))


def warm_once() -> None:
    """Start at most a short, isolated metadata worker. No inherited stdio or model calls."""
    if not enabled() or _fresh(_snapshot()):
        return
    with contextlib.suppress(OSError, ValueError):
        # -I avoids picking up code from the current project or PYTHONPATH. A worker
        # can finish after a short CLI command exits, even when the daemon is disabled.
        keys = ("HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "PATH", "SYSTEMROOT", _SWITCH)
        worker = subprocess.Popen(
            [sys.executable, "-I", "-m", "android_ui_analyser.companions", "--if-due"],
            cwd=Path.home(),
            env={key: os.environ[key] for key in keys if key in os.environ},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        threading.Thread(target=worker.wait, name="aua-catalog-reaper", daemon=True).start()


def start_background() -> threading.Event:
    """Only live local MCP and daemon processes refresh. Nothing is scheduled on the OS."""
    stop = threading.Event()
    if not enabled():
        return stop

    def run() -> None:
        while not stop.is_set():
            warm_once()
            snapshot = _snapshot()
            delay = _expires(snapshot) - time.time()
            stop.wait(min(_TTL, max(60, delay)))

    threading.Thread(target=run, name="aua-catalog", daemon=True).start()
    return stop


if __name__ == "__main__" and sys.argv[1:] == ["--if-due"]:
    refresh()
