"""Apple Vision OCR provider (macOS only, via pyobjc).

Uses VNRecognizeTextRequest to recognise text.  Vision returns normalised
bounding boxes with a *bottom-left* origin; we convert to pixel coords with a
*top-left* origin before returning TextBox objects.

Tunable via ``models.apple_vision`` config block:
  recognition_level: "accurate" (default) | "fast" (Neural Engine hot path, truncates)
  max_width: downscale wider screenshots before OCR, then map boxes to original pixels. Text
    keeps at least two pixels per layout point where the adapter reports the layout width, so a
    Mac window picture is read as it is.
  languages: "auto" (default) finds the script of each line | a list such as [ar-SA, en-US],
    most important first. Vision has no Persian model. Its Arabic one reads Persian text but
    writes the four Persian letters as their Arabic neighbours, for example ك for گ.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

from ..base import Availability, OcrProvider, ScreenImage, TextBox
from ..registry import register_ocr

logger = logging.getLogger(__name__)

_PIXELS_PER_POINT = 2
_FRESH_S = 8.0  # A command must not outlive its answer for long, and it ends only after this.
_FRESH = "from android_ui_analyser.providers.ocr.apple_vision import read_for_parent; read_for_parent()"
# Languages without a Vision model of their own, and the one that reads the same script.
_SAME_SCRIPT = {"fa": "ar", "ur": "ar", "ps": "ar", "ckb": "ar"}


def wanted_languages(setting: Any) -> list[str]:
    """The configured languages; empty means find the language of each line."""
    names = setting.split(",") if isinstance(setting, str) else list(setting or ())
    names = [str(name).strip() for name in names if str(name).strip()]
    return [] if [name.casefold() for name in names] == ["auto"] else names


def match_languages(wanted: Sequence[str], supported: Sequence[str]) -> list[str]:
    """*wanted* as Vision spells them: ``ar`` finds ``ar-SA`` and ``fa`` reads as Arabic."""
    found: list[str] = []
    for name in wanted:
        tag = name.replace("_", "-").casefold()
        language = tag.partition("-")[0]
        base = _SAME_SCRIPT.get(language, language)
        exact = [one for one in supported if one.casefold() == tag]
        near = [one for one in supported if one.partition("-")[0].casefold() == base]
        for one in (exact or near)[:1]:
            if one not in found:
                found.append(one)
    return found


class VisionFailed(RuntimeError):
    """Vision gave an error, which says nothing about the words in the picture."""


def read_for_parent() -> None:
    """One picture from stdin, its words to stdout. The other end of ``_read_afresh``."""
    asked = json.loads(sys.stdin.buffer.readline())
    image = ScreenImage(sys.stdin.buffer.read(), logical_width=asked["logical_width"])
    boxes = AppleVisionOcrProvider(asked["settings"]).read_here(image)
    json.dump([[box.text, box.bounds, box.confidence] for box in boxes], sys.stdout)


@register_ocr("apple_vision")
class AppleVisionOcrProvider(OcrProvider):
    """macOS Vision framework OCR provider."""

    _loading: subprocess.Popen[bytes] | None = None

    def is_available(self) -> Availability:
        if sys.platform != "darwin":
            return Availability(False, "apple_vision requires macOS (sys.platform != 'darwin')")
        try:
            import Quartz  # noqa: F401 – pyobjc-framework-Quartz
            import Vision  # noqa: F401 – pyobjc-framework-Vision
        except ImportError as exc:
            return Availability(
                False,
                f"apple_vision requires pyobjc Vision/Quartz frameworks: {exc} "
                "(pip install android-ui-analyser[apple])",
            )
        return Availability(True, "apple_vision available")

    def recognize(self, image: ScreenImage) -> list[TextBox]:
        if not self.is_available().ok:
            return []
        try:
            return self.read_here(image)
        except VisionFailed as exc:
            # Vision that failed to load on a busy Mac stays broken in this process.
            logger.warning("%s; reading it in a new process", exc)
            return self._read_afresh(image)

    def _read_afresh(self, image: ScreenImage) -> list[TextBox]:
        asked = {"settings": dict(self.settings), "logical_width": image.logical_width}
        if self._loading is not None and self._loading.poll() is None:
            raise VisionFailed("Vision is still loading in a new process")
        try:
            child = subprocess.Popen(
                [sys.executable, "-P", "-c", _FRESH],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            said, trouble = child.communicate(
                json.dumps(asked, default=str).encode() + b"\n" + image.png_bytes, timeout=_FRESH_S
            )
        except subprocess.TimeoutExpired as exc:
            # The first load on a busy Mac can take over a minute. It goes on without us and ends by
            # itself, and the next read finds Vision loaded.
            self._loading = child
            raise VisionFailed("Vision failed here and is still loading in a new process") from exc
        except OSError as exc:
            raise VisionFailed(f"Vision failed here and in a new process: {exc}") from exc
        if child.returncode:
            last = trouble.decode(errors="replace").strip().splitlines()[-1:]
            raise VisionFailed(f"Vision failed here and in a new process: {' '.join(last)}")
        return [
            TextBox(text=text, bounds=(x1, y1, x2, y2), confidence=confidence)
            for text, (x1, y1, x2, y2), confidence in json.loads(said)
        ]

    def read_here(self, image: ScreenImage) -> list[TextBox]:
        """Read in this process, or raise :class:`VisionFailed`."""
        import Quartz
        import Vision
        from Foundation import NSDictionary

        original_w = image.width
        original_h = image.height
        working = image
        max_width = int(self.settings.get("max_width", 720) or 0)
        if max_width > 0 and image.logical_width:
            max_width = max(max_width, round(image.logical_width * _PIXELS_PER_POINT))
        if max_width > 0 and image.width > max_width:
            from PIL import Image

            height = max(1, round(image.height * max_width / image.width))
            resized = image.pil().resize((max_width, height), Image.Resampling.LANCZOS)
            working = ScreenImage.from_pil(resized)

        png_bytes = working.png_bytes
        ns_data = Quartz.CFDataCreate(None, png_bytes, len(png_bytes))
        # Vision may query an absent option. A bridged Python dict raises for that key.
        options = NSDictionary.dictionary()
        handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(ns_data, options)

        # Determine recognition level from settings
        level_str = self.settings.get("recognition_level", "accurate")
        if level_str == "accurate":
            level = Vision.VNRequestTextRecognitionLevelAccurate
        else:
            level = Vision.VNRequestTextRecognitionLevelFast

        req = Vision.VNRecognizeTextRequest.alloc().init()
        req.setRecognitionLevel_(level)
        self._set_languages(req)

        ok, error = handler.performRequests_error_([req], None)
        if not ok:
            # Not the same as a picture without words, so the chain must hear of it.
            raise VisionFailed(f"Vision could not read the picture: {error}")

        observations = req.results()
        if not observations:
            return []

        w = working.width
        h = working.height
        scale_x = original_w / w
        scale_y = original_h / h
        boxes: list[TextBox] = []
        for obs in observations:
            candidates = obs.topCandidates_(1)
            if not candidates:
                continue
            candidate = candidates[0]
            text = candidate.string()
            if not text:
                continue

            bbox = obs.boundingBox()
            origin = bbox.origin
            size = bbox.size

            # Vision uses normalised coords, bottom-left origin → convert to
            # pixel coords with top-left origin.
            x1 = round(origin.x * w * scale_x)
            y2 = round((1.0 - origin.y) * h * scale_y)
            x2 = round((origin.x + size.width) * w * scale_x)
            y1 = round((1.0 - origin.y - size.height) * h * scale_y)

            boxes.append(
                TextBox(
                    text=text,
                    bounds=(x1, y1, x2, y2),
                    confidence=float(obs.confidence()),
                )
            )

        return boxes

    def _set_languages(self, request: Any) -> None:
        """Vision reads English only until it is told otherwise."""
        wanted = wanted_languages(self.settings.get("languages", "auto"))
        if wanted:
            supported, _err = request.supportedRecognitionLanguagesAndReturnError_(None)
            chosen = match_languages(wanted, [str(name) for name in supported or ()])
            if chosen:
                request.setRecognitionLanguages_(chosen)
                return
            logger.warning(
                "apple_vision reads none of %s here; finding the language by itself",
                ", ".join(wanted),
            )
        if request.respondsToSelector_("setAutomaticallyDetectsLanguage:"):
            request.setAutomaticallyDetectsLanguage_(True)
