"""An explicit observation profile must survive a cold start and govern warm reuse."""

import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from android_ui_analyser import daemon
from android_ui_analyser.config import Config, load_config
from android_ui_analyser.errors import UsageError
from android_ui_analyser.platforms.options_transport import encode_platform_options


@pytest.mark.parametrize("platform", ["android", "example-os"])
def test_observation_settings_replace_discovery_and_invalidate_old_runtime(
    tmp_path: Path,
    platform: str,
) -> None:
    path = tmp_path / "quiet.yaml"
    path.write_text(
        f"device: {{platform: {platform}}}\n"
        f"cache: {{dir: {tmp_path}}}\n"
        "profiles:\n"
        "  quiet:\n"
        "    capture: {enabled: false, sidecar: false}\n"
        "    output: {with_image: false}\n"
        "    logs: {enabled: false}\n"
        "    ocr: {enabled: false}\n"
        "    memory: {auto_record: false, dir: 'run, private'}\n"
        "    perf: {stable_delay_ms: {tap: 42}}\n"
        "    network: {app_hosts: ['one.example.test', 'two.example.test']}\n"
    )
    parent = load_config(explicit_path=path, profile="quiet", env={})
    old = load_config(explicit_path=path, env={})
    old.perf.stable_delay_ms["extra"] = 100
    identity = daemon.runtime_config_fingerprint(parent)
    assert daemon.runtime_config_fingerprint(old) != identity
    with tempfile.TemporaryFile() as f:
        f.write(encode_platform_options(daemon._observation_settings(parent)))
        f.seek(0)
        child = daemon._with_observation_settings(old, os.dup(f.fileno()))
    assert not child.output.with_image
    assert not child.logs.enabled and not child.ocr.enabled
    assert not child.capture.enabled and not child.capture.sidecar
    assert not child.memory.auto_record and child.memory.dir == "run, private"
    assert child.network.app_hosts == parent.network.app_hosts
    assert "extra" not in child.perf.stable_delay_ms
    assert child.perf.stable_delay_ms["tap"] == 42
    assert daemon.runtime_config_fingerprint(child) == identity
    child.output.with_image = True
    assert daemon.runtime_config_fingerprint(child) != identity
    assert "private" not in str(daemon.dispatch(SimpleNamespace(config=parent), {"cmd": "ping"}))


def test_one_call_flags_do_not_change_daemon_defaults_or_drop_live_browser(tmp_path: Path) -> None:
    path = tmp_path / "options.yaml"
    path.write_text(f"cache: {{dir: {tmp_path}}}\noutput: {{with_image: false}}\n")
    default = load_config(explicit_path=path, env={})
    opts = load_config(
        explicit_path=path,
        env={},
        cli_overrides={
            "output": {"with_image": True, "format": "pretty"},
            "logs": {"enabled": False},
            "timeouts": {"action_ms": 1234},
        },
    )
    assert opts.output.with_image and not opts.logs.enabled
    assert daemon.runtime_config_fingerprint(opts) == daemon.runtime_config_fingerprint(default)
    assert daemon._observation_settings(opts) == daemon._observation_settings(default)
    assert "_session_defaults" not in opts.model_dump()


def test_reject_partial_or_unrelated_section_transport() -> None:
    with tempfile.TemporaryFile() as f:
        f.write(b'{"models": {}}')
        f.seek(0)
        with pytest.raises(UsageError):
            daemon._with_observation_settings(Config(), os.dup(f.fileno()))
