"""Builds of configured projects: background runner, one at a time, artifact copied out."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from android_ui_analyser import builds
from android_ui_analyser.errors import UsageError
from conftest import make_config


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "origin"
    repo.mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q", "-b", "main"], cwd=repo, check=True)
    (repo / "README").write_text("demo\n")
    subprocess.run([*git, "add", "README"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "first"], cwd=repo, check=True)
    subprocess.run([*git, "checkout", "-q", "-b", "feature/x"], cwd=repo, check=True)
    (repo / "README").write_text("feature\n")
    subprocess.run([*git, "commit", "-q", "-am", "feature"], cwd=repo, check=True)
    return repo


def _config(tmp_path: Path, command: str):
    env_file = tmp_path / "build.env"
    env_file.write_text(
        "# build secrets\nexport GREETING='hello from env'\n"
        "GIT_CONFIG_COUNT=1\nGIT_CONFIG_KEY_0=user.name\nGIT_CONFIG_VALUE_0=from env file\n"
    )
    return make_config(
        cache={"dir": str(tmp_path / "cache")},
        lease={"enabled": False, "registry_dir": str(tmp_path / "leases")},
        memory={"enabled": False},
        builds={
            "demo": {
                "repo": str(_repo(tmp_path)),
                "command": command,
                "artifact": "out/*.apk",
                "env_file": str(env_file),
            }
        },
    )


def test_a_build_checks_out_the_ref_runs_the_command_and_copies_the_artifact(tmp_path) -> None:
    cfg = _config(
        tmp_path,
        'mkdir -p out && { cat README; echo "$GREETING"; git config user.name; } > out/app.apk',
    )

    started = builds.start(cfg, "demo", "feature/x")
    done = builds.status(cfg, started["id"], wait_s=60)

    assert started["state"] in ("queued", "running")
    assert done["state"] == "succeeded", done
    artifact = Path(done["artifact"])
    assert artifact.read_text() == "feature\nhello from env\nfrom env file\n"
    assert artifact.parent.name == started["id"]
    assert len(done["commit"]) == 40


def test_builds_run_one_at_a_time_in_order(tmp_path) -> None:
    cfg = _config(tmp_path, "sleep 1 && mkdir -p out && date +%s.%N > out/app.apk")

    first = builds.start(cfg, "demo", "main")
    second = builds.start(cfg, "demo", "feature/x")
    one = builds.status(cfg, first["id"], wait_s=60)
    two = builds.status(cfg, second["id"], wait_s=60)

    assert one["state"] == two["state"] == "succeeded"
    assert two["started_at"] >= one["finished_at"]


def test_a_failing_build_reports_the_command_and_its_log(tmp_path) -> None:
    cfg = _config(tmp_path, "echo compiling; exit 3")

    done = builds.status(cfg, builds.start(cfg, "demo", "main")["id"], wait_s=60)

    assert done["state"] == "failed"
    assert "exited with 3" in done["error"]
    assert "compiling" in done["log_tail"]


def test_callers_pick_a_configured_project_and_a_plain_ref(tmp_path) -> None:
    cfg = _config(tmp_path, "true")

    with pytest.raises(UsageError, match="unknown build project"):
        builds.start(cfg, "other", "main")
    for ref in ("--upload-pack=evil", "../main", "main;rm -rf /", ""):
        with pytest.raises(UsageError, match="invalid git ref"):
            builds.start(cfg, "demo", ref)
    with pytest.raises(UsageError, match="unknown build"):
        builds.status(cfg, "../../etc")
    assert builds.status(cfg)["projects"] == ["demo"]
