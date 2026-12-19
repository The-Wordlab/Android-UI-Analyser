"""Recognize an original document after a Chrome extension debugger detach."""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from .. import read_budget
from ..errors import JobCancelledError
from .web_bounded_reads import read

# The extension rejects raw CDP sessions. Read browser-provided values in
# Playwright's isolated world so page scripts cannot substitute their own
# navigation or performance objects. The carrier is never inserted into the
# document. No marker in the DOM, history, window.name or origin storage.
_ENGINE = """({
    query(root) {
        const doc = root.ownerDocument || root;
        const win = doc.defaultView;
        const entry = win.navigation?.currentEntry;
        if (!entry?.id) return null;
        const carrier = doc.createElement("span");
        carrier.setAttribute("data-identity", entry.id + "_" + win.performance.timeOrigin);
        return carrier;
    },
    queryAll(root) {
        const carrier = this.query(root);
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
    with _bounded_probe(0.3):
        handle = read(page, "query_selector", "auaDocument=identity")
        if handle is None:
            return None
        try:
            value = read(handle, "get_attribute", "data-identity")
        finally:
            read(handle, "dispose")
        if isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9-]{36}_[0-9]+(?:\.[0-9]+)?", value):
            return value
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
    with _bounded_probe(min(0.7, timeout_ms / 1000)) as budget:
        if not context.pages:
            context.wait_for_event("page", timeout=budget.remaining() * 1000)
        pages = context.pages
        if len(pages) != 1:
            return None
        page = pages[0]
        if page.is_closed() or page.url != url or read(page, "opener") is not None:
            return None
        if (document_identity(page) == identity and not page.is_closed()
                and context.pages == [page] and page.url == url):
            return page
    return None
