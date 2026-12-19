"""Step images and a bounded reference into an already running capture buffer."""

from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING, Any

from .errors import JobCancelledError
from .schema import AnalyzeResult

if TYPE_CHECKING:
    from PIL import Image

    from .engine import Engine
    from .session import SessionState


class WalkEvidence:
    def __init__(self, engine: Engine, state: SessionState, *, images: bool):
        self.engine = engine
        self.images = images
        self.thumbnails: list[tuple[int, str, Image.Image]] = []
        self.buffer = engine._capture
        self.ref = None
        if self.buffer is not None:
            with contextlib.suppress(Exception):
                self.ref = self.buffer.begin_evidence(
                    "session-walk", session_id=state.session_id, owner=state.owner,
                )["ref"]
        self.started = time.monotonic()

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self.started) * 1000)

    def attach(self, row: dict[str, Any], frame: AnalyzeResult) -> None:
        """Only save pixels when requested and the fresh UI has passed the sensitive-view check."""
        if not self.images:
            return
        try:
            from PIL import Image

            pixels = self.engine._last_analyze_image if (
                frame is self.engine._last_analyze_result
            ) else None
            if pixels is None:
                pixels = self.engine._screenshot(max_reuse_ms=0)
            if (pixels.width, pixels.height) != (frame.screen.width, frame.screen.height):
                row["image_unavailable"] = "geometry_changed"
                return
            self.engine._with_raw_image(frame, True, image=pixels)
            row["meta"] = {"raw_image": frame.meta.raw_image}
            thumbnail = pixels.pil().copy()
            thumbnail.thumbnail((520, 380), Image.Resampling.LANCZOS)
            self.thumbnails.append((row["step"], row["action"], thumbnail))
        except JobCancelledError:
            raise
        except Exception:
            row["image_unavailable"] = "capture_failed"

    def _overview(self, *, compare: bool) -> dict[str, Any]:
        from PIL import Image, ImageDraw

        width = max(im.width for _, _, im in self.thumbnails) + 16
        height = max(im.height for _, _, im in self.thumbnails) + 38
        count = len(self.thumbnails)
        sheet = Image.new("RGB", (min(count, 2) * width, ((count + 1) // 2) * height), "#f1f5f9")
        draw = ImageDraw.Draw(sheet)
        pictures = self.thumbnails
        if compare:
            # Compare the destinations side by side. Keep return frames underneath.
            pictures = sorted(pictures, key=lambda x: (x[1] != "open", x[0]))
        for i, (step, action, image) in enumerate(pictures):
            x, y = (i % 2) * width, (i // 2) * height
            title = f"{step}   {action}"
            if compare:
                title += "   choice " + ("A" if step <= 2 else "B")
            draw.text((x + 8, y + 8), title, fill="#0f172a")
            sheet.paste(image, (x + (width - image.width) // 2, y + 28))
        serial = self.engine.device.serial
        path = self.engine._default_annotate_path(serial, suffix="walk", timestamped=True)
        sheet.save(path)
        self.engine._prune_run_frames(serial, suffix="walk")
        return {"meta": {"raw_image": path}, "steps": [n for n, _, _ in pictures]}

    def finish(self, result: dict[str, Any], *, video: bool) -> None:
        result["elapsed_ms"] = self.elapsed_ms()
        result["recording"] = {"status": "unavailable"}
        if self.ref and self.buffer is not None:
            with contextlib.suppress(Exception):
                meta = self.buffer.finish_evidence(self.ref)
                result["recording"] = {
                    "status": "recorded" if meta["frames"] else "no_frames",
                    **{k: meta[k] for k in ("ref", "start_ms", "end_ms", "frames", "expires_ms")},
                }
        recording = result["recording"]
        if result.get("reason") in {
            "protected_screen", "target_changed", "unsafe_context", "context_changed",
            "session_finished", "missing_screen", "no_observation",
        }:
            recording = result["recording"] = {"status": "withheld"}
        if video:
            if recording["status"] == "withheld":
                recording["video_status"] = "withheld"
            elif not self.ref or self.buffer is None or recording.get("frames", 0) < 2:
                recording["video_status"] = "insufficient_frames"
            else:
                from .walk_video import export_clip

                recording["video_status"] = "encoding_failed"
                with contextlib.suppress(Exception):
                    meta, frames = self.buffer.evidence_store.read(self.ref)
                    recording.update(export_clip(
                        frames, start_ms=meta["start_ms"], end_ms=meta["end_ms"],
                    ))
        if self.thumbnails:
            with contextlib.suppress(Exception):
                result["overview"] = self._overview(compare=result["mode"] == "compare")
