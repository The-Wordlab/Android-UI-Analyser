"""Recognize an original document after a Chrome extension debugger detach."""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit

from .. import read_budget
from ..errors import JobCancelledError
from .web_bounded_reads import read

# The extension rejects raw CDP sessions. Read browser-provided values in
# Playwright's isolated world so page scripts cannot substitute their own
# navigation or performance objects. The current entry ID changes even on
# replaceState with an unchanged URL. Use the earliest history slot that
# Chromium says belongs to this live document. Its key survives replacement,
# and its time origin distinguishes a fresh document in the same slot.
# The carrier never enters the DOM. No marker in history or origin storage.
_ENGINE = """({
    query(root, mode) {
        const doc = root.ownerDocument || root;
        const win = doc.defaultView;
        if (mode === "selected") {
            if (win !== win.top || doc.visibilityState !== "visible") return null;
            const carrier = doc.createElement("span");
            carrier.setAttribute("data-window", [win.screenX, win.screenY,
                win.outerWidth, win.outerHeight].join(","));
            return carrier;
        }
        const entry = win.navigation?.entries().find(item => item.sameDocument);
        if (!entry?.key) return null;
        const carrier = doc.createElement("span");
        carrier.setAttribute("data-identity", entry.key + "_" + win.performance.timeOrigin);
        return carrier;
    },
    queryAll(root, mode) {
        const carrier = this.query(root, mode);
        return carrier ? [carrier] : [];
    }
})"""


# The debugger may detach *inside* ElementHandle.click, after the browser
# has dispatched the input. Observe only a trusted primary click on that
# control at the intended point. The new Playwright handle has a different
# isolated world, so ask the original listener with a one-use, random event.
# The event carries no data and never interferes with the actual click.
_CLICK = """({
    queryAll(root, mode) {
        const [action, nonce, x, y, lifetime] = mode.split("_");
        const doc = root.ownerDocument || root;
        const win = doc.defaultView;
        const type = "aua-" + nonce;
        if (action === "watch" && root.nodeType === 1 && win === win.top) {
            const acknowledge = event => event.preventDefault();
            const box = root.getBoundingClientRect();
            const left = box.left + (root.clientLeft || 0) + Number(x);
            const top = box.top + (root.clientTop || 0) + Number(y);
            const observe = event => {
                if (event.isTrusted && event.button === 0 && event.detail > 0 &&
                    Math.abs(event.clientX - left) <= 2 && Math.abs(event.clientY - top) <= 2 &&
                    event.composedPath().includes(root))
                    win.addEventListener(type, acknowledge, {once: true});
            };
            win.addEventListener("click", observe, {capture: true, passive: true, once: true});
            win.setTimeout(() => {
                win.removeEventListener("click", observe, true);
                win.removeEventListener(type, acknowledge);
            }, Number(lifetime));
        }
        if (action === "saw" && !win.dispatchEvent(new win.Event(type, {cancelable: true})))
            return [doc.documentElement];
        return [];
    }
})"""


def register_extension_readers(playwright: Any) -> None:
    playwright.selectors.register("auaDocument", script=_ENGINE, content_script=True)
    playwright.selectors.register("auaClick", script=_CLICK, content_script=True)


@contextmanager
def _bounded_probe(seconds: float) -> Iterator[read_budget.ReadBudget]:
    parent = read_budget.current()
    if parent is not None:
        seconds = min(seconds, parent.remaining())
    budget = read_budget.ReadBudget(time.monotonic() + seconds, time.monotonic)
    if parent is not None:
        budget.cancelled = parent.cancelled
    with read_budget.activate(budget):
        try:
            yield budget
        except JobCancelledError:
            raise
        except Exception:
            # A missing API, destroyed context or local timeout disables recovery.
            # A caller's own cancellation/deadline must still propagate.
            pass
        finally:
            if parent is not None:
                parent.check()


def document_identity(page: Any) -> str | None:
    if not page.url.startswith(("http://", "https://")):
        return None
    with _bounded_probe(0.3) as budget:
        # Return the value directly from the isolated selector. Adopting a
        # detached carrier into the main world, then reading and disposing
        # it costs three round trips while the renderer is starting up.
        value = read(
            page.locator("auaDocument=identity"), "get_attribute", "data-identity",
            timeout=max(1, int(budget.remaining() * 1000)),
        )
        if isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9-]{36}_[0-9]+(?:\.[0-9]+)?", value):
            return value
    return None


def selected_window(page: Any) -> tuple[int, int, int, int] | None:
    """Verify the selected tab without requiring the whole app to own keyboard focus."""
    with _bounded_probe(0.12):
        carrier = read(page, "query_selector", "auaDocument=selected")
        if carrier is not None:
            try:
                x, y, width, height = map(int, read(carrier, "get_attribute", "data-window").split(","))
                if width > 0 and height > 0:
                    return x, y, width, height
            finally:
                read(carrier, "dispose")
    return None


def watch_click(target: Any, position: dict[str, float], timeout_ms: int) -> str | None:
    nonce = secrets.token_hex(16)
    x, y = float(position["x"]), float(position["y"])
    lifetime = min(timeout_ms, 5000) + 1000
    with _bounded_probe(0.2):
        read(target, "query_selector", f"auaClick=watch_{nonce}_{x}_{y}_{lifetime}")
        return nonce
    return None


def received_click(page: Any, nonce: str) -> bool:
    with _bounded_probe(0.2):
        return bool(read(page.locator("auaClick=saw_" + nonce), "count") == 1)
    return False


def reannounced_page(context: Any, url: str, identity: str, timeout_ms: int) -> Any:
    # Chrome sometimes reports target_closed for a surviving tab. The
    # extension waits 150 ms, then announces a *new* Playwright Page.
    # Allow one brief wait on this connection only. Never open a tab.
    with _bounded_probe(min(1.2, timeout_ms / 1000)) as budget:
        if not context.pages:
            context.wait_for_event("page", timeout=budget.remaining() * 1000)
        pages = context.pages
        if len(pages) != 1:
            return None
        page = pages[0]
        # A same-document route change can finish while the debugger is away.
        # Origin is a filter, never the proof. Only the original document
        # with no opener, other candidate or intervening redirect qualifies.
        candidate = page.url
        if (page.is_closed() or urlsplit(candidate)[:2] != urlsplit(url)[:2]
                or read(page, "opener") is not None):
            return None
        if (document_identity(page) == identity and not page.is_closed()
                and context.pages == [page] and page.url == candidate):
            return page
    return None
