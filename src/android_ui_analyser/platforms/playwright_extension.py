"""Drive an AUA tab in the user's own Chrome through Microsoft's Playwright Extension."""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from .. import DISPLAY_NAME, read_budget
from ..errors import DeviceError, ScreenNotDrawnError, TargetChangedBeforeInput, TargetClosedError
from ..schema import Element
from .macos_tools import macos_fallback_hint, remote_host
from .web_bounded_reads import read, require_cancellable_driver
from .web_cdp import CdpConnection
from .web_extension_document import (
    document_identity,
    reannounced_page,
    received_click,
    register_extension_readers,
    selected_window,
    watch_click,
)
from .web_mac_access import ChromeAccess
from .web_mac_fallback import ChromeFallback
from .web_tools import _NAVIGATION_STATE, UnconfirmedClick, WebLaunchOptions

ATTACHED_TARGET_ID = "existing-chrome"
EXTENSION_ID = "mmlmfjhmonkocbjadbfplnigmagldckm"
INSTALL_URL = f"https://chromewebstore.google.com/detail/playwright-extension/{EXTENSION_ID}"
TOKEN_ENV = "PLAYWRIGHT_MCP_EXTENSION_TOKEN"
_CLOSE_ON_DISCONNECT = "x-playwright-extension-close-tabs-on-disconnect"
INSTALL_HINT = f"Install Microsoft's Playwright Extension in your Chrome profile: {INSTALL_URL}."
# The CLI gives a daemon call 60 s; a longer wait would end as daemon_outcome_unknown.
_MAX_ATTACH_MS = 45_000
_T = TypeVar("_T")
_LATE_READ = ContextVar("aua_extension_late_read", default=False)

# Chrome can animate its debugger notice into place just after attaching. Let
# that resize finish on our blank tab, before any site paints or measures it.
# Observe layout only. Never set browser zoom, viewport or emulation options.
_STABLE_BLANK = """
() => new Promise(resolve => {
    const size = () => [innerWidth, innerHeight, devicePixelRatio].join('/');
    const start = performance.now();
    let last = size(), changed = start;
    function sample() {
        const now = performance.now(), current = size();
        if (current !== last) {
            last = current;
            changed = now;
        }
        if (document.hidden || location.href !== 'about:blank' || now - start >= 250 ||
            (now - start >= 90 && now - changed >= 50)) {
            resolve(true);
        } else {
            requestAnimationFrame(sample);
        }
    }
    sample();
})
"""


def _settle_blank_tab(page: Any) -> None:
    # The driver deadline also bounds a suspended animation clock.
    try:
        page.wait_for_function(_STABLE_BLANK, timeout=300).dispose()
    except Exception as exc:
        from playwright.sync_api import TimeoutError as DriverTimeout

        if not isinstance(exc, DriverTimeout):
            raise


# A Chrome that a terminal process starts cannot read its own profile on macOS; one that
# Launch Services starts can. Playwright passes Chrome flags first and the connect page last.
_MAC_LAUNCHER = """#!/bin/sh
background=""
chrome_background=""
profile=""
for arg in "$@"; do
  case "$arg" in
    --open-in-background) background="-g"; chrome_background="--open-in-background" ;;
    --profile-directory=*) profile="$arg" ;;
  esac
  page="$arg"
done
exec /usr/bin/open $background -n -a "Google Chrome" --args "$profile" $chrome_background "$page"
"""


def open_install_page() -> bool:
    if sys.platform != "darwin":
        return False
    opened = subprocess.run(["/usr/bin/open", "-a", "Google Chrome", INSTALL_URL], check=False)
    return opened.returncode == 0


def _mac_launcher() -> Path:
    data_home = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    path = data_home / "android-ui-analyser" / "open-chrome"
    if not path.is_file() or path.read_text(encoding="utf-8") != _MAC_LAUNCHER:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_MAC_LAUNCHER, encoding="utf-8")
    path.chmod(0o755)
    return path


def extension_endpoint(profile: str) -> str:
    endpoint = f"extension://chrome/{quote(profile)}"
    if sys.platform == "darwin":
        endpoint += "?executablePath=" + quote(str(_mac_launcher()), safe="")
    return endpoint


def extension_headers() -> dict[str, str]:
    headers = {
        "x-playwright-extension-client-name": DISPLAY_NAME,
        "x-playwright-extension-background": "true",
    }
    token = os.environ.get(TOKEN_ENV)
    if token:
        headers["x-playwright-extension-token"] = token
        # A token opens a fresh blank tab. Let the extension reclaim it even if the
        # transport dies. Disable groups here: dragging another tab into a client
        # group would transfer that tab to the client and enroll it in cleanup.
        headers["x-playwright-extension-tab-group"] = "false"
        headers[_CLOSE_ON_DISCONNECT] = "true"
    else:
        # The manual picker can include user tabs. Never bulk-close its selection.
        headers["x-playwright-extension-tab-group-title"] = DISPLAY_NAME
    return headers


@dataclass(frozen=True)
class PlaywrightExtensionOptions:
    profile: str
    url: str
    attach_timeout_ms: int = 30_000
    action_timeout_ms: int = 5_000
    click_timeout_ms: int = 1_800
    # None uses existing local permission. True requires it, False opts out.
    desktop_fallback: bool | None = None


def _chrome_fallback(requested: bool | None) -> ChromeFallback | None:
    if requested is False:
        return None
    if requested is None and (sys.platform != "darwin" or remote_host()):
        return None
    try:
        return ChromeFallback(ChromeAccess())
    except DeviceError as exc:
        if requested is True or exc.code not in {"web_desktop_missing", "web_desktop_permission"}:
            raise
        # A browser session must work without Accessibility. Never prompt for it.
        return None


_NAVIGATION_CONTROL = """el => {
    const item = el.closest('a[href], [role=link], [role=tab], [role=menuitem], nav, [role=navigation]');
    if (!item || el.closest('form, dialog, [aria-modal=true], [download], [aria-haspopup]'))
        return false;
    if (item.target && item.target !== '_self') return false;
    const state = (""" + _NAVIGATION_STATE + """)();
    return !state.modal && !state.editing;
}"""


def _restorable_route(source: str, destination: str) -> bool:
    """Limit reopening to changed, same-origin paths with simple display parameters."""
    old, new = urlsplit(source), urlsplit(destination)
    if (new.scheme not in {"https", "http"} or old[:2] != new[:2] or not new.hostname
            or new.username is not None or new.fragment or new.path == old.path
            or len(destination) > 4096 or "\\" in destination):
        return False
    if re.search(
        r"(?i)(?:^|[^a-z])(?:auth|login|logout|signout|callback|confirm|delete|remove|"
        r"unsubscribe|payment|checkout|token|reset|verify|submit|publish|save|edit|"
        r"accept|activate|cancel|approve|invite|revoke|buy|order|send|update|create)(?:$|[^a-z])",
        unquote(new.path),
    ):
        return False
    return all(key.lower() in {"page", "sort", "filter", "tab", "view", "lang", "order"}
               for key, _ in parse_qsl(new.query, keep_blank_values=True))


class PlaywrightExtensionConnection(CdpConnection):
    """Keep control tied to the original blank tab even when the extension loses it."""

    _tab_closed = False
    _close_on_disconnect = False
    _identity: str | None = None
    _late_identity: str | None = None
    _identity_pending = False
    _probe_after_render = False
    _desktop: ChromeFallback | None = None
    _saw_dialog = False
    _closing = False
    _frame_before_close = False
    _frame_drop = False
    _last_frame = 0.0
    _last_input = 0.0
    _route_source = ""
    _route_destination = ""
    _route_clicked = False
    _retired_tabs = False
    _reconnect: Callable[[int], Any] | None = None

    def open(self, url: str, *, close_on_disconnect: bool = False) -> None:
        self._close_on_disconnect = close_on_disconnect

        def navigate() -> None:
            context = self._browser.contexts[0]
            pages = context.pages
            if len(pages) != 1 or pages[0].url != "about:blank":
                raise DeviceError(
                    "the Playwright Extension did not supply a single blank tab",
                    code="web_extension_tab_missing",
                    hint="Leave all existing tabs and groups unselected when approving AuA.",
                )
            page = pages[0]
            _settle_blank_tab(page)
            if context.pages != [page] or page.url != "about:blank":
                raise DeviceError(
                    "the extension tab changed before navigation",
                    code="web_extension_tab_missing",
                )
            # Retain this exact handle for cleanup even when navigation times out.
            self._page = page
            self._context = context
            page.set_default_timeout(self._options.action_timeout_ms)
            page.set_default_navigation_timeout(self._options.navigation_timeout_ms)
            # Bind the original document at commit, before busy scripts
            # and embedded frames can retire its debugger. Still wait for
            # DOMContentLoaded, sharing the navigation's original deadline.
            deadline = time.monotonic() + self._options.navigation_timeout_ms / 1000
            page.goto(url, wait_until="commit")
            self._home_url = url
            self._on_page(page)
            self._identity_pending = True
            self._probe_after_render = True
            self._ensure_active_page()
            try:
                page.wait_for_load_state(
                    "domcontentloaded", timeout=max(1, int((deadline - time.monotonic()) * 1000)),
                )
            except Exception:
                if not page.is_closed() or not self._identity:
                    raise
                # Only continue on the exact document. Never replay goto.
                self._ensure_active_page()
                self._page.wait_for_load_state(
                    "domcontentloaded", timeout=max(1, int((deadline - time.monotonic()) * 1000)),
                )

        self._call(navigate)

    def _on_page(self, page: Any, *, recovered: bool = False) -> None:
        super()._on_page(page)

        def invalidate(frame: Any) -> None:
            if self._page is page and frame is page.main_frame:
                # History edits also fire this event. Keep the last proof
                # until a live page supplies a replacement. A new document
                # cannot match it, even at the same address.
                self._identity_pending = True
                self._probe_after_render = True
                if self._last_input and time.monotonic() - self._last_input < 3.0:
                    self._opening = True
                    if self._route_source and self._route_source != page.url:
                        self._route_destination = page.url

        page.on("framenavigated", invalidate)

        def navigation_request(request: Any) -> None:
            if (self._page is page and self._route_source and request.method != "GET"
                    and request.is_navigation_request()):
                self._route_source = ""

        page.on("request", navigation_request)

        def frame_attached(frame: Any) -> None:
            if self._page is page:
                self._last_frame = time.monotonic()

        def closed() -> None:
            if self._page is page:
                now = time.monotonic()
                self._frame_before_close = self._last_frame > 0 and now - self._last_frame <= 0.10
                self._frame_drop = (
                    self._frame_before_close and 0 < self._last_input <= self._last_frame
                    and now - self._last_input <= 3.0
                )
                if not self._closing:
                    self._add_event(
                        "browser_detached", "warning",
                        "Chrome debugger target lost. Tab closure unconfirmed.",
                        after_frame=self._frame_before_close, click_confirmed=self._route_clicked,
                    )

        self._frame_drop = self._frame_before_close = False
        self._last_frame = 0.0
        if not recovered:
            self._saw_dialog = False
            self._route_source = self._route_destination = ""
            self._last_input = 0.0
            self._route_clicked = False
        page.on("frameattached", frame_attached)
        page.on("close", closed)

    def _ensure_active_page(self) -> None:
        page = self._page
        if page is None:
            return
        if self._desktop and self._desktop.active:
            raise self._limited()
        if self._identity_pending and not page.is_closed():
            # A busy renderer may not yet be able to answer after DOMContentLoaded.
            # Defer the next attempt to a successful render. Back-to-back
            # URL and viewport requests can otherwise consume three probes
            # while the renderer is still too busy to service even one.
            self._identity_pending = False
            identity = document_identity(page)
            if not self._identity_pending and not page.is_closed():
                if identity:
                    self._identity = identity
                    self._probe_after_render = False
                else:
                    self._probe_after_render = True
        identity = self._identity
        late = identity is None and _LATE_READ.get()
        if late:
            identity = self._late_identity
        if page.is_closed() and identity and self._browser.is_connected():
            self._identity = self._late_identity = None
            timeout = self._options.action_timeout_ms
            if self._frame_drop:
                if self._route_source:
                    timeout = min(timeout, 600)
                elif self._desktop and self._desktop.bound:
                    timeout = min(timeout, 380)
            try:
                replacement = reannounced_page(
                    self._context, page.url, identity, min(timeout, 200) if late else timeout,
                )
            finally:
                # The active read can expire before Chrome publishes the new
                # handle. Give one subsequent passive call a chance to drain
                # that event. A mismatched candidate is a terminal refusal.
                if not late and not self._context.pages:
                    self._late_identity = identity
            if replacement is not None:
                replacement.set_default_timeout(self._options.action_timeout_ms)
                replacement.set_default_navigation_timeout(self._options.navigation_timeout_ms)
                self._page_ids[id(replacement)] = self._page_id(page)
                self._tap_bindings.clear()
                self._identity = identity
                self._identity_pending = False
                self._probe_after_render = False
                # Another frame can detach the newly announced handle during
                # this same action. Preserve its original, bounded time window.
                self._on_page(replacement, recovered=True)
                self._add_event(
                    "browser_reattached", "info",
                    "Verified the original Chrome document on a new debugger handle. No input replayed.",
                )
            elif self._context.pages:
                self._saw_dialog = False
                if self._desktop:
                    self._desktop.disarm()
        super()._ensure_active_page()

    @staticmethod
    def _limited() -> TargetClosedError:
        return TargetClosedError(
            "The debugger detached. Only the original Mac web area is available.",
            code="web_desktop_limited",
            hint="Read the page or request a named Close, Dismiss or Cancel button inside its dialog. "
            "Do not repeat the last action. Finish the session before a new attachment.",
        )

    def _native(self, operation: Callable[[ChromeFallback], _T]) -> _T:
        desktop = self._desktop
        if desktop is None or self._closed:
            raise self._limited()

        def run() -> _T:
            if (not self._browser.is_connected() or not self._page.is_closed()
                    or self._context.pages or not self._frame_drop or not desktop.bound):
                raise self._limited()
            if not desktop.active:
                desktop.activate(self._page.url, follow_route=bool(self._route_source))
                self._tap_bindings.clear()
                self._late_identity = None
                self._add_event(
                    "desktop_fallback", "warning",
                    "Debugger detached. Reading this tab via Mac Accessibility. "
                    "Only named dialog dismissal is actionable. No input replayed.",
                )
            return operation(desktop)

        return self._executor.submit(copy_context().run, run).result()

    def _resume_route(self) -> bool:
        # Only a successful navigation click followed by a main-frame route
        # event on our exact Page can authorize a replacement. No search by
        # address, no guessing what the click did and no restoration of forms.
        budget = read_budget.current()
        if (self._closed or not self._route_source or not self._route_clicked
                or not self._frame_drop or not self._close_on_disconnect
                or (budget is not None and budget.remaining() < 2.0)):
            return False

        def resume() -> bool:
            source, self._route_source = self._route_source, ""
            destination = self._route_destination
            if (not self._browser.is_connected() or not self._page.is_closed()
                    or self._context.pages or self._page.url != destination
                    or not _restorable_route(source, destination)):
                return False
            return self._open_destination(destination)

        return self._executor.submit(copy_context().run, resume).result()

    def _open_destination(self, url: str) -> bool:
        reconnect = self._reconnect
        if reconnect is None:
            return False
        deadline = time.monotonic() + min(4000, self._options.action_timeout_ms) / 1000
        if budget := read_budget.current():
            deadline = min(deadline, time.monotonic() + budget.remaining() - 0.15)
        # A detached debugger target can still be a visible tab. For the
        # token-backed extension transport only, disconnecting this client
        # requests cleanup of its tabs. Never accumulate tabs on a lost relay.
        self._retired_tabs = True
        self._saw_dialog = False
        self._tap_bindings.clear()
        self._identity = self._late_identity = None
        if self._desktop:
            self._desktop.clear_document()
        browser = None
        arrived = False
        try:
            self._add_event(
                "browser_reconnecting", "info",
                "Requesting cleanup of the lost tab before opening a verified destination.",
            )
            self._browser.close()
            timeout = int((deadline - time.monotonic()) * 1000)
            if timeout <= 0:
                return False
            browser = reconnect(timeout)
            if len(browser.contexts) != 1:
                return False
            context = browser.contexts[0]
            pages = context.pages
            if len(pages) != 1 or pages[0].url != "about:blank":
                return False
            page = pages[0]
            _settle_blank_tab(page)
            if page.url != "about:blank" or context.pages != [page]:
                return False
            page.set_default_timeout(self._options.action_timeout_ms)
            page.set_default_navigation_timeout(self._options.navigation_timeout_ms)
            timeout = int((deadline - time.monotonic()) * 1000)
            if timeout <= 0:
                return False
            page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            if page.url != url or page.is_closed() or context.pages != [page]:
                return False
            arrived = True
        except Exception:
            return False
        finally:
            if browser is not None and not arrived:
                with contextlib.suppress(Exception):
                    browser.close()
        self._browser, self._context = browser, context
        self._modal_visible = False
        self._identity_pending = True
        self._probe_after_render = True
        self._on_page(page)
        self._add_event(
            "browser_recovered", "info",
            "Restored the verified destination in a new AuA tab. No input was repeated.",
        )
        return True

    def _observe(
        self, browser_read: Callable[[], _T], native_read: Callable[[ChromeFallback], _T],
    ) -> _T:
        if self._desktop and self._desktop.active:
            return self._native(native_read)
        try:
            return browser_read()
        except TargetClosedError as exc:
            if exc.code != "web_target_closed" or not self._frame_drop:
                raise
            if self._resume_route():
                return browser_read()
            if not self._desktop or not self._desktop.bound:
                raise
        return self._native(native_read)

    @property
    def url(self) -> str:
        return self._observe(lambda: super(PlaywrightExtensionConnection, self).url,
                             ChromeFallback.address)

    def viewport_size(self) -> tuple[int, int]:
        return self._observe(super().viewport_size, ChromeFallback.viewport)

    def _read_screenshot(self, capture: Callable[[], bytes]) -> bytes:
        def absent(desktop: ChromeFallback) -> bytes:
            raise ScreenNotDrawnError(
                "The approved Mac fallback supplies controls only. Desktop pixels were not captured.",
            )

        return self._observe(lambda: self._read_page(capture), absent)

    def _read_diagnostic_events(self, read: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        # A detached target is exactly when callers need the event history.
        # These callbacks only access the in-memory ring on a retired page.
        if not self._closed and self._page is not None and self._page.is_closed():
            return self._executor.submit(copy_context().run, read).result()
        return super()._read_diagnostic_events(read)

    def pages(self) -> dict[str, Any]:
        def pages(desktop: ChromeFallback) -> dict[str, Any]:
            return {
                "ok": True, "action": "browser-pages",
                "pages": [{
                    "id": self._page_id(self._page), "index": 0, "active": True,
                    "attached": True, "url": self._safe_url(desktop.address()),
                    "title": "", "frames": [], "via": "macos-accessibility",
                }],
            }

        return self._observe(super().pages, pages)

    def wait_for_tree_activity(self, timeout_ms: int) -> None:
        wait = super().wait_for_tree_activity
        self._observe(lambda: wait(timeout_ms), lambda native: None)

    def wait_idle(self, timeout_ms: int) -> None:
        wait = super().wait_idle
        self._observe(lambda: wait(timeout_ms), lambda native: None)

    def click_element(self, element: Element, x: int, y: int) -> tuple[int, int]:
        if self._desktop and self._desktop.active:
            return self._native(lambda native: native.press(element, x, y))
        # A browser input and a native input must never share a retry path.
        return super().click_element(element, x, y)

    def _page_retired(self, page: Any) -> bool:
        # A destroyed execution context may reach the driver just before
        # the extension reports closure. Only wait on the error path.
        if (self._identity or self._last_frame) and not page.is_closed():
            budget = read_budget.current()
            timeout = min(40.0, budget.remaining() * 1000) if budget else 40.0
            with contextlib.suppress(Exception):
                page.wait_for_event("close", timeout=timeout)
            if budget:
                budget.check()
        return bool(page.is_closed())

    def _read_page(self, operation: Callable[[], _T], *, allow_late: bool = True) -> _T:
        # _call copies the caller's context onto the Playwright owner thread.
        # Only a new read may collect an overdue announcement, never input.
        if allow_late and self._late_identity is not None:
            token = _LATE_READ.set(True)
            try:
                return self._call(operation)
            finally:
                _LATE_READ.reset(token)
        try:
            return self._call(operation)
        except TargetClosedError as error:
            # Detachment can arrive inside a protocol read. Only retry this
            # passive observation. Never replay a click, key or navigation.
            if not self._identity or self._closed or error.code != "web_target_closed":
                raise
            return self._call(operation)

    def _main_frame_observed(self, page: Any, payload: dict[str, Any]) -> None:
        # A renderer can be busy for all of the initial probes. The first
        # successful DOM read is a better opportunity to obtain proof, before
        # child frames load and potentially retire this debugger handle.
        if self._probe_after_render and page is self._page and not page.is_closed():
            self._probe_after_render = False
            identity = document_identity(page)
            if identity and not page.is_closed() and not self._probe_after_render:
                self._identity = identity
                self._identity_pending = False
        # Preserve evidence only, never stale IDs, labels, or a stale screen.
        if page is self._page and self._route_clicked and self._identity:
            if not payload.get("modal"):
                self._saw_dialog = False
            elif not self._modal_visible and not self._saw_dialog:
                self._saw_dialog = True
                self._add_event("dialog_observed", "info", "Observed an open dialog after the click.")

    def snapshot(self) -> str:
        return self._observe(self._browser_snapshot, ChromeFallback.snapshot)

    def _browser_snapshot(self) -> str:
        # A dialog's first paint can precede its embedded content, moving
        # every button just after we publish its coordinates. Give only a
        # newly opened modal one short settling window. A debugger detach
        # during this wait consumes that window instead of starting it over.
        previous = self._modal_visible
        page = self._page
        result = super().snapshot()
        if previous or not self._modal_visible or page is not self._page:
            return result
        budget = read_budget.current()
        delay = min(0.2, budget.remaining() / 2) if budget else 0.2
        if delay < 0.02:
            return result
        until = time.monotonic() + delay

        def settle() -> None:
            remaining = until - time.monotonic()
            if remaining > 0:
                read(self._page, "wait_for_timeout", remaining * 1000)

        self._read_page(settle)
        return super().snapshot()

    def _send_input(self, operation: Callable[[], _T]) -> _T:
        # A detach during image encoding may still be queued on the driver.
        # Drain it before sending keys or pointer input. Bound-element taps
        # already consult the live DOM and check interception before dispatch.
        if self._desktop and self._desktop.active:
            raise self._limited()
        self._saw_dialog = False
        self._route_source = ""
        self._last_input = 0.0
        if self._desktop and not self._desktop.active:
            self._desktop.disarm()
        self._read_page(lambda: read(self._page, "wait_for_timeout", 0), allow_late=False)
        return self._call(operation)

    def _lost_during_resolution(self, error: TargetClosedError) -> DeviceError:
        if error.code != "web_target_closed" or not self._identity:
            return error
        # _call verifies the original document before granting a fresh lookup.
        self._call(lambda: None)
        return self._interrupted_lookup()

    @staticmethod
    def _interrupted_lookup() -> TargetChangedBeforeInput:
        return TargetChangedBeforeInput(
            "Chrome reconnected during target lookup. No input was sent.",
            hint="Choose a current control from the attached observation.",
        )

    def _click_target(self, target: Any, position: dict[str, float]) -> None:
        self._saw_dialog = False
        self._route_source = self._route_destination = ""
        self._route_clicked = False
        self._last_input = 0.0
        # A busy renderer can consume all the startup probes before the
        # first usable screen. A live target is a new opportunity to pin the
        # document, before dispatch, while its identity is still knowable.
        if (self._identity is None or self._probe_after_render) and not self._page.is_closed():
            page = self._page
            identity = document_identity(page)
            if self._page is not page or page.is_closed() or self._identity_pending:
                raise self._interrupted_lookup()
            if identity:
                self._identity = identity
                self._probe_after_render = False
        if self._identity and self._close_on_disconnect and self._context.pages == [self._page]:
            with contextlib.suppress(Exception):
                if (target.owner_frame() is self._page.main_frame
                        and target.evaluate(_NAVIGATION_CONTROL)):
                    self._route_source = self._page.url
        if self._desktop:
            self._desktop.disarm()
            if self._identity and (bounds := selected_window(self._page)):
                try:
                    if (target.owner_frame() is self._page.main_frame
                            and self._desktop.bind(self._page.url, bounds=bounds)
                            and selected_window(self._page) != bounds):
                        self._desktop.disarm()
                except Exception:
                    self._desktop.disarm()
        nonce = watch_click(target, position, self._options.click_timeout_ms) if self._identity else None
        if self._page.is_closed():
            self._ensure_active_page()
            raise self._interrupted_lookup()
        try:
            self._last_input = time.monotonic()
            super()._click_target(target, position)
            self._route_clicked = True
        except Exception:
            if not nonce or not self._page_retired(self._page):
                raise
            self._ensure_active_page()
            if not received_click(self._page, nonce):
                raise UnconfirmedClick(
                    "Chrome reconnected but click delivery is unconfirmed.",
                    hint="Do not repeat the click. Check the current page or browser logs first.",
                ) from None
            self._route_clicked = True
            # Only dispatch is confirmed here. The normal observation or
            # caller's arrival condition still has to verify the result.

    def _closed_page_error(self, message: str) -> DeviceError:
        # A debugger detachment can retire Playwright's Page while the Chrome
        # tab survives. Another page at the same URL is not proof of ownership.
        connected = self._browser.is_connected()
        frame_hint = (
            " A restricted frame from another extension can cause this. On a Mac, "
            "`aua --platform macos open-and-analyze ADDRESS --in PROFILE` reads the page without the debugger."
            if self._frame_before_close else ""
        )
        if self._saw_dialog and self._route_clicked:
            return TargetClosedError(
                "AuA observed an open dialog after the click, then Chrome detached. "
                "Its current state is unverified.",
                code="web_target_closed" if connected else "web_extension_disconnected",
                hint="Do not repeat the click. Verify the original tab before session finish." + frame_hint,
            )
        if connected and self._frame_before_close and not self._last_input:
            return TargetClosedError(
                "Chrome detached just after an embedded frame appeared.",
                code="web_target_closed",
                hint="Check whether the original tab is still available before opening another." + frame_hint,
            )
        if connected and self._frame_drop:
            return TargetClosedError(
                "Chrome detached just after a frame appeared. The original tab may still be open.",
                code="web_target_closed",
                hint="The click may have succeeded. Do not repeat it. Verify the original tab "
                "before session finish. On Mac, the automatic fallback needs Accessibility." + frame_hint,
            )
        return TargetClosedError(
            "the Playwright Extension lost its target"
            if connected
            else "the Playwright Extension disconnected",
            code="web_target_closed" if connected else "web_extension_disconnected",
            hint=(
                "The Chrome tab may still be open and the last action may have succeeded. "
                "Do not repeat it. Try one fresh read before session finish, which can close "
                "the tab. A frame from another extension, such as a password manager on a "
                "sign-in page, can cause this, and the Playwright Extension does not offer that "
                "tab again. To continue, let the user finish the page in the tab, then start a "
                "new session at the page that follows. Chrome keeps the sign-in."
                if connected else
                "The last action may have succeeded. Do not repeat it. Verify the result "
                "before ending the session or opening another tab."
            ),
        )

    def _native_png(self) -> bytes:
        # The extension supports page screenshots but refuses raw CDP sessions.
        return self._page_png()

    def close(self) -> None:
        self._closing = True
        self._saw_dialog = False

        def close_original() -> None:
            if not self._page.is_closed():
                self._page.close()
                self._tab_closed = True

        if not self._closed and self._page is not None:
            with contextlib.suppress(Exception):
                self._executor.submit(close_original).result(timeout=5)
        super().close()

    def session_finish(self, session_id: str) -> dict[str, Any]:
        result = super().session_finish(session_id)
        # Detachment succeeds even after losing the tab. Expose what AUA
        # actually confirmed without searching for another tab by its URL.
        result["tab_close_confirmed"] = self._tab_closed and not self._retired_tabs
        if not result["tab_close_confirmed"]:
            result["detail"] = (
                "Extension cleanup requested on disconnect. Tab closure unconfirmed."
                if self._close_on_disconnect
                else "Detached. Tab closure unconfirmed. Check Chrome before restarting."
            )
        return result


class PlaywrightExtensionLauncher:
    def launch(self, options: PlaywrightExtensionOptions) -> PlaywrightExtensionConnection:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise DeviceError(
                "the Playwright Extension needs the optional Playwright dependency",
                code="web_driver_missing",
                hint="Install android-ui-analyser[web]; no browser download is needed.",
            ) from None

        headers = extension_headers()
        desktop = _chrome_fallback(options.desktop_fallback)
        if desktop is not None:
            headers["x-playwright-extension-background"] = "false"
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aua-web-extension")

        def connect(driver: Any, timeout: int) -> Any:
            return driver.chromium.connect_over_cdp(
                extension_endpoint(options.profile),
                headers=headers,
                timeout=min(options.attach_timeout_ms, timeout),
                no_defaults=True,
            )

        def start() -> tuple[Any, Any]:
            playwright = sync_playwright().start()
            try:
                require_cancellable_driver()
                register_extension_readers(playwright)
                browser = connect(playwright, _MAX_ATTACH_MS)
                return playwright, browser
            except BaseException:
                playwright.stop()
                raise

        connection = None
        try:
            playwright, browser = executor.submit(start).result()
            connection = PlaywrightExtensionConnection(
                executor,
                playwright,
                browser,
                playwright.chromium,
                WebLaunchOptions(
                    action_timeout_ms=options.action_timeout_ms,
                    click_timeout_ms=options.click_timeout_ms,
                ),
                options.url,
            )
            connection._desktop = desktop
            if headers.get(_CLOSE_ON_DISCONNECT) == "true":
                connection._reconnect = lambda timeout: connect(playwright, timeout)
            connection.open(
                options.url,
                close_on_disconnect=headers.get(_CLOSE_ON_DISCONNECT) == "true",
            )
            return connection
        except BaseException as exc:
            if connection is not None:
                connection.close()
            else:
                executor.shutdown(wait=True, cancel_futures=True)
            if isinstance(exc, DeviceError) or not isinstance(exc, Exception):
                raise
            raise DeviceError(
                "Chrome did not connect through the Playwright Extension",
                code="web_extension_unavailable",
                hint=(
                    f"{INSTALL_HINT} Approve AuA on the page it opens, or export {TOKEN_ENV} "
                    "(the extension shows it) to connect without asking. AuA used Chrome "
                    f"profile {options.profile!r}; set platforms.web.chrome_profile to the "
                    "folder chrome://version shows under Profile Path." + macos_fallback_hint()
                ),
            ) from None
