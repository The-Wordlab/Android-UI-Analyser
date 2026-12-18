"""session_finish reports what the session cost: its target process and the host."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from android_ui_analyser import emulator, host, mcp_http, mic, session_resources
from android_ui_analyser.engine import Engine
from android_ui_analyser.schema import AnalyzeResult, DeviceInfo, Meta, Screen
from android_ui_analyser.session import create_session_state
from conftest import make_config


@pytest.mark.parametrize(
    ("text", "seconds"),
    [("129:10.90", 7750.9), ("01:02:03", 3723.0), ("1-00:00:05", 86405.0)],
)
def test_ps_cpu_time_reads_as_seconds_on_macos_and_linux(text: str, seconds: float) -> None:
    assert session_resources._cpu_seconds(text) == pytest.approx(seconds)


def _observation(serial: str) -> AnalyzeResult:
    return AnalyzeResult(
        screen=Screen(width=1080, height=2400, package="com.example.catalog", source="hierarchy"),
        elements=[],
        meta=Meta(duration_ms=10, tier_used="hierarchy", path="hierarchy", device_serial=serial),
    )


def test_session_finish_reports_the_emulator_and_host_it_used(
    tmp_path: Path, monkeypatch: Any
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "flow.mp4").write_bytes(b"video-bytes")
    monkeypatch.setenv(mcp_http.WORKSPACE_ENV, str(workspace))
    monkeypatch.setattr(mic, "preflight", lambda target_id: {"ok": True, "target_id": target_id})
    ps = iter(["1:40.00 2048000\n", "3:10.50 2252800\n"])
    monkeypatch.setattr(host, "_run", lambda argv: next(ps))
    snapshots = iter(
        [
            host.HostSnapshot(32.0, 12.04, "/", 500.0, 200.0),
            host.HostSnapshot(32.0, 9.5, "/", 500.0, 199.2),
        ]
    )
    monkeypatch.setattr(host, "measure", lambda: next(snapshots))
    cfg = make_config(
        cache={"dir": str(tmp_path / "cache")},
        memory={"enabled": False, "dir": str(tmp_path / "memory")},
    )
    engine = Engine(cfg)
    online: list[DeviceInfo] = []
    monkeypatch.setattr(engine, "_list_targets", lambda: list(online))
    monkeypatch.setattr(engine.platform, "probe_target_capabilities", lambda _serial: {})
    monkeypatch.setattr(emulator, "select_avd_for_session", lambda avd, **_kwargs: avd)

    def fake_start(avd: str, **_kwargs: Any) -> dict[str, Any]:
        online.append(DeviceInfo(serial="emulator-5590", model="fake", android_version="14"))
        record = {"avd": avd, "serial": "emulator-5590", "pid": 4242, "started_at": 1.0}
        records = tmp_path / "cache" / "emulator"
        records.mkdir(parents=True, exist_ok=True)
        (records / "fake.p5590.json").write_text(json.dumps(record))
        return {"ok": True, "serial": "emulator-5590", "avd": avd, "instance": "fake.p5590"}

    monkeypatch.setattr(emulator, "start", fake_start)
    monkeypatch.setattr(engine, "analyze", lambda **_kwargs: _observation("emulator-5590"))

    started = engine.session_start("inspect the theme", start_emulator=True, avd="Small_Phone")
    finished = engine.session_finish(started["session_id"], allow_incomplete=True)

    resources = finished["resources"]
    assert resources["duration_s"] >= 0
    assert isinstance(resources["tool_calls"], int)
    assert resources["target"] == {
        "platform": "android",
        "serial": "emulator-5590",
        "pid": 4242,
        "cpu_s": 90.5,
        "rss_mb_start": 2000,
        "rss_mb_end": 2200,
    }
    assert resources["host"] == {
        "memory_available_gb_start": 12.0,
        "memory_available_gb_end": 9.5,
        "disk_free_gb_start": 200.0,
        "disk_free_gb_end": 199.2,
    }
    release = resources["release"]
    assert release["target"] == "kept_warm"
    assert release["idle_stop_s"] == 1200.0 and release["rss_mb_held"] == 2200
    assert release["stops_around"]
    assert resources["files"]["count"] == 1 and resources["files"]["bytes"] == 11
    assert engine._session_finish_summary(finished)["resources"] == resources


def test_values_nobody_could_measure_are_null(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.delenv(mcp_http.WORKSPACE_ENV, raising=False)

    def unavailable(*_args: Any) -> Any:
        raise OSError("not on this host")

    class _NoRecords:
        def target_pid(self, target_id: str) -> int | None:
            raise OSError("records unreadable")

    monkeypatch.setattr(host, "measure", unavailable)
    state = create_session_state(
        tmp_path,
        goal="open the page",
        serial="browser:1",
        owner=None,
        recommended_kind="analyze",
        recommended_cli="aua analyze",
        network_backup_preexisting=False,
        network_profile_preexisting=False,
        platform="web",
    )
    end = session_resources.sample(_NoRecords(), "browser:1")  # type: ignore[arg-type]

    resources = session_resources.summary(
        state, end, tool_calls=None, cleanup=[], runtime_closed=True
    )

    assert resources["target"] == {
        "platform": "web",
        "serial": "browser:1",
        "pid": None,
        "cpu_s": None,
        "rss_mb_start": None,
        "rss_mb_end": None,
    }
    assert set(resources["host"].values()) == {None}
    assert resources["release"] == {"target": "runtime_closed"}
    assert "files" not in resources
