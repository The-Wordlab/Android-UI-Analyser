"""An undo is tied to the target it belongs to, not to the app that is driven next."""

from __future__ import annotations

from typing import Any

import pytest

from android_ui_analyser import device_ledger
from android_ui_analyser.config import Config
from android_ui_analyser.errors import ConfigError
from android_ui_analyser.platforms.macos import MacPlatform
from android_ui_analyser.platforms.options_transport import platform_options_fingerprint


def _mark(options: dict[str, Any], tmp_path: Any) -> str:
    return platform_options_fingerprint(MacPlatform(Config()).recovery_options(options), key_dir=tmp_path)


def _pending(fingerprint: str) -> list[device_ledger.Entry]:
    return [device_ledger.Entry(
        key="page_access:7", kind="page_access", op="close_page_access", platform_options_fingerprint=fingerprint,
    )]


def test_another_mac_app_can_be_driven_while_an_undo_waits(tmp_path: Any) -> None:
    first = _mark({"app": "PID:7", "allow_os_prompts": True}, tmp_path)
    for options in ({"app": "Paper Boats"}, {}):
        device_ledger.require_options_match("mac", _pending(first), _mark(options, tmp_path), platform="macos")


def test_another_way_of_reaching_the_mac_still_counts(tmp_path: Any) -> None:
    with pytest.raises(ConfigError):
        device_ledger.require_options_match(
            "mac", _pending(_mark({}, tmp_path)), _mark({"peekaboo_path": "/opt/other"}, tmp_path), platform="macos",
        )
