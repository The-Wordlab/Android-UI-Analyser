"""The bootstrap exposes a persistent, explicit install path for the web transport."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO / "install.sh"


def _plan(*args: str, env: dict[str, str] | None = None) -> dict[str, str]:
    environ = dict(os.environ)
    environ.pop("AUA_INSTALL_WEB", None)
    environ.update(env or {})
    proc = subprocess.run(
        ["bash", str(INSTALL_SH), "--print-plan", *args],
        capture_output=True,
        text=True,
        cwd=str(REPO),
        env=environ,
    )
    assert proc.returncode == 0, proc.stderr
    out: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        key, separator, value = line.partition(":")
        if separator:
            out[key.strip()] = value.strip()
    return out


def test_web_runtime_is_opt_in_to_keep_the_default_install_light() -> None:
    plan = _plan()
    assert plan["web-extra"] in {"", "(none)"}
    assert "web" not in plan["extras"].split(",")


def test_with_web_records_the_extra_in_every_install_path() -> None:
    plan = _plan("--with-web")
    assert plan["web-extra"] == "web"
    assert "web" in plan["extras"].split(",")
    assert plan["target"].endswith("[web]")


def test_web_and_policy_extras_compose() -> None:
    plan = _plan("--with-web", "--with-policy")
    assert plan["target"].endswith("[web,functiongemma]")
    assert {"web", "functiongemma"} <= set(plan["extras"].split(","))


def test_web_env_var_opts_in() -> None:
    assert _plan(env={"AUA_INSTALL_WEB": "true"})["web-extra"] == "web"


@pytest.mark.parametrize("installer", ["uv", "pipx", "venv"])
def test_browser_installs_with_the_same_interpreter_as_aua(tmp_path: Path, installer: str) -> None:
    """A standalone uvx can offer a newer Chromium than the installed driver."""
    project = tmp_path / "test checkout"
    project.mkdir()
    shutil.copy(INSTALL_SH, project)
    tools = tmp_path / "tool bin"
    tools.mkdir()
    # Give the script no real package managers, build tools or home directory.
    for binary in ("dirname", "uname", "tr", "mkdir", "cat"):
        (tools / binary).symlink_to(shutil.which(binary) or f"/usr/bin/{binary}")

    def stub(path: Path, script: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o755)

    prefix = tmp_path / "installed tools"
    venv = prefix / "android-ui-analyser" if installer != "venv" else project / ".venv"
    stub(tools / "uvx", 'echo unrelated >> "$HOME/trace"')
    if installer == "uv":
        stub(tools / "uv", 'if [ "$*" = "tool dir" ]; then echo "$PREFIX"; fi')
    if installer == "pipx":
        stub(tools / "pipx", 'if [ "$1" = environment ]; then echo "$PREFIX"; fi')
    if installer == "venv":
        stub(tools / "python3", "exit 0")
    else:
        stub(tools / "aua", "exit 0")
    stub(venv / "bin/aua", "exit 0")
    stub(venv / "bin/python", """
if [ "$2" = playwright ]; then
    echo "$PLAYWRIGHT_SKIP_BROWSER_GC $*" >> "$HOME/trace"
fi
""")
    subprocess.run(
        ["/bin/bash", str(project / "install.sh"), "--with-web"],
        env={"PATH": str(tools), "HOME": str(tmp_path), "PREFIX": str(prefix)},
        text=True,
        capture_output=True,
        check=True,
    )
    assert (tmp_path / "trace").read_text().splitlines() == ["1 -m playwright install chromium"]
