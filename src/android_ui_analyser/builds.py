"""Build a configured project at a git ref on this machine, in the background, one at a time.

The machine owner lists projects under ``builds:``: repository, command and where the artifact
lands. Callers only choose a project and a ref, never a command. Each project keeps one checkout,
so incremental builds stay fast; each build copies its artifact out, so the next build cannot
overwrite a file an agent is still installing.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from . import host
from .atomic import atomic_write_text
from .config import BuildProjectCfg, Config
from .errors import UsageError

KEEP_SECONDS = 24 * 3600
QUEUE_WAIT_S = 3 * 3600.0
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_ID_RE = re.compile(r"^[0-9a-f]{12}$")
_DONE = ("succeeded", "failed")


def _root(config: Config) -> Path:
    return Path(config.cache.dir).expanduser() / "builds"


def _build_dir(config: Config, build_id: str) -> Path:
    if not _ID_RE.match(build_id):
        raise UsageError(f"unknown build {build_id!r}", hint="`build_status` lists recent builds.")
    return _root(config) / "runs" / build_id


def _project(config: Config, name: str) -> BuildProjectCfg:
    project = config.builds.get(name)
    if project is None:
        known = ", ".join(sorted(config.builds)) or "none"
        raise UsageError(
            f"unknown build project {name!r}",
            hint=f"Projects on this machine: {known}. The machine owner adds them under `builds:`.",
        )
    return project


def _write_state(folder: Path, **changes: Any) -> dict[str, Any]:
    path = folder / "status.json"
    state = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    state.update(changes)
    atomic_write_text(path, json.dumps(state, indent=2))
    return state


def _pid_alive(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _prune(config: Config) -> None:
    runs = _root(config) / "runs"
    now = time.time()
    for folder in runs.iterdir() if runs.is_dir() else ():
        state_path = folder / "status.json"
        with_state = state_path.is_file()
        state = json.loads(state_path.read_text(encoding="utf-8")) if with_state else {}
        finished = state.get("finished_at")
        if isinstance(finished, (int, float)) and now - finished > KEEP_SECONDS:
            shutil.rmtree(folder, ignore_errors=True)


def start(config: Config, project_name: str, ref: str, *, owner: str = "") -> dict[str, Any]:
    """Queue a build of *project_name* at *ref* and return at once with its id."""
    project = _project(config, project_name)
    if not _REF_RE.match(ref) or ".." in ref:
        raise UsageError(
            f"invalid git ref {ref!r}", hint="Pass a branch, tag or commit, e.g. feature/login."
        )
    _prune(config)
    build_id = uuid.uuid4().hex[:12]
    folder = _build_dir(config, build_id)
    folder.mkdir(parents=True)
    # The runner reads exactly the settings this caller resolved, whatever --config it used.
    snapshot = {
        "cache": config.cache.model_dump(mode="json"),
        "lease": config.lease.model_dump(mode="json"),
        "host": config.host.model_dump(mode="json"),
        "builds": {project_name: project.model_dump(mode="json")},
    }
    atomic_write_text(folder / "config.json", json.dumps(snapshot))
    _write_state(
        folder,
        id=build_id,
        project=project_name,
        ref=ref,
        owner=owner,
        state="queued",
        queued_at=time.time(),
    )
    with open(folder / "log.txt", "ab") as log:  # noqa: PTH123
        process = subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", "android_ui_analyser.builds", build_id, str(_root(config).parent)],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=os.name == "posix",
        )
    _write_state(folder, runner_pid=process.pid)
    return status(config, build_id)


def status(config: Config, build_id: str | None = None, *, wait_s: float = 0) -> dict[str, Any]:
    """One build's state, waiting up to *wait_s* for it to finish; without an id, recent builds."""
    if build_id is None:
        runs = _root(config) / "runs"
        recent = []
        for path in sorted(runs.glob("*/status.json"), key=lambda p: p.stat().st_mtime)[-10:]:
            state = json.loads(path.read_text(encoding="utf-8"))
            recent.append({key: state.get(key) for key in ("id", "project", "ref", "state")})
        return {
            "ok": True,
            "action": "build-status",
            "projects": sorted(config.builds),
            "recent": list(reversed(recent)),
        }
    folder = _build_dir(config, build_id)
    if not (folder / "status.json").is_file():
        raise UsageError(f"unknown build {build_id!r}", hint="`build_status` lists recent builds.")
    deadline = time.monotonic() + max(0.0, min(wait_s, 600.0))
    while True:
        state = json.loads((folder / "status.json").read_text(encoding="utf-8"))
        if state.get("state") not in _DONE and not _pid_alive(state.get("runner_pid")):
            state = _write_state(
                folder,
                state="failed",
                error="the build process ended without finishing",
                finished_at=time.time(),
            )
        if state.get("state") in _DONE or time.monotonic() >= deadline:
            break
        time.sleep(2.0)
    log = (folder / "log.txt").read_text(encoding="utf-8", errors="replace").splitlines()
    out: dict[str, Any] = {"ok": True, "action": "build-status", **state, "log_tail": log[-40:]}
    out.pop("runner_pid", None)
    if state.get("state") == "queued":
        place = next(
            (item["position"] for item in host.queue(config, kind="build")
             if item["owner"] == f"build-{build_id}"),
            None,
        )
        out["queue_position"] = place
    if state.get("state") == "succeeded":
        out["hint"] = "Install it with install_app and the `artifact` path."
    return out


def _env_file(path: str | None) -> dict[str, str]:
    if not path:
        return {}
    values: dict[str, str] = {}
    for line in Path(path).expanduser().read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def _git(args: list[str], env: dict[str, str], cwd: Path | None = None) -> None:
    print("$ git " + " ".join(args), flush=True)
    subprocess.run(  # noqa: S603
        ["git", *args], cwd=cwd, check=True, stdin=subprocess.DEVNULL, env=env  # noqa: S607
    )


def run(config: Config, build_id: str) -> int:
    """The background half of :func:`start`: wait for the turn, then fetch, build and copy out."""
    folder = _build_dir(config, build_id)
    state = json.loads((folder / "status.json").read_text(encoding="utf-8"))
    project = _project(config, state["project"])
    try:
        with host.admitted(config, f"build-{build_id}", kind="build", wait_s=QUEUE_WAIT_S):
            _write_state(folder, state="running", started_at=time.time())
            # The env file serves git too, e.g. GIT_CONFIG_* credentials for a private repository.
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **_env_file(project.env_file)}
            checkout = _root(config) / "checkouts" / state["project"]
            if not (checkout / ".git").is_dir():
                checkout.parent.mkdir(parents=True, exist_ok=True)
                _git(["clone", "--filter=blob:none", "--", project.repo, str(checkout)], env)
            _git(["fetch", "--force", "origin", state["ref"]], env, checkout)
            _git(["checkout", "--force", "--detach", "FETCH_HEAD"], env, checkout)
            if (checkout / ".gitmodules").is_file():
                _git(["submodule", "update", "--init", "--recursive"], env, checkout)
            commit = subprocess.run(
                ["git", "rev-parse", "HEAD"],  # noqa: S607
                cwd=checkout, capture_output=True, text=True, check=True,
            ).stdout.strip()
            _write_state(folder, commit=commit)
            print(f"$ {project.command}", flush=True)
            started = time.time()
            subprocess.run(  # noqa: S602
                project.command,
                shell=True,
                cwd=checkout,
                check=True,
                stdin=subprocess.DEVNULL,
                timeout=project.timeout_s,
                env=env,
            )
            matches = [
                Path(path) for path in glob.glob(str(checkout / project.artifact))
                if Path(path).stat().st_mtime >= started - 1
            ]
            if not matches:
                raise RuntimeError(f"the build left no new file matching {project.artifact}")
            built = max(matches, key=lambda path: path.stat().st_mtime)
            artifact = folder / built.name
            shutil.copy2(built, artifact)
            _write_state(
                folder, state="succeeded", artifact=str(artifact), finished_at=time.time()
            )
            return 0
    except Exception as exc:  # noqa: BLE001 - every failure must land in the status file
        message = str(exc) if not isinstance(exc, subprocess.CalledProcessError) else (
            f"`{exc.cmd if isinstance(exc.cmd, str) else ' '.join(exc.cmd)}` exited with "
            f"{exc.returncode}; see log_tail"
        )
        _write_state(folder, state="failed", error=message, finished_at=time.time())
        return 1


def main(build_id: str, cache_dir: str) -> int:
    folder = Path(cache_dir) / "builds" / "runs" / build_id
    snapshot = json.loads((folder / "config.json").read_text(encoding="utf-8"))
    return run(Config.model_validate(snapshot), build_id)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
