"""Host limits: the check before each boot, the first-come queue, status and the config writer."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from android_ui_analyser import host
from android_ui_analyser.cli import app
from android_ui_analyser.config import HostCfg
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import HostBusyError
from conftest import make_config
from test_virtual_targets import _FakePlatform, _StrictVirtualTargets


def _config(tmp_path: Path, **limits: float):
    return make_config(
        cache={"dir": str(tmp_path / "cache")},
        lease={"enabled": False, "registry_dir": str(tmp_path / "leases")},
        memory={"enabled": False},
        host={"queue_wait_s": 0, **limits},
    )


def _snapshot(*, memory: float = 30.0, disk: float = 100.0, running: int = 0) -> host.HostSnapshot:
    return host.HostSnapshot(
        total_memory_gb=48.0,
        available_memory_gb=memory,
        disk_path="/",
        total_disk_gb=460.0,
        free_disk_gb=disk,
        running_virtual_targets=running,
    )


@pytest.fixture
def machine(monkeypatch: pytest.MonkeyPatch) -> dict[str, host.HostSnapshot]:
    state = {"now": _snapshot()}
    monkeypatch.setattr(host, "measure", lambda: state["now"])
    return state


def test_no_limits_means_no_checks_and_no_queue_files(tmp_path: Path, machine) -> None:
    cfg = _config(tmp_path)
    machine["now"] = _snapshot(memory=0.1, disk=0.1, running=99)

    assert not cfg.host.enabled
    with host.admitted(cfg, "agent-a"):
        pass
    assert not (tmp_path / "leases" / "host").exists()
    assert host.status(cfg)["can_start"] is True


def test_each_limit_names_its_own_shortfall() -> None:
    limits = HostCfg(min_free_memory_gb=12, min_free_disk_gb=40, max_virtual_targets=2)

    assert host.shortfalls(limits, _snapshot()) == []
    reasons = host.shortfalls(limits, _snapshot(memory=8, disk=30, running=2))
    assert reasons == [
        "8.0 GB memory available, 12 GB must stay free",
        "30.0 GB disk free, 40 GB must stay free",
        "2 emulators/simulators running, the limit is 2",
    ]


def test_a_full_machine_answers_host_busy_and_keeps_the_callers_place(tmp_path, machine) -> None:
    cfg = _config(tmp_path, max_virtual_targets=2)
    machine["now"] = _snapshot(running=2)

    with pytest.raises(HostBusyError) as busy, host.admitted(cfg, "agent-c"):
        pytest.fail("booted on a full machine")
    assert "the limit is 2" in busy.value.message
    assert [item["owner"] for item in host.queue(cfg)] == ["agent-c"]

    machine["now"] = _snapshot(running=1)
    with host.admitted(cfg, "agent-c"):
        pass
    assert host.queue(cfg) == []


def test_callers_boot_in_arrival_order(tmp_path, machine) -> None:
    cfg = _config(tmp_path, max_virtual_targets=2)
    machine["now"] = _snapshot(running=2)
    for agent in ("agent-c", "agent-d"):
        with pytest.raises(HostBusyError), host.admitted(cfg, agent):
            pass

    machine["now"] = _snapshot(running=1)
    with pytest.raises(HostBusyError) as busy, host.admitted(cfg, "agent-d"):
        pytest.fail("agent-d jumped the queue")
    assert "1 caller(s) ahead" in busy.value.message

    with host.admitted(cfg, "agent-c"):
        pass
    with host.admitted(cfg, "agent-d"):
        pass


def test_one_boot_at_a_time(tmp_path, machine) -> None:
    cfg = _config(tmp_path, min_free_memory_gb=4)

    with host.admitted(cfg, "agent-a"):
        assert host.status(cfg)["can_start"] is False
        with pytest.raises(HostBusyError) as busy, host.admitted(cfg, "agent-b"):
            pytest.fail("two boots at once")
        assert "another emulator or simulator is starting" in busy.value.message
    with host.admitted(cfg, "agent-b"):
        pass


def test_a_caller_that_stopped_retrying_loses_its_place(tmp_path, machine) -> None:
    cfg = _config(tmp_path, max_virtual_targets=1)
    machine["now"] = _snapshot(running=1)
    with pytest.raises(HostBusyError), host.admitted(cfg, "gone-agent"):
        pass
    ticket = next((tmp_path / "leases" / "host" / "boot" / "queue").glob("*.json"))
    data = json.loads(ticket.read_text())
    data["seen_at"] = time.time() - host.TICKET_HOLD_S - 1
    ticket.write_text(json.dumps(data))

    machine["now"] = _snapshot(running=0)
    with host.admitted(cfg, "next-agent"):
        pass
    assert not ticket.exists()


def test_engine_checks_the_machine_before_every_start_and_provision(tmp_path, machine) -> None:
    cfg = _config(tmp_path, min_free_disk_gb=40)
    service = _StrictVirtualTargets()
    engine = Engine(cfg, platform=_FakePlatform(cfg, service))
    machine["now"] = _snapshot(disk=10)

    with pytest.raises(HostBusyError):
        engine.virtual_target_start("small-simulator", owner="agent-a")
    with pytest.raises(HostBusyError):
        engine.virtual_target_provision("small-simulator", owner="agent-a")
    assert [name for name, _ in service.calls] == []

    machine["now"] = _snapshot(disk=100)
    engine.virtual_target_provision("small-simulator", owner="agent-a")
    assert [name for name, _ in service.calls] == ["provision"]


def test_status_reports_room_limits_and_queue(tmp_path, machine) -> None:
    cfg = _config(tmp_path, min_free_memory_gb=12, min_free_disk_gb=40, max_virtual_targets=3)
    machine["now"] = _snapshot(memory=20, disk=59, running=1)

    out = host.status(cfg)

    assert out["can_start"] is True and out["limits_enabled"] is True
    assert out["memory"]["headroom_gb"] == 8.0
    assert out["disk"]["headroom_gb"] == 19.0
    assert out["virtual_targets"] == {"running": 1, "max": 3, "free_slots": 2}
    assert out["queue"] == []


def test_write_limits_edits_only_the_host_block(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("# my settings\ndevice:\n  serial: emulator-5554\nhost:\n  min_free_disk_gb: 10\n\nlogs:\n  enabled: true\n")

    assert host.write_limits({"min_free_memory_gb": 12}, path) == {
        "min_free_disk_gb": 10,
        "min_free_memory_gb": 12,
    }
    text = path.read_text()
    assert text.startswith("# my settings\ndevice:\n  serial: emulator-5554\nhost:\n")
    assert text.endswith("logs:\n  enabled: true\n")

    fresh = tmp_path / "new" / "config.yaml"
    host.write_limits({"max_virtual_targets": 2}, fresh)
    assert fresh.read_text() == "host:\n  max_virtual_targets: 2\n"
    with pytest.raises(ValueError):
        host.write_limits({"max_virtual_targets": -1}, fresh)


def test_cli_sets_and_reports_this_machines_limits(tmp_path: Path, monkeypatch, machine) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("AUA_LEASE__REGISTRY_DIR", str(tmp_path / "leases"))

    result = CliRunner().invoke(
        app, ["host", "limits", "--min-free-memory-gb", "12", "--max-virtual-targets", "2"]
    )

    assert result.exit_code == 0, result.output
    out = json.loads(result.output)
    assert out["written"] == {"min_free_memory_gb": 12.0, "max_virtual_targets": 2}
    assert out["limits_enabled"] is True and out["virtual_targets"]["max"] == 2
    status = json.loads(CliRunner().invoke(app, ["host", "status"]).output)
    assert status["memory"]["min_free_gb"] == 12.0

