"""Work in a browser page that other windows cover.

A covered page takes no keys and no wheel, and gives far-away text no place. It does take what
Accessibility asks of one element: "show yourself" and "your value is now this". The page is told
of a new value the way it is told of typing.
"""

from __future__ import annotations

import time
from typing import Any

from .macos_ax import MacAccessError
from .macos_host import MacHost, until
from .macos_reader import WindowReader

_WORDS = frozenset({"AXStaticText", "AXLink", "AXButton", "AXHeading", "AXImage", "AXTextField"})
_TRIES = 12


def in_page(host: MacHost, element: Any) -> bool:
    """Whether an element belongs to a web page, and not to the browser around it."""
    for _ in range(60):
        if element is None:
            return False
        role = host.get(element, "AXRole")
        if role == "AXWebArea":
            return True
        if role in {"AXWindow", "AXApplication"}:
            return False
        element = host.get(element, "AXParent")
    return False


def set_value(host: MacHost, pid: int, field: Any, text: str) -> bool | None:
    """Give a field of a page its text. None when nothing changed, False when something else came."""

    def shown() -> str:
        box = host.box(field)
        if box is not None:
            host.touch(pid, (box[0] + box[2] / 2, box[1] + box[3] / 2))
        return str(host.get(field, "AXValue") or "")

    before = shown()
    if before == text:
        return True
    host.set(field, "AXValue", text)
    try:
        if until(lambda: shown() == text, 1.0):
            return True
        return None if shown() == before else False
    except MacAccessError:
        return False  # The page replaced the field meanwhile.


def scroll_page(host: MacHost, pid: int, window: Any, *, later: bool) -> bool | None:
    """Bring the next part of the page into view. False at its end, None when it did not react."""
    read = WindowReader(host).read(pid, window, every_row=True)
    at = next((i for i, node in enumerate(read.nodes) if node["ax_role"] == "AXWebArea"), None)
    if at is None:
        return None
    page, inside = read.nodes[at], []
    for node in read.nodes[at + 1 :]:
        if node["depth"] <= page["depth"]:
            break
        if node["ax_role"] in _WORDS:
            inside.append(read.refs[node["id"]])
    top = page["bounds"]["y"]
    height = page["bounds"]["height"]

    def place(element: Any) -> tuple[int, float] | None:
        """In view (0), above it (-1) or below it (1), and where. A far one is flat at the edge."""
        try:
            box = host.box(element)
        except MacAccessError:
            return None
        if box is None:
            return None
        if box[1] + box[3] <= top + 2:
            return -1, box[1]
        if box[1] >= top + height - 2:
            return 1, box[1]
        return (0, box[1]) if box[3] > 2 else None

    places = [place(element) for element in inside]
    seen = [i for i, found in enumerate(places) if found is not None and found[0] == 0]
    # Between long pictures or gaps nothing may be in view. Then what was passed tells the place.
    passed = [i for i, found in enumerate(places) if found is not None and found[0] != (1 if later else -1)]
    if later:
        rest = inside[passed[-1] + 1 :] if passed else inside
    else:
        rest = inside[: passed[0]][::-1] if passed else inside[::-1]
    if not rest:
        return False
    # The mark is what should travel to the far side of the view, but not all the way out.
    mark = inside[seen[-1] if later else seen[0]] if seen else None
    start = places[seen[-1] if later else seen[0]] if seen else None
    moved = False
    for element in rest[:_TRIES]:
        if host.perform(element, "AXScrollToVisible") != 0:
            continue
        time.sleep(0.05)
        host.touch(pid, host.pages[pid])  # a covered page has not reported the move yet
        if mark is None or start is None:
            now = place(element)
            if now is not None and now[0] == 0:
                return True
            continue
        now = place(mark)
        if now is None or now[0] != 0 or abs(now[1] - start[1]) >= 0.55 * height:
            return True
        moved = moved or abs(now[1] - start[1]) > 2
    return True if moved else None


__all__ = ["in_page", "scroll_page", "set_value"]
