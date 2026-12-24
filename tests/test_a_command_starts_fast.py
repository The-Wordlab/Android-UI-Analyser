"""One call builds one command and starts no ``ps`` per ancestor, without changing any answer."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from android_ui_analyser import cli, leases


def _names(argv: list[str]) -> set[str] | None:
    chosen = cli._invoked_app(argv)
    if chosen is cli.app:
        return None
    return {
        item.name or item.callback.__name__
        for item in (*chosen.registered_commands, *chosen.registered_groups)
    }


@pytest.mark.parametrize("argv,names", [
    (["key-and-analyze", "copy"], {"key-and-analyze"}),
    (["--platform", "macos", "menu-and-analyze", "File > New"], {"menu-and-analyze"}),
    (["--config=x.yaml", "--no-cache", "session", "start"], {"session"}),
    # The value of an option is never taken for the command.
    (["--serial", "analyze", "has", "Sign in"], {"has"}),
])
def test_only_the_named_command_is_built(argv, names) -> None:
    assert _names(argv) == names


@pytest.mark.parametrize("argv", [
    [], ["--help"], ["--version"], ["--help", "analyze"], ["analize"], ["--unknown", "analyze"],
    ["--platform"],
])
def test_help_doubt_and_misspellings_see_every_command(argv) -> None:
    assert _names(argv) is None


def test_the_shared_app_is_left_whole() -> None:
    before = len(cli.app.registered_commands), len(cli.app.registered_groups)
    cli._invoked_app(["analyze"])
    assert (len(cli.app.registered_commands), len(cli.app.registered_groups)) == before


@pytest.mark.parametrize("argv", [["tap-and-analyze", "--help"], ["session", "start", "--help"],
                                  ["flow", "run", "--help"], ["has"], ["key-and-analyze", "--nope"]])
def test_one_command_answers_like_the_whole_app(argv) -> None:
    whole = CliRunner().invoke(cli.app, argv)
    one = CliRunner().invoke(cli._invoked_app(argv), argv)
    assert (one.exit_code, one.output) == (whole.exit_code, whole.output)


@pytest.mark.skipif(sys.platform != "darwin", reason="reads macOS processes")
def test_a_mac_process_is_named_exactly_as_ps_names_it() -> None:
    # An older daemon still asks ps. A different spelling would make one agent look like two.
    pid, checked = os.getpid(), 0
    while pid > 1 and checked < 12:
        listed = subprocess.run(
            ["ps", "-o", "ppid=,lstart=,comm=", "-p", str(pid)], capture_output=True, text=True, check=False,
        ).stdout.split(None, 6)
        native = leases._mac_process(pid)
        if native is None:  # Another user's process. The caller falls back to ps.
            break
        assert native == (listed[6].strip().rsplit("/", 1)[-1], int(listed[0]), "".join(listed[1:6])[-8:])
        pid, checked = native[1], checked + 1
    assert checked >= 2
    assert leases._mac_process(0) is None


def test_other_systems_do_not_load_the_mac_calls(monkeypatch) -> None:
    monkeypatch.setattr(leases.sys, "platform", "linux")
    monkeypatch.setattr(leases, "_mac_calls", lambda: pytest.fail("macOS only"))
    assert leases._mac_process(os.getpid()) is None
