from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from android_ui_analyser import mcp_server, walk_video
from android_ui_analyser.walk_evidence import WalkEvidence
from conftest import make_config
from test_capture_evidence import _buffer


def test_empty_buffer_does_not_invent_video(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("a single sample cannot provide video")
    monkeypatch.setattr(walk_video, "_encoder", forbidden)
    assert walk_video.export_clip([], start_ms=1, end_ms=5)["video_status"] == "insufficient_frames"
    assert walk_video.export_clip([{}], start_ms=1, end_ms=5)["video_status"] == "insufficient_frames"


def test_only_frozen_samples_and_no_partial_output(tmp_path, monkeypatch):
    from subprocess import CompletedProcess

    buf = _buffer(tmp_path)
    owner = SimpleNamespace(session_id="test", owner="tester")
    evidence = WalkEvidence(SimpleNamespace(_capture=buf), owner, images=False)
    buf._tick()
    buf._tick()
    result = {"mode": "run"}
    monkeypatch.delenv("AUA_REMOTE_WORKSPACE", raising=False)
    monkeypatch.setattr(walk_video, "_encoder", lambda: None)
    evidence.finish(result, video=True)
    recording = result["recording"]
    assert recording["video_status"] == "ffmpeg_unavailable" and recording["frames"] == 2
    buf._tick()
    _, samples = buf.evidence_store.read(recording["ref"])
    assert len(samples) == 2
    span = {"start_ms": recording["start_ms"], "end_ms": recording["end_ms"]}
    monkeypatch.setattr(walk_video, "_encoder", lambda: Path("/usr/bin/ffmpeg"))

    def fail(argv, **kwargs):
        assert kwargs["timeout"] <= 3 and kwargs["input"].startswith(b"\xff\xd8")
        assert "pipe:0" in argv and "pipe:1" in argv
        return CompletedProcess(argv, 1, stdout=b"partial")
    monkeypatch.setattr(walk_video.subprocess, "run", fail)
    assert walk_video.export_clip(samples, **span) == {"video_status": "encoding_failed"}
    assert not list(tmp_path.rglob("*.mp4"))

    def succeed(argv, **kwargs):
        return CompletedProcess(argv, 0, stdout=b"\x00\x00\x00\x10ftyp----mdat")
    monkeypatch.setattr(walk_video.subprocess, "run", succeed)
    store = buf.evidence_store
    initial = store.disk_bytes()
    exported = walk_video.export_clip(samples, **span)
    video = Path(exported["video_path"])
    assert video.is_file() and store.disk_bytes() == initial + video.stat().st_size
    store.prune(initial)
    assert not video.exists()


def test_protected_screen_never_returns_a_clip_or_recording_handle(tmp_path):
    owner = SimpleNamespace(session_id="test", owner="tester")
    for reason in ("protected_screen", "target_changed", "context_changed", "unsafe_context"):
        buf = _buffer(tmp_path / reason)
        evidence = WalkEvidence(SimpleNamespace(_capture=buf), owner, images=False)
        buf._tick()
        buf._tick()
        result = {"mode": "run", "reason": reason}
        evidence.finish(result, video=True)
        assert result["recording"] == {"status": "withheld", "video_status": "withheld"}


def test_remote_video_download_grant_is_confined_to_its_workspace(tmp_path, monkeypatch):
    from android_ui_analyser.mcp_http import PUBLIC_URL_ENV, WORKSPACE_ENV

    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv(PUBLIC_URL_ENV, "https://example.test")
    monkeypatch.setenv(WORKSPACE_ENV, str(root))
    engine = SimpleNamespace(config=make_config(cache={"dir": str(tmp_path / "cache")}))
    for base in (tmp_path, root):
        clip = base / "example.mp4"
        clip.write_bytes(b"fixture")
        data = {"action": "session-walk", "recording": {"video_path": str(clip)}}
        assert mcp_server._link_frames(engine, data) == (base == root)
        assert ("example.test" in json.dumps(data)) == (base == root)
