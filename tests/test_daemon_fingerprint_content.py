"""The daemon-skew fingerprint must track code, not file timestamps.

The fingerprint was the newest `.py` mtime. But the CLI and the daemon routinely run from
two different trees — an installed copy vs. the repo — and `install.sh` rewrites mtimes
without changing a line. So byte-identical code reported skew, and `_route` quietly dropped
every call onto the in-process path: a device connect per call (~6x slower) announced only
in a stderr log line that a caller reading stdout never sees.

Observed: `daemon runs aua 0.6.0+src1785356950 but this CLI is 0.6.0+src1785358302` straight
after a reinstall, with both sides on the same commit.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from android_ui_analyser import cli
from android_ui_analyser import daemon as daemon_mod
from android_ui_analyser.config import Config
from android_ui_analyser.errors import DaemonBusyError, DaemonOutcomeUnknownError


@pytest.fixture
def package_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Editing the installed package here can restart a real daemon halfway through a session.
    module = tmp_path / "daemon.py"
    module.write_text("VALUE = 1\n", encoding="utf-8")
    monkeypatch.setattr(daemon_mod, "__file__", str(module))
    return module


def test_touching_a_source_file_does_not_change_the_fingerprint(package_source: Path) -> None:
    """A rewrite that changes mtimes but no bytes must still match."""
    before = daemon_mod._source_fingerprint()
    original = package_source.stat()
    os.utime(package_source, (original.st_atime + 10_000, original.st_mtime + 10_000))
    assert daemon_mod._source_fingerprint() == before


def test_changing_source_bytes_does_change_the_fingerprint(package_source: Path) -> None:
    before = daemon_mod._source_fingerprint()
    package_source.write_text("VALUE = 2\n", encoding="utf-8")
    assert daemon_mod._source_fingerprint() != before
    package_source.write_text("VALUE = 1\n", encoding="utf-8")
    assert daemon_mod._source_fingerprint() == before


def test_adding_a_module_changes_the_fingerprint(package_source: Path) -> None:
    before = daemon_mod._source_fingerprint()
    plugin = package_source.parent / "platforms" / "web.py"
    plugin.parent.mkdir()
    plugin.write_text("ADAPTER = 1\n", encoding="utf-8")
    assert daemon_mod._source_fingerprint() != before
    plugin.unlink()
    assert daemon_mod._source_fingerprint() == before


class FakeClient:
    def __init__(self, capturing: bool) -> None:
        self._capturing = capturing

    def __enter__(self) -> FakeClient:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def call(self, cmd: str, **_: Any) -> dict[str, Any]:
        assert cmd == "capture_status"
        return {"ok": True, "result": {"running": self._capturing}}


class FakeDaemonModule:
    """Stands in for the `daemon` module: records lifecycle calls, scripts the version."""

    def __init__(
        self,
        *,
        capturing: bool = False,
        restart_matches: bool = True,
        socket: str = "/tmp/fake.sock",
    ) -> None:
        self.capturing = capturing
        self.restart_matches = restart_matches
        self.calls: list[str] = []
        self._restarted = False
        self._socket = socket

    def DaemonClient(self, _path: object, timeout: float = 0.0) -> FakeClient:  # noqa: N802
        return FakeClient(self.capturing)

    def socket_path(self, _cfg: object) -> str:
        return self._socket

    def read_pidfile(self, _path: object) -> tuple[int | None, str | None]:
        return None, None

    def stop(self, _cfg: object) -> dict[str, Any]:
        self.calls.append("stop")
        return {"ok": True}

    def start(self, _cfg: object, serial: str | None = None) -> dict[str, Any]:
        self.calls.append("start")
        self._restarted = True
        return {"ok": True}

    def running_version(self, _cfg: object) -> str:
        if self._restarted and self.restart_matches:
            return self._aua_version()
        return "0.6.0+srcOLD"

    def _aua_version(self) -> str:
        return "0.6.0+srcNEW"


class _Cfg:
    class device:  # noqa: N801
        serial = None


def test_a_skewed_daemon_is_restarted_rather_than_bypassed(tmp_path: Path) -> None:
    fake = FakeDaemonModule(socket=str(tmp_path / "daemon.sock"))
    assert cli._replace_skewed_daemon(fake, _Cfg(), "0.6.0+srcOLD") is True
    assert fake.calls == ["stop", "start"], "the warm path is restored, not abandoned"


def test_the_always_on_capture_buffer_does_not_block_the_restart(tmp_path: Path) -> None:
    """Reversed 2026-08-19; refusing here is what made the restart unreachable in practice.

    The refusal read as protecting recorded frames, but `capture.enabled` defaults to true and
    `serve` starts a buffer on every warm daemon, so it matched every daemon there is —
    thirteen consecutive calls in one session each warned and each paid the full device attach.
    It protected nothing retrievable either: under skew every `capture_*` command is in
    `_DAEMON_ONLY_METHODS` and raises rather than answering, so those frames stay unreadable
    until the daemon is replaced. What a restart must genuinely not interrupt is a live
    background job, and that rule lives in `test_a_stale_daemon_does_not_tax_every_call.py`.
    """
    fake = FakeDaemonModule(capturing=True, socket=str(tmp_path / "daemon.sock"))
    assert cli._replace_skewed_daemon(fake, _Cfg(), "0.6.0+srcOLD") is True
    assert fake.calls == ["stop", "start"], "the warm path is restored, not abandoned"


def test_a_restart_that_does_not_resolve_skew_reports_failure(tmp_path: Path) -> None:
    """If the replacement still serves other code, say so — the caller must fall back."""
    fake = FakeDaemonModule(restart_matches=False, socket=str(tmp_path / "daemon.sock"))
    assert cli._replace_skewed_daemon(fake, _Cfg(), "0.6.0+srcOLD") is False


def _route_config(tmp_path: Path) -> Config:
    cfg = Config()
    cfg.daemon.enabled = True
    cfg.daemon.socket = str(tmp_path / "daemon.sock")
    cfg.cache.dir = str(tmp_path / "cache")
    cfg.device.serial = "fictional-5554"
    return cfg


def test_route_never_replays_a_request_whose_daemon_outcome_is_unknown(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _route_config(tmp_path)
    mutations: list[int] = []

    class UnknownClient:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def call(self, _cmd: str, **_kwargs: Any) -> dict[str, Any]:
            raise DaemonOutcomeUnknownError("response timed out")

    engine = SimpleNamespace(
        config=cfg,
        _lease_owner=None,
        _lease_owner_resolved=None,
        tap=lambda **_kwargs: mutations.append(1),
    )
    monkeypatch.setattr(daemon_mod, "is_running", lambda _cfg: True)
    monkeypatch.setattr(daemon_mod, "running_version", lambda _cfg: daemon_mod._aua_version())
    monkeypatch.setattr(daemon_mod, "DaemonClient", UnknownClient)

    with pytest.raises(DaemonOutcomeUnknownError):
        cli._route(engine, "tap", element_id=1)

    assert mutations == []


def test_route_refuses_in_process_fallback_while_daemon_pid_is_live(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _route_config(tmp_path)
    mutations: list[int] = []

    class BusyClient:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def call(self, _cmd: str, **_kwargs: Any) -> dict[str, Any]:
            raise OSError("busy socket")

    engine = SimpleNamespace(
        config=cfg,
        _lease_owner=None,
        _lease_owner_resolved=None,
        tap=lambda **_kwargs: mutations.append(1),
    )
    monkeypatch.setattr(daemon_mod, "is_running", lambda _cfg: True)
    monkeypatch.setattr(daemon_mod, "running_version", lambda _cfg: None)
    monkeypatch.setattr(daemon_mod, "DaemonClient", BusyClient)
    monkeypatch.setattr(daemon_mod, "process_running", lambda _cfg: True)

    with pytest.raises(DaemonBusyError):
        cli._route(engine, "tap", element_id=1)

    assert mutations == []
