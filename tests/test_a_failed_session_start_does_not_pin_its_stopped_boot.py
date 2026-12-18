"""A session_start that stops the emulator it booted leaves the next one free to boot again.

Seen over `aua mcp --http`: the first session_start booted emulator-5554, failed to connect,
and stopped the emulator, as it should. The engine stayed pinned to emulator-5554, so the same
call ten minutes later failed in 1.7 s with "device 'emulator-5554' is not attached" instead
of booting a new target.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import DeviceError
from android_ui_analyser.platforms.virtual_targets import (
    OwnedVirtualTargetStopRequest,
    VirtualTargetInstance,
    VirtualTargetProvisionRequest,
    VirtualTargetStopResult,
)
from android_ui_analyser.schema import DeviceInfo
from conftest import make_config


def test_the_retry_after_a_failed_connect_boots_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = Engine(
        make_config(
            cache={"dir": str(tmp_path / "run")},
            lease={"registry_dir": str(tmp_path / "coordination")},
            memory={"enabled": False},
        )
    )
    engine._lease_owner = "session-agent"
    online: list[DeviceInfo] = []
    calls: list[str] = []

    class VirtualDevices:
        def provision_virtual_target(
            self, request: VirtualTargetProvisionRequest
        ) -> VirtualTargetInstance:
            calls.append("provision")
            online.append(DeviceInfo(serial="emulator-5554", model="fresh", android_version="14"))
            return VirtualTargetInstance(
                target_id="emulator-5554", definition_id="medium", instance_token="medium.p5554"
            )

        def stop_virtual_target_instance(
            self, request: OwnedVirtualTargetStopRequest
        ) -> VirtualTargetStopResult:
            calls.append("stop")
            online.clear()
            return VirtualTargetStopResult(stopped_target_ids=("emulator-5554",))

    def connect(target: Any) -> Any:
        calls.append(f"connect {target}")
        raise DeviceError(f"could not connect to device '{target}': FAIL")

    monkeypatch.setattr(engine, "_list_targets", lambda: list(online))
    monkeypatch.setattr(
        engine.platform,
        "capability",
        lambda name: VirtualDevices() if name == "virtual_targets" else None,
    )
    monkeypatch.setattr(engine, "_connect_target", connect)

    for _ in range(2):
        with pytest.raises(DeviceError, match="FAIL"):
            engine.session_start("open the settings screen", start_emulator=True)

    assert calls == ["provision", "connect emulator-5554", "stop"] * 2
    assert engine.config.device.serial is None
