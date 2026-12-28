"""``am start`` ends well even when no app takes the address, and AuA answered ``ok``."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from android_ui_analyser.errors import DeviceError
from android_ui_analyser.platforms.android_device import Uiautomator2Device

REFUSED = (
    "Starting: Intent { act=android.intent.action.VIEW dat=nowhere: }\n"
    "Error: Activity not started, unable to resolve Intent { act=android.intent.action.VIEW dat=nowhere: }\n"
)
BROUGHT = (
    "Starting: Intent { act=android.intent.action.VIEW dat=sample://home }\n"
    "Warning: Activity not started, its current task has been brought to the front\n"
)


def _device(answer: str) -> tuple[Uiautomator2Device, list[str]]:
    asked: list[str] = []

    def shell(command: str) -> Any:
        asked.append(command)
        return SimpleNamespace(output=answer, exit_code=0)

    device = object.__new__(Uiautomator2Device)
    device.serial, device._d = "emulator-5554", SimpleNamespace(shell=shell)
    return device, asked


@pytest.mark.parametrize("package", [None, "com.example.app"])
def test_an_address_no_app_takes_is_an_error(package: str | None) -> None:
    device, asked = _device(REFUSED)
    with pytest.raises(DeviceError) as caught:
        device.open_link("nowhere:a b", package=package)
    assert caught.value.code == "link_not_handled" and "Nothing was opened" in caught.value.hint
    assert ("--no-package-pin" in caught.value.hint) is bool(package)
    assert len(asked) == 1 and "'nowhere:a b'" in asked[0]


@pytest.mark.parametrize("answer", ["Starting: Intent { }", BROUGHT])
def test_an_address_an_app_takes_is_fine(answer: str) -> None:
    device, asked = _device(answer)
    device.open_link("sample://home", package="com.example.app")
    assert asked == ["am start -a android.intent.action.VIEW -d sample://home -p com.example.app"]
