"""`--needs medium-phone` keeps report recordings off small and extra-tall screens."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from android_ui_analyser import emulator
from android_ui_analyser.errors import UsageError
from android_ui_analyser.platforms import android
from android_ui_analyser.platforms.virtual_targets import (
    VirtualTargetInstance,
    VirtualTargetProvisionRequest,
)


@pytest.mark.parametrize(
    ("width", "height", "expected"),
    [
        (1080, 2400, True),  # Medium Phone, Pixel 7
        (1080, 2220, True),  # Pixel 3a
        (2400, 1080, True),  # landscape
        ("1080", "1920", True),
        (720, 1280, False),  # Small Phone
        (1344, 2992, False),  # extra large
        (1080, 2640, False),  # extra tall
        (2560, 1600, False),  # tablet
        (None, 2400, False),
    ],
)
def test_medium_phone_is_1080_wide_and_at_most_2400_tall(
    width: object, height: object, expected: bool
) -> None:
    assert emulator.is_medium_phone(width, height) is expected


def _avd(name: str, width: int, height: int) -> dict[str, Any]:
    return {
        "name": name,
        "rootable": True,
        "play_store": False,
        "lcd": {"width": width, "height": height, "density": 420},
    }


def test_session_boots_the_first_medium_phone_avd_not_the_first_avd(monkeypatch: Any) -> None:
    avds = [_avd("Small_Phone", 720, 1280), _avd("Pixel_7", 1080, 2400)]
    monkeypatch.setattr(emulator, "list_avds", lambda: {"details": avds})

    assert emulator.select_avd_for_session() == "Small_Phone"
    assert emulator.select_avd_for_session(needs=["medium-phone", "root"]) == "Pixel_7"
    with pytest.raises(UsageError, match="does not satisfy: medium-phone"):
        emulator.select_avd_for_session("Small_Phone", needs=["medium-phone"])

    monkeypatch.setattr(emulator, "list_avds", lambda: {"details": avds[:1]})
    with pytest.raises(UsageError) as failure:
        emulator.select_avd_for_session(needs=["medium-phone"])
    assert "Medium Phone" in (failure.value.hint or "")


def test_provisioning_selects_the_screen_and_leaves_window_flags_to_the_boot(
    monkeypatch: Any,
) -> None:
    selected: list[list[str]] = []

    def select(definition_id: str | None, *, needs: list[str]) -> Any:
        selected.append(list(needs))
        return emulator._virtual_definition(_avd("Pixel_7", 1080, 2400))

    monkeypatch.setattr(emulator, "select_virtual_target", select)
    monkeypatch.setattr(
        emulator,
        "start_virtual_target",
        lambda request: VirtualTargetInstance(
            target_id="emulator-5556", definition_id=request.definition_id
        ),
    )
    instance = emulator.provision_virtual_target(
        VirtualTargetProvisionRequest(needs=("medium-phone", "headed"))
    )

    assert instance.definition_id == "Pixel_7"
    assert selected == [["medium-phone"]]


def test_a_running_target_is_judged_by_the_size_it_shows(tmp_path: Path, monkeypatch: Any) -> None:
    sizes = {
        "emulator-5554": "Physical size: 720x1280",
        "emulator-5556": ("Physical size: 720x1280\nOverride size: 1080x2400"),
    }

    def shell(target_id: str, command: str) -> str:
        return sizes[target_id] if command == "wm size" else ""

    monkeypatch.setattr(android, "_android_shell", shell)
    monkeypatch.setattr(android, "_runtime_emulator_capabilities", lambda _target: {})

    assert android.probe_android_capabilities(tmp_path, "emulator-5554")["medium-phone"] is False
    assert android.probe_android_capabilities(tmp_path, "emulator-5556")["medium-phone"] is True

    # A cache written before this requirement existed is probed again rather than read as "no".
    cache = tmp_path / "caps" / "emulator-5556.json"
    cached = json.loads(cache.read_text())
    del cached["medium-phone"]
    cache.write_text(json.dumps(cached))
    assert android.probe_android_capabilities(tmp_path, "emulator-5556")["medium-phone"] is True
