"""Controls a Mac app keeps in its accessibility tree but does not draw.

Some apps leave a folded panel in the tree at its old place, on top of what is really there. A
chat app, for example, can list an "End call" button over the chat's own header while no call
is running. macOS does not say which of the two is drawn, so the window picture decides.

Pure: nodes and a picture in, the nodes that are really there out. A control is left out only
when three things hold: it lies across another control in a way no layout does, it has a
caption, and that caption is not in the picture. Anything less certain stays.
"""

from __future__ import annotations

import io
import logging
import queue
import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any

from .geometry import DisplayGeometry
from .macos_tree import SCROLL_ROLES, native_rect

if TYPE_CHECKING:
    from PIL import Image

logger = logging.getLogger(__name__)

Rect = tuple[float, float, float, float]
#: Reads the text in one small picture, or returns None when nothing can read it.
CaptionReader = Callable[["Image.Image"], str | None]

_INPUT_ROLES = frozenset({"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"})
_EDGE = 3.0  # points two frames may differ by and still count as nested
_CROSSING = 0.5  # share of the smaller control another one must cover to conflict with it
_MAX_CAPTION = 40
_MAX_CAPTION_HEIGHT = 40.0
_INK = 14  # brightness steps away from the background that count as drawn
_SAME_TEXT = 0.6


class BoundedReader:
    """A caption reader that can never hold up a window read.

    macOS text recognition can stall for minutes while it loads a model, and it cannot be
    cancelled. A reading that takes too long counts as "cannot tell", and the recogniser is not
    asked again. A caption that was read once is remembered by its pixels.
    """

    def __init__(self, read: Callable[[Image.Image], str], *, timeout_s: float = 1.5) -> None:
        self._read = read
        self._timeout_s = timeout_s
        self._stalled = False
        self._known: OrderedDict[tuple[tuple[int, int], bytes], str] = OrderedDict()

    def __call__(self, picture: Image.Image) -> str | None:
        key = (picture.size, picture.tobytes())
        if key in self._known:
            return self._known[key]
        if self._stalled:
            return None
        answers: queue.Queue[str | None] = queue.Queue(1)

        def work() -> None:
            try:
                answers.put(self._read(picture))
            except Exception as exc:  # noqa: BLE001 - no reading is an answer, not a failure
                logger.info("could not read a caption: %s", exc)
                answers.put(None)

        threading.Thread(target=work, name="aua-mac-caption", daemon=True).start()
        try:
            text = answers.get(timeout=self._timeout_s)
        except queue.Empty:
            logger.warning("text recognition stalled; judging hidden controls by pixels alone")
            self._stalled = True
            return None
        if text is not None:
            self._known[key] = text
            if len(self._known) > 64:
                self._known.popitem(last=False)
        return text


def _inside(inner: Rect, outer: Rect) -> bool:
    return (
        inner[0] >= outer[0] - _EDGE
        and inner[1] >= outer[1] - _EDGE
        and inner[2] <= outer[2] + _EDGE
        and inner[3] <= outer[3] + _EDGE
    )


def _area(rect: Rect) -> float:
    return (rect[2] - rect[0]) * (rect[3] - rect[1])


def _overlap(a: Rect, b: Rect) -> float:
    width = min(a[2], b[2]) - max(a[0], b[0])
    height = min(a[3], b[3]) - max(a[1], b[1])
    return width * height if width > 0 and height > 0 else 0.0


def _cross(a: Rect, b: Rect) -> bool:
    """Two controls that cover each other without one holding the other."""
    if _inside(a, b) or _inside(b, a):
        return False
    return _overlap(a, b) >= _CROSSING * min(_area(a), _area(b))


def _caption(node: dict[str, Any], rect: Rect) -> str | None:
    if node.get("ax_role") != "AXStaticText" or rect[3] - rect[1] > _MAX_CAPTION_HEIGHT:
        return None
    text = str(node.get("label") or node.get("value") or "").strip()
    return text if 2 <= len(text) <= _MAX_CAPTION else None


def _letters(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def _drawn(
    caption: str,
    rect: Rect,
    picture: Image.Image,
    geometry: DisplayGeometry,
    read: CaptionReader | None,
) -> bool | None:
    """Is this caption in the picture? None when the pixels cannot tell."""
    left, top, right, bottom = geometry.bounds_to_canonical(rect)
    left, top = max(0, left), max(0, top)
    right, bottom = min(picture.width, right), min(picture.height, bottom)
    width, height = right - left, bottom - top
    if width < 4 or height < 4:
        return None
    grey = picture.crop((left, top, right, bottom)).convert("L")
    pixels = grey.tobytes()
    background = max(range(256), key=grey.histogram().__getitem__)
    inked = [
        x
        for x in range(width)
        if any(abs(pixels[y * width + x] - background) > _INK for y in range(height))
    ]
    if len(inked) < max(2, width // 10):
        return False
    # Letters of one caption never leave a hole as wide as the line is tall. Two unrelated
    # icons that happen to stand in its place do.
    if max(b - a for a, b in zip(inked, inked[1:], strict=False)) > height:
        return False
    margin = max(4, height // 3)
    around = picture.crop(
        (
            max(0, left - margin),
            max(0, top - margin),
            min(picture.width, right + margin),
            min(picture.height, bottom + margin),
        )
    )
    seen = _letters(read(around) or "") if read is not None else ""
    wanted = _letters(caption)
    if not seen or not wanted:
        return None
    if wanted in seen:
        return True
    return SequenceMatcher(None, wanted, seen).ratio() >= _SAME_TEXT


def _panel(node: dict[str, Any]) -> str | None:
    """The part of a class-path identifier that names the panel a control belongs to."""
    path = str(node.get("identifier") or "").rpartition(".")[0]
    return path if path.count(".") >= 2 else None


def overlapping(nodes: Sequence[dict[str, Any]]) -> set[int]:
    """Controls that lie across another one. Only these need a picture."""
    controls = [
        (index, rect)
        for index, node in enumerate(nodes)
        if (rect := native_rect(node)) is not None
        and node.get("is_actionable")
        and node.get("ax_role") not in SCROLL_ROLES | _INPUT_ROLES
    ]
    return {
        index
        for index, rect in controls
        if any(other != index and _cross(rect, box) for other, box in controls)
    }


def drawn_nodes(
    nodes: Sequence[dict[str, Any]],
    png: bytes,
    geometry: DisplayGeometry,
    read: CaptionReader | None = None,
) -> list[dict[str, Any]]:
    """*nodes* without the controls, and their panel, that the picture shows are not drawn."""
    rects = [native_rect(node) for node in nodes]
    crossing = overlapping(nodes)
    if not crossing or not png:
        return list(nodes)

    from PIL import Image

    with Image.open(io.BytesIO(png)) as source:
        picture = source.convert("RGB")
    verdicts: dict[int, bool | None] = {}

    def drawn(index: int) -> bool | None:
        rect = rects[index]
        caption = _caption(nodes[index], rect) if rect is not None else None
        if rect is None or caption is None:
            return None
        if index not in verdicts:
            verdicts[index] = _drawn(caption, rect, picture, geometry, read)
        return verdicts[index]

    hidden: set[int] = set()
    for index in sorted(crossing):
        frame = rects[index]
        assert frame is not None
        captions = [
            other
            for other, rect in enumerate(rects)
            if other != index
            and rect is not None
            and _inside(rect, frame)
            and _caption(nodes[other], rect) is not None
        ]
        if not captions or any(drawn(other) is not False for other in captions):
            continue
        members = {index, *captions}
        panel = _panel(nodes[index])
        if panel is not None:
            # The rest of the same panel, on the same line: rows that repeat it lie elsewhere.
            members |= {
                other
                for other, rect in enumerate(rects)
                if rect is not None
                and _panel(nodes[other]) == panel
                and min(rect[3], frame[3]) - max(rect[1], frame[1])
                >= 0.8 * min(rect[3] - rect[1], frame[3] - frame[1])
            }
        if any(drawn(other) for other in members):
            continue
        hidden |= members
    return [node for index, node in enumerate(nodes) if index not in hidden]


__all__ = ["BoundedReader", "CaptionReader", "drawn_nodes", "overlapping"]
