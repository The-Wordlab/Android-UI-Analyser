"""A target listed in device.reserved, such as a CI runner's simulator, is never picked unasked."""

from __future__ import annotations

from pathlib import Path

import pytest

from android_ui_analyser.engine import Engine
from android_ui_analyser.platforms.ios import IOSPlatform
from test_ios_platform import NAME, OTHER_UDID, UDID, FakeSimulatorHost, _config


def _engine(tmp_path: Path, *, reserved: list[str], serial: str | None = None) -> Engine:
    config = _config(tmp_path)
    config.device.reserved = reserved
    config.device.serial = serial
    config.lease.enabled = True
    config.lease.registry_dir = str(tmp_path / "leases")
    host = FakeSimulatorHost()
    host.states[OTHER_UDID] = "Booted"
    return Engine(config, platform=IOSPlatform(config, runner=host))


@pytest.mark.parametrize("reserved", [[NAME], [UDID], [NAME.upper()]])
def test_a_reserved_simulator_is_skipped_for_a_free_one(tmp_path: Path, reserved: list[str]) -> None:
    assert _engine(tmp_path, reserved=reserved)._lease_device() == OTHER_UDID


def test_with_every_target_reserved_none_is_picked(tmp_path: Path) -> None:
    assert _engine(tmp_path, reserved=[UDID, OTHER_UDID])._lease_device() is None


def test_a_reserved_target_named_explicitly_is_still_reached(tmp_path: Path) -> None:
    assert _engine(tmp_path, reserved=[NAME], serial=UDID)._lease_device() == UDID


def test_an_android_emulator_is_reserved_by_its_avd_name(monkeypatch: pytest.MonkeyPatch) -> None:
    from android_ui_analyser import emulator
    from android_ui_analyser.config import Config
    from android_ui_analyser.platforms.android import AndroidPlatform
    from android_ui_analyser.schema import DeviceInfo

    monkeypatch.setattr(emulator, "avd_name_of_serial", lambda serial: "ci-api35")
    platform = AndroidPlatform(Config())

    assert platform.target_names(DeviceInfo(serial="emulator-5556", model="sdk")) == ["ci-api35"]
    assert platform.target_names(DeviceInfo(serial="R58M", model="Pixel 7")) == ["Pixel 7"]
