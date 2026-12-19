"""Lease lookups must preserve the identity seen by existing clients."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from android_ui_analyser import leases


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs")
def test_process_lifetime_works_without_ps_and_matches_existing_tokens(monkeypatch):
    pid = os.getpid()
    if not Path(f"/proc/{pid}/stat").is_file() or not Path("/proc/stat").is_file():
        pytest.skip("procfs is not mounted")
    previous = None
    if shutil.which("ps"):
        previous = subprocess.check_output(["ps", "-o", "lstart=", "-p", str(pid)], text=True)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv(leases.OWNER_PID_ENV, str(pid))
    owner = leases._derived_owner()
    assert owner.pid == pid and owner.started
    if previous:
        assert owner.started == "".join(previous.split())[-8:]
    assert leases._proc_name(pid)
    assert leases._proc_ppid(pid) == os.getppid()


def test_process_names_can_contain_spaces_and_parentheses(monkeypatch):
    monkeypatch.setattr(leases.sys, "platform", "linux")
    stat = b"321 (worker ) (one)) S 123 " + b"0 " * 17 + b"98765 0\n"
    monkeypatch.setattr(Path, "read_bytes", lambda self: stat)
    assert leases._linux_process(321) == ("worker ) (one)", 123, 98765)


@pytest.mark.parametrize("stat", [b"", b"12 (worker) S 32", b"no structure"])
def test_incomplete_process_data_defers_to_the_system_tool(monkeypatch, stat):
    monkeypatch.setattr(leases.sys, "platform", "linux")
    monkeypatch.setattr(Path, "read_bytes", lambda self: stat)
    assert leases._linux_process(12) is None
