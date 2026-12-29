"""The path given to record start names a folder on the device, also over ``aua mcp --http``."""

from __future__ import annotations

import pytest

from android_ui_analyser.mcp_remote import confine
from android_ui_analyser.platforms import android_recording
from conftest import make_config


@pytest.mark.parametrize("tool", ["screen_record_start", "record_start"])
def test_the_server_does_not_turn_it_into_a_folder_of_its_own(tool: str) -> None:
    assert confine(tool, {"path": "viewer.mp4"}, make_config()) == {"path": "viewer.mp4"}


@pytest.mark.parametrize(
    ("requested", "prefix"),
    [
        (None, "/sdcard/aua.aua-recording-"),
        ("viewer.mp4", "/sdcard/viewer.mp4.aua-recording-"),
        ("/sdcard/Movies/viewer", "/sdcard/Movies/viewer.aua-recording-"),
    ],
)
def test_a_bare_name_lands_in_shared_storage(requested: str | None, prefix: str) -> None:
    assert android_recording.destination(requested).startswith(prefix)
