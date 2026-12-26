"""There is one Mac. A refusal names the holder and how to be handed the Mac, nothing else."""

from __future__ import annotations

import json
import os
import sys

import pytest

from android_ui_analyser import leases
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import DeviceLeasedError
from android_ui_analyser.platforms import macos_runtime
from android_ui_analyser.platforms.identity import target_ref
from fake_chat_mac import ChatMac, engine


@pytest.fixture(autouse=True)
def a_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("shutil.which", lambda name: f"/fake/bin/{name}")
    monkeypatch.setattr(macos_runtime.time, "sleep", lambda _s: None)
    monkeypatch.setattr(leases, "resolve_owner", lambda *_: "agent-two")


@pytest.mark.parametrize("explicit", [False, True])
def test_the_hint_fits_a_single_shared_mac(tmp_path, monkeypatch, explicit: bool) -> None:
    now = leases._now()
    registry = tmp_path / "leases"
    monkeypatch.setattr(leases, "_now", lambda: now - 1500)
    assert leases.acquire(registry, "mac", owner="agent-one", ttl_s=7200, platform="macos")
    monkeypatch.setattr(leases, "_now", lambda: now)

    mac = ChatMac()
    lease = {"enabled": True, "registry_dir": str(registry)}
    device = {"platform": "macos", **({"serial": "mac"} if explicit else {})}
    eng = engine(tmp_path, mac, lease=lease, device=device)
    with pytest.raises(DeviceLeasedError) as caught:
        eng.analyze()

    hint = caught.value.hint or ""
    assert "agent-one has held it for 25 min and last used it 25 min ago." in hint
    assert "emulator" not in hint and "lease release" not in hint
    assert "lease transfer mac" in hint and "lease accept" in hint and "--wait-for-lease" in hint
    assert "Never take it with --force" in hint
    # Pinning a process is the answer to `macos_app_ambiguous`, not to a busy Mac.
    assert "whichever app or process it names" in hint and "PID:" not in hint
    # Nothing was read from the Mac, and the lease is untouched.
    assert not mac.sent("see")
    assert leases.holder(registry, "mac", platform="macos") == "agent-one"


def _mac(tmp_path, *, idle_stop_s: float | None = None):
    teardown = {} if idle_stop_s is None else {"virtual_target_idle_stop_s": idle_stop_s}
    lease = {"enabled": True, "registry_dir": str(tmp_path / "leases")}
    return engine(tmp_path, ChatMac(), lease=lease, device={"platform": "macos"}, teardown=teardown)


def _live(name: str) -> str:
    return f"{name}-{os.getpid()}-{leases._proc_started(os.getpid())}"


def _as(monkeypatch, owner: str) -> None:
    monkeypatch.setattr(leases, "resolve_owner", lambda *_: owner)


def _quiet_for(tmp_path, seconds: float) -> None:
    path = leases._lease_path(tmp_path / "leases", target_ref("mac", platform="macos"))
    entry = json.loads(path.read_text(encoding="utf-8"))
    entry["last_activity"] -= seconds
    path.write_text(json.dumps(entry), encoding="utf-8")


def test_a_forgotten_mac_frees_itself_for_the_next_agent(tmp_path, monkeypatch) -> None:
    first, second = _live("first"), _live("second")
    _as(monkeypatch, first)
    forgetful = _mac(tmp_path)
    forgetful._lease_device()

    _as(monkeypatch, second)
    with pytest.raises(DeviceLeasedError) as busy:
        _mac(tmp_path)._lease_device()
    assert "not used for 20 min frees by itself" in (busy.value.hint or "")

    _quiet_for(tmp_path, 1201)
    assert _mac(tmp_path)._lease_device() == "mac"
    # The first agent does not get it back from under the second one.
    with pytest.raises(DeviceLeasedError, match="no longer leased"):
        forgetful.begin_device_use("mac")
    assert leases.holder(tmp_path / "leases", "mac", platform="macos") == second


def test_an_agent_that_comes_back_to_a_free_mac_carries_on(tmp_path, monkeypatch) -> None:
    owner = _live("first")
    _as(monkeypatch, owner)
    eng = _mac(tmp_path)
    eng._lease_device()
    _quiet_for(tmp_path, 7200)
    registry = tmp_path / "leases"
    assert leases.holder(registry, "mac", platform="macos") is None

    eng.begin_device_use("mac")
    eng.release_device_use()
    assert leases.holder(registry, "mac", platform="macos") == owner

    # Given back is not the same as gone quiet.
    assert leases.release(registry, "mac", owner=owner, platform="macos")
    assert not leases.resume_idle(registry, "mac", owner=owner, platform="macos")


def test_a_warm_agent_gets_the_mac_again_after_another_one_is_done(tmp_path, monkeypatch) -> None:
    first, second, registry = _live("first"), _live("second"), tmp_path / "leases"
    _as(monkeypatch, first)
    eng = _mac(tmp_path)
    eng.analyze()
    eng.release_device_use()  # as the daemon and MCP do after each call
    old = eng._lease_generation_resolved
    _quiet_for(tmp_path, 1201)

    _as(monkeypatch, second)
    other = _mac(tmp_path)
    other._lease_device()
    _as(monkeypatch, first)
    with pytest.raises(DeviceLeasedError, match="no longer leased"):
        eng.analyze()
    with pytest.raises(DeviceLeasedError):
        eng._prepare_session_target(wait_for_lease_s=0, headed=False, audio=False)
    assert leases.holder(registry, "mac", platform="macos") == second

    assert leases.release(registry, "mac", owner=second, platform="macos")
    assert eng._prepare_session_target(wait_for_lease_s=0, headed=False, audio=False)["serial"] == "mac"
    eng.analyze()
    assert leases.holder(registry, "mac", platform="macos") == first
    assert eng._lease_generation_resolved != old  # nothing read before that is used again


def test_a_lease_that_went_quiet_can_be_given_back_for_good(tmp_path, monkeypatch) -> None:
    from typer.testing import CliRunner

    from android_ui_analyser.cli import app

    registry, owner = tmp_path / "leases", _live("first")
    monkeypatch.setenv("AUA_LEASE__REGISTRY_DIR", str(registry))
    monkeypatch.setenv("AUA_LEASE__ENABLED", "true")
    _as(monkeypatch, owner)
    assert leases.acquire(registry, "mac", owner=owner, platform="macos", idle_expiry_s=1200)
    _quiet_for(tmp_path, 1201)
    said = CliRunner().invoke(app, ["--platform", "macos", "lease", "release", "mac"])
    assert said.exit_code == 0, said.output
    assert "nobody held" not in said.output
    assert not leases.resume_idle(registry, "mac", owner=owner, platform="macos")


def test_a_long_wait_keeps_the_mac(tmp_path, monkeypatch) -> None:
    owner = _live("first")
    _as(monkeypatch, owner)
    eng = _mac(tmp_path)
    eng._lease_device()
    waits = sys.modules[Engine._job_sleep.__module__]
    clock = {"now": 1000.0}
    monkeypatch.setattr(waits.time, "monotonic", lambda: clock["now"])

    def nap(seconds: float) -> None:
        clock["now"] += seconds
        _quiet_for(tmp_path, seconds)

    monkeypatch.setattr(waits.time, "sleep", nap)
    eng._job_sleep(3 * 3600)
    assert clock["now"] == pytest.approx(1000 + 3 * 3600)
    assert leases.holder(tmp_path / "leases", "mac", platform="macos") == owner


def test_the_idle_limit_can_be_turned_off(tmp_path, monkeypatch) -> None:
    _as(monkeypatch, _live("first"))
    _mac(tmp_path, idle_stop_s=0)._lease_device()
    _quiet_for(tmp_path, 864000)
    _as(monkeypatch, _live("second"))
    with pytest.raises(DeviceLeasedError) as busy:
        _mac(tmp_path, idle_stop_s=0)._lease_device()
    assert "however long it is quiet" in (busy.value.hint or "")


def test_time_is_told_in_words(tmp_path) -> None:
    spelled = [leases._spell_seconds(value) for value in (0, 59, 60, 3599, 3600, 7500)]
    assert spelled == ["0 s", "59 s", "1 min", "59 min", "1 h 0 min", "2 h 5 min"]
    assert leases.describe_holder(tmp_path, "mac", platform="macos") is None
