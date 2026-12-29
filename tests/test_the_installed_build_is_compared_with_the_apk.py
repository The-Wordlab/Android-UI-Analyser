"""Equal versions do not prove an equal build: AuA compares the APK itself."""

from __future__ import annotations

import hashlib
import subprocess

import pytest

from android_ui_analyser.platforms import android_apk

ONE = "package:/data/app/~~a==/com.example.app-b==/base.apk\n"
SPLIT = ONE + "package:/data/app/~~a==/com.example.app-b==/split_config.en.apk\n"


@pytest.mark.parametrize(
    ("listed", "hashed", "expected"),
    [
        (ONE, hashlib.sha256(b"new build").hexdigest(), True),
        (ONE, hashlib.sha256(b"old build").hexdigest(), False),
        (ONE, "sha256sum: not found", None),
        (SPLIT, hashlib.sha256(b"old build").hexdigest(), None),
        ("", "", None),
    ],
)
def test_the_copy_on_the_device_is_compared(
    tmp_path, monkeypatch, listed: str, hashed: str, expected: bool | None
) -> None:
    def adb(_serial: str, *args: str, timeout_s: float) -> subprocess.CompletedProcess[str]:
        out = listed if args[1] == "pm" else f"{hashed}  /data/app/base.apk\n"
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

    monkeypatch.setattr(android_apk, "_adb", adb)
    bundle = tmp_path / "example.apk"
    bundle.write_bytes(b"new build")

    assert android_apk.installed_copy_matches("emulator-5554", "com.example.app", bundle) is expected
