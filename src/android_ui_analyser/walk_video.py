"""Optional MP4 from the capture window of one walk. No target access."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

_MAX_BYTES = 32 * 1024 * 1024


def _encoder() -> Path | None:
    # Never run tooling from an uploaded workspace or the working directory.
    for directory in ("/usr/bin", "/opt/homebrew/bin", "/usr/local/bin"):
        path = Path(directory) / "ffmpeg"
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


def export_clip(
    frames: list[dict[str, Any]], *, start_ms: int, end_ms: int,
) -> dict[str, Any]:
    """Use recorded sample times, including gaps. Never invent frames from step screenshots."""
    if len(frames) < 2:
        return {"video_status": "insufficient_frames"}
    encoder = _encoder()
    if not encoder:
        return {"video_status": "ffmpeg_unavailable"}
    if end_ms - start_ms > 15_000 or len(frames) > 160:
        return {"video_status": "window_too_large"}
    # The caller has already checked every source against the sealed, target-scoped store.
    # Repeating the previous sample until the next timestamp preserves quiet intervals.
    images = bytearray()
    last = start_ms
    for i, frame in enumerate(frames):
        stamp = frame["t_ms"]
        next_stamp = frames[i + 1]["t_ms"] if i + 1 < len(frames) else end_ms
        if not last <= stamp <= next_stamp <= end_ms:
            return {"video_status": "timing_unavailable"}
        last = stamp
        source = Path(frame["path"])
        copies = max(1, round((next_stamp - stamp) / 100))
        if source.is_symlink() or source.stat().st_size * copies + len(images) > _MAX_BYTES:
            return {"video_status": "source_unavailable"}
        images.extend(source.read_bytes() * copies)

    workspace = os.environ.get("AUA_REMOTE_WORKSPACE")
    directory = Path(workspace) if workspace else Path(frames[0]["path"]).parent.parent
    # Deliver only a completed stream. ffmpeg never sees a filename, path or URL from a page.
    encoded = subprocess.run(
        [
            str(encoder), "-v", "error", "-nostdin", "-f", "image2pipe", "-vcodec", "mjpeg",
            "-framerate", "10", "-i", "pipe:0", "-an", "-map_metadata", "-1",
            "-vf", "scale=w='min(iw,1280)':h=-2:force_divisible_by=2,pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-pix_fmt", "yuv420p", "-c:v", "libx264", "-threads", "2", "-preset", "veryfast",
            "-movflags", "frag_keyframe+empty_moov", "-f", "mp4", "pipe:1",
        ],
        input=bytes(images), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3,
        cwd=encoder.parent, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, check=False,
    )
    if encoded.returncode or encoded.stdout[4:8] != b"ftyp" or b"mdat" not in encoded.stdout:
        return {"video_status": "encoding_failed"}
    with tempfile.NamedTemporaryFile(
        dir=directory, prefix="walk-", suffix=".mp4", delete=False,
    ) as stream:
        try:
            stream.write(encoded.stdout)
            stream.flush()
        except OSError:
            Path(stream.name).unlink(missing_ok=True)
            raise
    return {
        "video_status": "sampled", "video_path": stream.name,
        "first_sample_ms": frames[0]["t_ms"] - start_ms,
        "last_sample_ms": frames[-1]["t_ms"] - start_ms,
    }
