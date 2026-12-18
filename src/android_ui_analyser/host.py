"""Machine limits for shared hosts: check before every emulator or simulator boot, queue the rest.

With no limit set (the default) nothing here runs. Once ``host:`` sets one, boots go one at a
time through a host-wide lock, and callers wait their turn in a first-come queue of ticket files
next to the lease registry, so separate agent processes share one order.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic import atomic_write_text
from .config import Config, HostCfg
from .errors import HostBusyError

_GB = 1024**3
POLL_S = 2.0
# A ticket nobody has refreshed for this long belongs to a caller that gave up for good.
TICKET_HOLD_S = 120.0


@dataclass(frozen=True)
class HostSnapshot:
    total_memory_gb: float | None
    available_memory_gb: float | None
    disk_path: str
    total_disk_gb: float
    free_disk_gb: float
    running_virtual_targets: int


def _run(argv: list[str]) -> str:
    out = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)  # noqa: S603
    return out.stdout or ""


def memory_gb() -> tuple[float, float] | None:
    """Total and available memory, or None where AUA cannot read it."""
    with contextlib.suppress(Exception):
        if sys.platform == "darwin":
            total = int(_run(["sysctl", "-n", "hw.memsize"]).strip())
            # The free share macOS itself judges memory pressure by (`memory_pressure`).
            free_percent = int(_run(["sysctl", "-n", "kern.memorystatus_level"]).strip())
            return total / _GB, total * free_percent / 100 / _GB
        if sys.platform.startswith("linux"):
            fields: dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text().splitlines():
                key, _, value = line.partition(":")
                fields[key] = int(value.split()[0]) * 1024
            return fields["MemTotal"] / _GB, fields["MemAvailable"] / _GB
    return None


def running_virtual_targets() -> int:
    """Emulators adb can see plus booted iOS simulators, whoever started them."""
    count = 0
    with contextlib.suppress(Exception):
        from .emulator import running_emulators

        count += len(running_emulators())
    if sys.platform == "darwin" and shutil.which("xcrun"):
        with contextlib.suppress(Exception):
            devices = json.loads(_run(["xcrun", "simctl", "list", "devices", "booted", "-j"]))
            for group in devices.get("devices", {}).values():
                count += sum(1 for device in group if device.get("state") == "Booted")
    return count


def measure() -> HostSnapshot:
    memory = memory_gb()
    disk_path = str(Path.home())
    disk = shutil.disk_usage(disk_path)
    return HostSnapshot(
        total_memory_gb=memory[0] if memory else None,
        available_memory_gb=memory[1] if memory else None,
        disk_path=disk_path,
        total_disk_gb=disk.total / _GB,
        free_disk_gb=disk.free / _GB,
        running_virtual_targets=running_virtual_targets(),
    )


def shortfalls(limits: HostCfg, snapshot: HostSnapshot, *, kind: str = "boot") -> list[str]:
    reasons: list[str] = []
    available = snapshot.available_memory_gb
    if (
        limits.min_free_memory_gb
        and available is not None
        and available < limits.min_free_memory_gb
    ):
        reasons.append(
            f"{available:.1f} GB memory available, {limits.min_free_memory_gb:g} GB must stay free"
        )
    if limits.min_free_disk_gb and snapshot.free_disk_gb < limits.min_free_disk_gb:
        reasons.append(
            f"{snapshot.free_disk_gb:.1f} GB disk free, {limits.min_free_disk_gb:g} GB must stay free"
        )
    running = snapshot.running_virtual_targets
    if kind == "boot" and limits.max_virtual_targets and running >= limits.max_virtual_targets:
        reasons.append(
            f"{running} emulators/simulators running, the limit is {limits.max_virtual_targets}"
        )
    return reasons


_BUSY = {
    "boot": "another emulator or simulator is starting",
    "build": "another build is running",
}


def _root(config: Config, kind: str = "boot") -> Path:
    return Path(config.lease.registry_dir).expanduser() / "host" / kind


def _ticket_path(root: Path, owner: str) -> Path:
    digest = hashlib.sha256(str(owner).encode("utf-8")).hexdigest()[:16]
    return root / "queue" / f"{digest}.json"


def _read_ticket(path: Path) -> dict[str, Any] | None:
    try:
        ticket = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return ticket if isinstance(ticket, dict) else None


def _refresh_ticket(root: Path, owner: str) -> Path:
    path = _ticket_path(root, owner)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    existing = _read_ticket(path) or {}
    joined = (
        existing.get("joined_at") if isinstance(existing.get("joined_at"), (int, float)) else now
    )
    atomic_write_text(path, json.dumps({"owner": str(owner), "joined_at": joined, "seen_at": now}))
    return path


def queue(config: Config, *, kind: str = "boot") -> list[dict[str, Any]]:
    """Live tickets in arrival order; stale ones are removed on the way."""
    folder = _root(config, kind) / "queue"
    now = time.time()
    tickets: list[tuple[float, Path, dict[str, Any]]] = []
    for path in folder.glob("*.json") if folder.is_dir() else ():
        ticket = _read_ticket(path)
        seen = ticket.get("seen_at") if ticket else None
        if ticket is None or not isinstance(seen, (int, float)) or now - seen > TICKET_HOLD_S:
            path.unlink(missing_ok=True)
            continue
        tickets.append((float(ticket.get("joined_at", seen)), path, ticket))
    tickets.sort(key=lambda item: item[0])
    return [
        {
            "position": index,
            "owner": ticket.get("owner"),
            "waiting_s": round(now - joined),
            "ticket": path.name,
        }
        for index, (joined, path, ticket) in enumerate(tickets, start=1)
    ]


@contextlib.contextmanager
def _try_start_lock(root: Path) -> Iterator[bool]:
    root.mkdir(parents=True, exist_ok=True)
    with open(root / "start.lock", "a+b") as handle:  # noqa: PTH123
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            return
        import fcntl

        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def status(config: Config) -> dict[str, Any]:
    limits = config.host
    snapshot = measure()
    reasons = shortfalls(limits, snapshot) if limits.enabled else []
    starting = False
    if limits.enabled:
        with _try_start_lock(_root(config)) as acquired:
            starting = not acquired
    with _try_start_lock(_root(config, "build")) as acquired:
        building = not acquired
    waiting = queue(config) if limits.enabled else []
    memory_headroom = (
        snapshot.available_memory_gb - limits.min_free_memory_gb
        if snapshot.available_memory_gb is not None
        else None
    )
    max_targets = limits.max_virtual_targets or None
    return {
        "ok": True,
        "action": "host-status",
        "limits_enabled": limits.enabled,
        "can_start": not reasons and not starting,
        "reasons": reasons + (["another emulator or simulator is starting"] if starting else []),
        "memory": {
            "total_gb": _round(snapshot.total_memory_gb),
            "available_gb": _round(snapshot.available_memory_gb),
            "min_free_gb": limits.min_free_memory_gb,
            "headroom_gb": _round(memory_headroom),
        },
        "disk": {
            "path": snapshot.disk_path,
            "total_gb": _round(snapshot.total_disk_gb),
            "free_gb": _round(snapshot.free_disk_gb),
            "min_free_gb": limits.min_free_disk_gb,
            "headroom_gb": _round(snapshot.free_disk_gb - limits.min_free_disk_gb),
        },
        "virtual_targets": {
            "running": snapshot.running_virtual_targets,
            "max": max_targets,
            "free_slots": (
                max(0, max_targets - snapshot.running_virtual_targets) if max_targets else None
            ),
        },
        "queue": [_public(item) for item in waiting],
        "builds": {
            "running": building,
            "queue": [_public(item) for item in queue(config, kind="build")],
        },
        "hint": (
            "Limits come from this machine's AUA config (`host:`); `aua host limits` sets them."
            if limits.enabled
            else "No limits set: every boot starts at once. `aua host limits` sets them."
        ),
    }


def _public(item: dict[str, Any]) -> dict[str, Any]:
    return {key: item[key] for key in ("position", "owner", "waiting_s")}


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


@contextlib.contextmanager
def admitted(
    config: Config, owner: str, *, kind: str = "boot", wait_s: float | None = None
) -> Iterator[None]:
    """Hold this caller's turn: first in line, room left, nobody else starting.

    The lock stays held for the whole boot or build, so the next check sees what this one uses.
    Boots queue only when a limit is set; builds always run one at a time.
    """
    limits = config.host
    if kind == "boot" and not limits.enabled:
        yield
        return
    root = _root(config, kind)
    ticket = _refresh_ticket(root, owner)
    deadline = time.monotonic() + (limits.queue_wait_s if wait_s is None else wait_s)
    while True:
        line = queue(config, kind=kind)
        position = next(
            (item["position"] for item in line if item["ticket"] == ticket.name), len(line) + 1
        )
        reasons: list[str] = []
        if position == 1:
            with _try_start_lock(root) as acquired:
                if acquired:
                    reasons = shortfalls(limits, measure(), kind=kind) if limits.enabled else []
                    if not reasons:
                        ticket.unlink(missing_ok=True)
                        yield
                        return
                else:
                    reasons = [_BUSY[kind]]
        else:
            reasons = [f"{position - 1} caller(s) ahead in the queue"]
        if time.monotonic() >= deadline:
            what = "a build" if kind == "build" else "another emulator or simulator"
            raise HostBusyError(
                f"no room to start {what} on this machine: "
                f"{'; '.join(reasons)} (queue position {position})",
                hint=(
                    f"Your place is kept for {TICKET_HOLD_S:.0f} s: retry the same call within "
                    "that time. `host_status` / `aua host status` shows memory, disk and the queue. "
                    "Finishing another session frees its emulator."
                ),
            )
        _refresh_ticket(root, owner)
        time.sleep(POLL_S)


def write_limits(updates: dict[str, Any], path: Path) -> dict[str, Any]:
    """Merge *updates* into the top-level ``host:`` block of *path*, leaving the rest untouched."""
    import yaml

    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    lines = text.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if re.match(r"^host:\s*(#.*)?$", line)), None)
    end = start
    current: dict[str, Any] = {}
    if start is not None:
        end = start + 1
        while end < len(lines) and (not lines[end].strip() or lines[end][:1] in " \t"):
            end += 1
        parsed = yaml.safe_load("".join(lines[start:end])) or {}
        current = dict(parsed.get("host") or {})
    merged = {**current, **updates}
    HostCfg(**merged)
    block = yaml.safe_dump({"host": merged}, sort_keys=False, default_flow_style=False)
    if start is None:
        prefix = text if not text or text.endswith("\n") else text + "\n"
        new_text = prefix + ("\n" if prefix else "") + block
    else:
        new_text = "".join(lines[:start]) + block + "".join(lines[end or start :])
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, new_text)
    return merged
