"""Join the rows of one list, read page by page, into one list without repeats.

Pure. Each page overlaps the one before it. Rows are matched by order and text, so two rows that
say the same thing both stay, and a row whose text changed while reading is kept once, as last
seen. When two pages share nothing, rows may be missing between them and the break is counted.
"""

from __future__ import annotations

from collections.abc import Sequence
from difflib import SequenceMatcher
from typing import Any

from .platforms.runtime import ListRow


class RowCollector:
    def __init__(self) -> None:
        self.rows: list[ListRow] = []
        self.breaks = 0

    def add(self, page: Sequence[ListRow], *, earlier: bool) -> int:
        """Add one page. ``earlier`` says it was reached by going back. Returns the new rows."""
        if not self.rows or not page:
            self.rows = self.rows or list(page)
            return len(page) if self.rows else 0
        known, new = [row.key for row in self.rows], [row.key for row in page]
        blocks = [
            block
            for block in SequenceMatcher(None, known, new, autojunk=False).get_matching_blocks()
            if block.size
        ]
        if not blocks:
            self.breaks += 1
            self.rows = [*page, *self.rows] if earlier else [*self.rows, *page]
            return len(page)
        before = len(self.rows)
        joined: list[ListRow] = []
        # Outside the shared rows one side has more to say: the page in the direction of travel,
        # and what was already collected in the other.
        head_old, head_new = self.rows[: blocks[0].a], list(page[: blocks[0].b])
        joined += head_new if earlier or not head_old else head_old
        old_at, new_at = blocks[0].a, blocks[0].b
        for block in blocks:
            # Between two shared rows this page is the later account of the same place.
            joined += page[new_at : block.b] or self.rows[old_at : block.a]
            joined += page[block.b : block.b + block.size]
            old_at, new_at = block.a + block.size, block.b + block.size
        tail_old, tail_new = self.rows[old_at:], list(page[new_at:])
        joined += tail_new if not earlier or not tail_old else tail_old
        self.rows = joined
        return max(0, len(joined) - before)


def published_row(row: ListRow) -> dict[str, Any]:
    """The parts the app names, or the row's whole text when it names none."""
    return dict(row.fields) if row.fields else {"text": row.text}


__all__ = ["RowCollector", "published_row"]
