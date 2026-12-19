"""Small visual hints for the agent already reading an observation.

The renderer has no device, file path, model client or action capability. It can only
use a frame already analysed during this call and handles actually shown to the caller.
"""

from __future__ import annotations

from typing import Any

from PIL import Image, ImageDraw, ImageOps

from .icon_names import is_blank, unnamed_controls
from .identity import base_stable_key, pixel_stable_key
from .providers.base import ScreenImage
from .schema import AnalyzeResult

MAX_TILES = 8
_WIDTH, _HEIGHT = 92, 104


def render_icon_sheet(
    frame: AnalyzeResult,
    image: ScreenImage,
    payload: dict[str, Any],
    *,
    fingerprint: str | None,
) -> tuple[bytes, list[dict[str, Any]]] | None:
    """Map numbered tiles to fresh handles. Missing or conflicting evidence means no sheet."""
    if (
        not fingerprint
        or fingerprint != frame.meta.fingerprint
        or frame.meta.stale_risk
        or frame.meta.arrival_state
        or payload.get("ok") is False
        or payload.get("stale_risk")
        or (frame.screen.width, frame.screen.height) != (image.width, image.height)
    ):
        return None
    observation = payload.get("observation", payload)
    if not isinstance(observation, dict):
        return None
    contract = (
        payload.get("observation_contract")
        or (observation.get("meta") or {}).get("observation_contract")
        or {}
    )
    if (
        contract.get("evidence_fresh") is False
        or contract.get("reusable") is False
        or contract.get("readiness") in ("unconfirmed", "unmet")
        or contract.get("fingerprint") not in (None, fingerprint)
    ):
        return None
    # Keep the agent's order after projection. A compact response can omit controls.
    candidates = {
        el.handle: el
        for el in unnamed_controls(frame.elements, min_side=12, max_side=160)
        if el.handle and el.id_reusable is not False
    }
    crops: list[Image.Image] = []
    tiles: list[dict[str, Any]] = []
    for row in observation.get("elements") or []:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        el = candidates.pop(row["id"], None)
        if el is None or row.get("id_reusable") is False:
            continue
        left, top, right, bottom = el.bounds
        if left < 0 or top < 0 or right > image.width or bottom > image.height:
            continue
        if row.get("bounds") and tuple(row["bounds"]) != el.bounds:
            continue
        # A matching hierarchy can hide different pixels. Require the exact visual
        # fingerprint AuA assigned when it gave this particular control its handle.
        key = pixel_stable_key(el, image)
        if not key or key != base_stable_key(el.stable_key):
            continue
        crop = image.pil().crop(el.bounds)
        if is_blank(crop):
            continue
        crops.append(ImageOps.contain(crop.convert("RGB"), (80, 80), Image.Resampling.LANCZOS))
        tiles.append({"tile": len(crops), "id": el.handle})
        if len(tiles) == MAX_TILES:
            break
    if not crops:
        return None
    cols = min(4, len(crops))
    rows = (len(crops) + cols - 1) // cols
    sheet = Image.new("RGB", (_WIDTH * cols, _HEIGHT * rows), "#f1f5f9")
    draw = ImageDraw.Draw(sheet)
    for index, crop in enumerate(crops):
        x, y = (index % cols) * _WIDTH, (index // cols) * _HEIGHT
        sheet.paste(crop, (x + (_WIDTH - crop.width) // 2, y + (88 - crop.height) // 2))
        draw.text((x + _WIDTH // 2 - 3, y + 88), str(index + 1), fill="#0f172a")
    return ScreenImage.from_pil(sheet).png_bytes, tiles
