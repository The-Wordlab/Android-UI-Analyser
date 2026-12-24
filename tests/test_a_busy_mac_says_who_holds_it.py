"""There is one Mac. A refusal names the holder and how to be handed the Mac, nothing else."""

from __future__ import annotations

import pytest

from android_ui_analyser import leases
from android_ui_analyser.errors import DeviceLeasedError
from android_ui_analyser.platforms import macos_runtime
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


def test_time_is_told_in_words(tmp_path) -> None:
    spelled = [leases._spell_seconds(value) for value in (0, 59, 60, 3599, 3600, 7500)]
    assert spelled == ["0 s", "59 s", "1 min", "59 min", "1 h 0 min", "2 h 5 min"]
    assert leases.describe_holder(tmp_path, "mac", platform="macos") is None
