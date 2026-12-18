"""What a session cost: its target process and the host, sampled at start and at finish."""

from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import host
from .mcp_http import WORKSPACE_ENV

if TYPE_CHECKING:
    from .platforms import PlatformAdapter
    from .session import SessionState


def _cpu_seconds(text: str) -> float:
    """``ps`` CPU time, ``[[dd-]hh:]mm:ss[.ss]``, in seconds."""
    days, _, clock = text.rpartition("-")
    seconds = 0.0
    for part in clock.split(":"):
        seconds = seconds * 60 + float(part)
    return seconds + int(days or 0) * 86400


def sample(platform: PlatformAdapter, target_id: str) -> dict[str, Any]:
    """CPU time and memory of the target's process, and the host's free memory and disk."""
    pid = None
    with contextlib.suppress(Exception):
        pid = platform.target_pid(target_id)
    taken: dict[str, Any] = {
        "at_ms": int(time.time() * 1000),
        "pid": pid,
        "cpu_s": None,
        "rss_mb": None,
        "memory_available_gb": None,
        "disk_free_gb": None,
    }
    if pid:
        with contextlib.suppress(Exception):
            cpu, rss = host._run(["ps", "-o", "time=,rss=", "-p", str(pid)]).split()
            taken["cpu_s"] = round(_cpu_seconds(cpu), 1)
            taken["rss_mb"] = round(int(rss) / 1024)
    with contextlib.suppress(Exception):
        snapshot = host.measure()
        if snapshot.available_memory_gb is not None:
            taken["memory_available_gb"] = round(snapshot.available_memory_gb, 1)
        taken["disk_free_gb"] = round(snapshot.free_disk_gb, 1)
    return taken


def _workspace_files() -> dict[str, Any] | None:
    workspace = os.environ.get(WORKSPACE_ENV)
    if not workspace:
        return None
    files = [path for path in Path(workspace).rglob("*") if path.is_file()]
    return {
        "count": len(files),
        "bytes": sum(path.stat().st_size for path in files),
        "kept": "until this connection's next session_start or until it closes",
    }


def _release(cleanup: list[dict[str, Any]], end: dict[str, Any], *, closed: bool) -> dict[str, Any]:
    for item in cleanup:
        if item.get("action") == "owned_virtual_target_stop" and item.get("ok") is True:
            return {"target": "stopped"}
        if item.get("action") == "owned_emulator_handoff":
            result = item.get("result") or {}
            idle_stop_s = result.get("idle_stop_s")
            stops_around = None
            if result.get("auto_stop") and idle_stop_s:
                stops_around = time.strftime(
                    "%Y-%m-%dT%H:%M:%S%z", time.localtime(end["at_ms"] / 1000 + idle_stop_s)
                )
            return {
                "target": "kept_warm",
                "idle_stop_s": idle_stop_s,
                "stops_around": stops_around,
                "rss_mb_held": end["rss_mb"],
            }
    if closed:
        return {"target": "runtime_closed"}
    return {"target": "unchanged", "rss_mb_held": end["rss_mb"]}


def summary(
    state: SessionState,
    end: dict[str, Any],
    *,
    tool_calls: int | None,
    cleanup: list[dict[str, Any]],
    runtime_closed: bool,
) -> dict[str, Any]:
    """The ``resources`` block of ``session_finish``; values nobody could measure are None."""
    start = state.resources_start or {}
    same_process = start.get("pid") is not None and start.get("pid") == end["pid"]
    cpu_s = None
    if same_process and start.get("cpu_s") is not None and end["cpu_s"] is not None:
        cpu_s = round(end["cpu_s"] - start["cpu_s"], 1)
    resources: dict[str, Any] = {
        "duration_s": round((end["at_ms"] - state.started_ms) / 1000, 1),
        "tool_calls": tool_calls,
        "target": {
            "platform": state.platform,
            "serial": state.serial,
            "pid": end["pid"],
            "cpu_s": cpu_s,
            "rss_mb_start": start.get("rss_mb") if same_process else None,
            "rss_mb_end": end["rss_mb"],
        },
        "host": {
            "memory_available_gb_start": start.get("memory_available_gb"),
            "memory_available_gb_end": end["memory_available_gb"],
            "disk_free_gb_start": start.get("disk_free_gb"),
            "disk_free_gb_end": end["disk_free_gb"],
        },
        "release": _release(cleanup, end, closed=runtime_closed),
    }
    with contextlib.suppress(OSError):
        files = _workspace_files()
        if files is not None:
            resources["files"] = files
    return resources
