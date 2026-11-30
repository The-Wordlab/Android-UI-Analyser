"""A web lease its agent stopped using frees itself, even while that agent's process lives."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from android_ui_analyser import leases
from android_ui_analyser.config import Config
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import DeviceLeasedError
from android_ui_analyser.platforms.chrome_extension import (
    ATTACHED_TARGET_ID,
    ChromeAttachOptions,
    ChromeExtensionConnection,
)
from android_ui_analyser.platforms.identity import target_ref
from android_ui_analyser.platforms.registry import PlatformFactory
from android_ui_analyser.platforms.web import WebPlatform
from test_chrome_extension import FakeBridge, FakeExtensionLauncher, _config

LIVE_OWNER = f"agent-{os.getpid()}-{leases._proc_started(os.getpid())}"


def _engine(tmp_path: Path, owner: str, *, idle_stop_s: float | None = None) -> Engine:
    config = _config(tmp_path)
    config.device.serial = None
    config.lease.enabled = True
    config.lease.registry_dir = str(tmp_path / "leases")
    if idle_stop_s is not None:
        config.teardown.virtual_target_idle_stop_s = idle_stop_s
    connection = ChromeExtensionConnection(ChromeAttachOptions(), bridge=FakeBridge())
    platform = WebPlatform(config, extension_launcher=FakeExtensionLauncher(connection))
    platform.options = platform.validate_options(config.platform_options("web"))
    engine = Engine(config, platform=platform)
    engine._lease_owner = owner
    return engine


def _last_used(registry: str, seconds_ago: float) -> None:
    path = leases._lease_path(registry, target_ref(ATTACHED_TARGET_ID, platform="web"))
    entry = json.loads(path.read_text(encoding="utf-8"))
    entry["last_activity"] = time.time() - seconds_ago
    path.write_text(json.dumps(entry), encoding="utf-8")


def test_a_live_agents_idle_tab_goes_to_the_next_agent(tmp_path: Path) -> None:
    holder = _engine(tmp_path, LIVE_OWNER)
    registry = holder.config.lease.registry_dir
    assert holder._lease_device() == ATTACHED_TARGET_ID

    with pytest.raises(DeviceLeasedError) as busy:
        _engine(tmp_path, "agent-b")._lease_device()
    assert "20 min frees by itself" in (busy.value.hint or "")

    _last_used(registry, 1201)
    assert _engine(tmp_path, "agent-b")._lease_device() == ATTACHED_TARGET_ID
    assert leases.holder(registry, ATTACHED_TARGET_ID, platform="web") == "agent-b"
    with pytest.raises(DeviceLeasedError, match="no longer leased"):
        leases.validate_use(registry, ATTACHED_TARGET_ID, owner=LIVE_OWNER, platform="web")


def test_turning_the_idle_stop_off_keeps_a_live_agents_lease(tmp_path: Path) -> None:
    holder = _engine(tmp_path, LIVE_OWNER, idle_stop_s=0)
    assert holder._lease_device() == ATTACHED_TARGET_ID

    _last_used(holder.config.lease.registry_dir, 10 * 24 * 3600)

    with pytest.raises(DeviceLeasedError):
        _engine(tmp_path, "agent-b", idle_stop_s=0)._lease_device()


def test_a_lease_without_an_idle_limit_still_lives_as_long_as_its_owner() -> None:
    assert PlatformFactory(Config()).create("android").lease_idle_expiry_s() is None
    old = time.time() - 10 * 24 * 3600
    owner_pid, owner_started = os.getpid(), leases._proc_started(os.getpid())
    device = {"owner_pid": owner_pid, "owner_started": owner_started, "last_activity": old}

    assert leases._expired(device) is False
    assert leases._expired({**device, "idle_expiry_s": 1200.0}) is True
    assert leases._expired({**device, "idle_expiry_s": 1200.0, "last_activity": time.time()}) is False
