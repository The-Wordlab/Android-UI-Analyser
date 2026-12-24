"""`lease release` on a free target used to answer that another agent held it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from android_ui_analyser import leases
from android_ui_analyser.cli import app


def _release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[int, str]:
    monkeypatch.setenv("AUA_CACHE__DIR", str(tmp_path))
    monkeypatch.setenv("AUA_LEASE__REGISTRY_DIR", str(tmp_path))
    monkeypatch.setenv("AUA_OWNER", "sailor")
    result = CliRunner().invoke(app, ["--format", "json", "lease", "release", "emulator-5554"])
    return result.exit_code, result.output


def test_a_free_target_is_reported_as_free(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, output = _release(tmp_path, monkeypatch)
    said = json.loads(output)
    assert code == 0 and said["ok"] and "nobody held" in said["detail"]


def test_a_lease_of_someone_else_is_still_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    leases.acquire(tmp_path, "emulator-5554", owner="rower")
    code, output = _release(tmp_path, monkeypatch)
    assert code != 0 and "held by another agent" in output
    assert leases.holder(tmp_path, "emulator-5554") == "rower"
