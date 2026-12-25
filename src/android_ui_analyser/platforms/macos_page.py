"""Work in a browser page that other windows cover.

A covered page takes no keys and no wheel, and gives far-away text no place. It does take what
Accessibility asks of one element: "show yourself" and "your value is now this". The page is told
of a new value the way it is told of typing.
"""

from __future__ import annotations

import itertools
import time
from collections import Counter
from typing import Any

from ..errors import InterruptedInputError
from .macos_ax import MacAccessError
from .macos_host import MacHost, until
from .macos_reader import WindowRead, WindowReader, single

_WORDS = frozenset({"AXStaticText", "AXLink", "AXButton", "AXHeading", "AXImage", "AXTextField"})
_TRIES = 12
_STEPS = 1000  # a slider with more stops than this is not walked to its end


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


def _number(host: MacHost, pid: int, control: Any) -> float | None:
    """Where a slider or number box of a page stands now, after the page caught up."""
    box = host.box(control)
    if box is not None:
        host.touch(pid, (box[0] + box[2] / 2, box[1] + box[3] / 2))
    try:
        return float(host.get(control, "AXValue"))
    except (TypeError, ValueError):
        return None  # An empty number box.


def same_number(shown: float | None, wanted: float) -> bool:
    """A browser reports 149.99 as 149.99000549316406."""
    return shown is not None and (abs(shown - wanted) < 1e-6 or shown == single(wanted))


def set_number(host: MacHost, pid: int, control: Any, value: float) -> float | None:
    """Bring a control of a page to a number, and say where it stands afterwards.

    A covered slider ignores a new value and still takes single steps. A number box takes its
    value as text only: given as a number it empties itself.
    """

    def stands() -> float | None:
        return _number(host, pid, control)

    def there(now: float | None) -> bool:
        return same_number(now, value)

    def left_from(before: float) -> bool:
        return until(lambda: stands() != before, 0.6)

    def reached(goal: float, near: float, steps: int) -> bool:
        return until(lambda: abs((stands() or 0.0) - goal) < near, 1.0 + steps / 100)

    now, box = stands(), host.get(control, "AXRole") == "AXIncrementor"
    if there(now) and (not box or now == value):
        return now
    if box:  # Written even when it looks the same: 123456788 and 123456789 are reported alike.
        host.set(control, "AXValue", str(int(value)) if value.is_integer() else repr(value))
        if until(lambda: there(stands()), 1.0):
            return stands()
        if stands() != now or now is None:
            return stands()
    left = _STEPS
    while now is not None and not there(now) and left > 0:
        before, action = now, "AXIncrement" if value > now else "AXDecrement"
        if host.perform(control, action) != 0 or not left_from(before):
            return stands()
        now, left = stands(), left - 1
        if now is None:
            return None
        size = abs(now - before)
        if abs(value - now) <= size / 2 or (value > before) != (value > now):
            return now  # The nearest stop this control has.
        steps = min(int(abs(value - now) / size + 1e-6), left)
        goal = now + (steps * size if value > now else -steps * size)
        for _ in range(steps):
            host.perform(control, action)
        left -= steps
        if not reached(goal, size / 2, steps):
            # More steps on top of those still on their way would go past the number.
            raise InterruptedInputError(
                f"The slider was moved, but does not stand where it should yet. It shows {stands()}.",
                hint="Look at it again before you set it another time.",
            )
        now = stands()
    return now


class _Page:
    """The words and controls of a page in reading order, and where each one stands."""

    def __init__(self, host: MacHost, pid: int, read: WindowRead, at: int) -> None:
        self._host, self._pid = host, pid
        page = read.nodes[at]
        self._top = page["bounds"]["y"]
        self.height = page["bounds"]["height"]
        inside = itertools.takewhile(lambda node: node["depth"] > page["depth"], read.nodes[at + 1 :])
        self.nodes = [node for node in inside if node["ax_role"] in _WORDS]
        self.elements = [read.refs[node["id"]] for node in self.nodes]
        self.marks: dict[int, float] = {}

    @classmethod
    def read(cls, host: MacHost, pid: int, window: Any) -> _Page | None:
        read = WindowReader(host).read(pid, window, every_row=True)
        at = next((i for i, node in enumerate(read.nodes) if node["ax_role"] == "AXWebArea"), None)
        return None if at is None else cls(host, pid, read, at)

    def place(self, element: Any) -> tuple[int, float] | None:
        """In view (0), above it (-1) or below it (1), and where. A far one is flat at the edge."""
        try:
            box = self._host.box(element)
        except MacAccessError:
            return None
        return self._stands(box)

    def _stands(self, box: tuple[float, ...] | None) -> tuple[int, float] | None:
        if box is None or not any(box):
            return None  # Chromium gives no place to parts it has not shown yet, or no longer shows.
        if box[1] + box[3] <= self._top + 2:
            return -1, box[1]
        if box[1] >= self._top + self.height - 2:
            return 1, box[1]
        return (0, box[1]) if box[3] > 2 else None

    def show(self, element: Any) -> bool:
        """Ask an element to come into view. False when it refused."""
        if self._host.perform(element, "AXScrollToVisible") != 0:
            return False
        time.sleep(0.05)
        self._host.touch(self._pid, self._host.pages[self._pid])  # a covered page has not reported it yet
        return True

    def places(self) -> list[tuple[int, float] | None]:
        """Where every part stood when the page was read."""
        boxes = (node["bounds"] for node in self.nodes)
        return [self._stands((box["x"], box["y"], box["width"], box["height"])) for box in boxes]

    @staticmethod
    def ahead(places: list[tuple[int, float] | None], *, later: bool) -> list[int]:
        """The parts still to come, nearest first. Those further down can have no place yet."""
        if not later:
            return [i for i, found in enumerate(places) if found is not None and found[0] == -1][::-1]
        last = max((i for i, found in enumerate(places) if found is not None and found[0] != 1), default=-1)
        return [
            i for i, found in enumerate(places)
            if (found is None and i > last) or (found is not None and found[0] == 1)
        ]

    def mark(self, places: list[tuple[int, float] | None]) -> None:
        """Remember where some of the parts in view stand, to measure the next move."""
        seen = [i for i, found in enumerate(places) if found is not None and found[0] == 0]
        self.marks = {i: found[1] for i in seen[:: max(1, len(seen) // 8)] if (found := places[i]) is not None}

    def travelled(self) -> float:
        """How far the page moved. Headers and side bars that stay in place do not count."""
        now = {i: self.place(self.elements[i]) for i in self.marks}
        lost = sum(found is None for found in now.values())
        if lost > len(now) / 3:
            return self.height  # Out of view far enough to have lost their place.
        return max((abs(found[1] - self.marks[i]) for i, found in now.items() if found is not None), default=0.0)

    def in_view(self, element: Any) -> bool:
        found = self.place(element)
        return found is not None and found[0] == 0


def _show_words(page: _Page, words: str, *, exact: bool, ignore_case: bool) -> bool:
    def plain(text: Any) -> str:
        said = " ".join(str(text or "").split())
        return said.casefold() if ignore_case else said

    wanted, ranked = plain(words), []
    for index, node in enumerate(page.nodes):
        said = [plain(node[key]) for key in ("label", "value", "description")]
        if wanted in said:
            ranked.append((0 if node["ax_role"] == "AXHeading" else 1, index))
        elif not exact and any(wanted in text for text in said):
            ranked.append((2, index))
    for _, index in sorted(ranked)[:_TRIES]:
        element = page.elements[index]
        if page.show(element) and page.in_view(element):
            return True
    return False


def reveal(
    host: MacHost, pid: int, window: Any, words: str, *, exact: bool, ignore_case: bool, later: bool = True,
    seconds: float = 20.0,
) -> bool | None:
    """Bring the part of a page that says ``words`` into view, however far away it is.

    A page can load more once its end is reached, so the search goes on from there. False when
    the page ended without these words, None when this page cannot be searched this way.
    """
    end, moved = time.monotonic() + seconds, False
    first: Counter[str] | None = None
    while (page := _Page.read(host, pid, window)) is not None:
        if _show_words(page, words, exact=exact, ignore_case=ignore_case):
            return True
        said = Counter(str(node["label"] or node["value"] or "") for node in page.nodes)
        first = said if first is None else first
        kept = sum((first & said).values()) >= 0.8 * sum(first.values())
        if not kept or time.monotonic() > end:
            # Only the rows near the view exist, or there is always more. A jump skips what lies
            # between, so go back to where the steps of the caller pass all of it.
            for _ in range(_TRIES if moved else 0):
                if not _to_end(page, later=not later):
                    break
                time.sleep(0.1)
                back = _Page.read(host, pid, window)
                if back is None:
                    break
                page = back
            return None
        if not _to_end(page, later=later):
            break
        moved = True
        time.sleep(0.25)
    return False if moved else None


def _to_end(page: _Page, *, later: bool) -> bool:
    places = page.places()
    page.mark(places)
    for index in page.ahead(places, later=later)[::-1][:_TRIES]:
        element = page.elements[index]
        # Pages begin and end with parts nobody sees, so the move counts, not what came into view.
        if page.show(element) and (page.travelled() > 2 or (not page.marks and page.in_view(element))):
            return True
    return False


def reveal_end(host: MacHost, pid: int, window: Any, *, later: bool) -> bool:
    """Jump to the last or the first words of a page. False when nothing is left on that side."""
    page = _Page.read(host, pid, window)
    return page is not None and _to_end(page, later=later)


def scroll_page(host: MacHost, pid: int, window: Any, *, later: bool) -> bool | None:
    """Bring the next part of the page into view. False at its end, None when it did not react."""
    page = _Page.read(host, pid, window)
    if page is None:
        return None
    side, places = 1 if later else -1, page.places()
    seen = [i for i, found in enumerate(places) if found is not None and found[0] == 0]
    rest = page.ahead(places, later=later)
    if not rest:
        return False
    page.mark(places)
    moved = shown = False
    # About half as many parts as are in view now, so that one step shows about one new page.
    stride = max(1, _run(seen, rest[0], later) // 2)
    for index in rest[stride - 1 :: stride][:_TRIES] or rest[-1:]:
        if not page.show(page.elements[index]):
            continue
        shown = True
        if not page.marks:
            if page.in_view(page.elements[index]):
                return True
            continue
        way = page.travelled()
        moved = moved or way > 2
        if way >= 0.55 * page.height:
            first = page.place(page.elements[rest[0]])
            if first is not None and first[0] == -side:
                page.show(page.elements[rest[0]])  # too far: what comes next must be in view
            return True
    if moved or not shown:
        return True if moved else None
    # The nearest parts did not move it. They can be hidden ones, so ask some all the way to the end.
    for index in rest[:: max(1, len(rest) // _TRIES)]:
        if page.show(page.elements[index]) and page.travelled() > 2:
            return True
    return False


def _run(seen: list[int], edge: int, later: bool) -> int:
    """How many parts in view follow one another right up to the edge."""
    known, count = set(seen), 0
    at = edge - 1 if later else edge + 1
    while at in known:
        count, at = count + 1, at - 1 if later else at + 1
    return count


__all__ = ["in_page", "reveal", "reveal_end", "scroll_page", "set_value"]
