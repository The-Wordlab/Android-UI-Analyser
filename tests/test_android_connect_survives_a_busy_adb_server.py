"""A shared adb server sometimes refuses uiautomator2's server push with a bare FAIL.

Seen on a machine whose adb server CI runners also use: session_start failed with
`could not connect to device 'emulator-5554': FAIL`, and the same push succeeded seconds later.
"""

from __future__ import annotations

from typing import Any

import adbutils
import pytest
import uiautomator2

from android_ui_analyser.errors import DeviceError
from android_ui_analyser.platforms import android_device
from android_ui_analyser.platforms.android_device import Uiautomator2Device


class _Connected:
    settings: dict[str, Any] = {}


def _connect_failing(monkeypatch: pytest.MonkeyPatch, errors: list[Exception]) -> list[str]:
    attempts: list[str] = []

    def connect(serial: str) -> _Connected:
        attempts.append(serial)
        if errors:
            raise errors.pop(0)
        return _Connected()

    monkeypatch.setattr(uiautomator2, "connect", connect)
    monkeypatch.setattr(android_device.time, "sleep", lambda _s: None)
    return attempts


def test_a_push_refused_once_is_tried_again(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = _connect_failing(monkeypatch, [adbutils.AdbError("FAIL")])

    device = Uiautomator2Device("emulator-5554")

    assert attempts == ["emulator-5554", "emulator-5554"]
    assert isinstance(device._d, _Connected)


def test_an_adb_server_that_keeps_refusing_still_fails_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = _connect_failing(monkeypatch, [adbutils.AdbError("FAIL") for _ in range(5)])

    with pytest.raises(DeviceError, match="could not connect to device 'emulator-5554': FAIL"):
        Uiautomator2Device("emulator-5554")
    assert len(attempts) == android_device._CONNECT_ATTEMPTS


def test_a_failure_that_is_not_adb_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    error = uiautomator2.ConnectError("device emulator-5554 not online")
    attempts = _connect_failing(monkeypatch, [error, error])

    with pytest.raises(DeviceError, match="not online"):
        Uiautomator2Device("emulator-5554")
    assert len(attempts) == 1
