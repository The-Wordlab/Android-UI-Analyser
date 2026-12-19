"""Drive an AUA tab in the user's own Chrome through Microsoft's Playwright Extension."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import quote

from .. import DISPLAY_NAME, read_budget
from ..errors import DeviceError, TargetChangedBeforeInput, TargetClosedError
from .macos_tools import macos_fallback_hint
from .web_bounded_reads import read, require_cancellable_driver
from .web_cdp import CdpConnection
from .web_extension_document import (
    document_identity,
    reannounced_page,
    received_click,
    register_extension_readers,
    watch_click,
)
from .web_tools import UnconfirmedClick, WebLaunchOptions

ATTACHED_TARGET_ID = "existing-chrome"
EXTENSION_ID = "mmlmfjhmonkocbjadbfplnigmagldckm"
INSTALL_URL = f"https://chromewebstore.google.com/detail/playwright-extension/{EXTENSION_ID}"
TOKEN_ENV = "PLAYWRIGHT_MCP_EXTENSION_TOKEN"
_CLOSE_ON_DISCONNECT = "x-playwright-extension-close-tabs-on-disconnect"
INSTALL_HINT = f"Install Microsoft's Playwright Extension in your Chrome profile: {INSTALL_URL}."
# The CLI gives a daemon call 60 s; a longer wait would end as daemon_outcome_unknown.
_MAX_ATTACH_MS = 45_000
_T = TypeVar("_T")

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
profile=""
for arg in "$@"; do
  case "$arg" in
    --open-in-background) background="-g" ;;
    --profile-directory=*) profile="$arg" ;;
  esac
  page="$arg"
done
exec /usr/bin/open $background -n -a "Google Chrome" --args "$profile" "$page"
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


class PlaywrightExtensionConnection(CdpConnection):
    """Keep control tied to the original blank tab even when the extension loses it."""

    _tab_closed = False
    _close_on_disconnect = False
    _identity: str | None = None
    _identity_pending = False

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
            page.goto(url, wait_until="domcontentloaded")
            self._home_url = url
            self._on_page(page)
            self._identity_pending = True

        self._call(navigate)

    def _on_page(self, page: Any) -> None:
        super()._on_page(page)

        def invalidate(frame: Any) -> None:
            if self._page is page and frame is page.main_frame:
                self._identity = None
                self._identity_pending = True

        page.on("framenavigated", invalidate)

    def _ensure_active_page(self) -> None:
        page = self._page
        if page is None:
            return
        if self._identity_pending and not page.is_closed():
            # One passive read per main-frame navigation, never per click/poll.
            self._identity_pending = False
            identity = document_identity(page)
            if not self._identity_pending:
                self._identity = identity
        if page.is_closed() and self._identity and self._browser.is_connected():
            identity, self._identity = self._identity, None
            replacement = reannounced_page(
                self._context, page.url, identity, self._options.action_timeout_ms
            )
            if replacement is not None:
                replacement.set_default_timeout(self._options.action_timeout_ms)
                replacement.set_default_navigation_timeout(self._options.navigation_timeout_ms)
                self._page_ids[id(replacement)] = self._page_id(page)
                self._tap_bindings.clear()
                self._identity = identity
                self._on_page(replacement)
        super()._ensure_active_page()

    def _page_retired(self, page: Any) -> bool:
        # A destroyed execution context may reach the driver just before
        # the extension reports closure. Only wait on the error path.
        if self._identity and not page.is_closed():
            budget = read_budget.current()
            timeout = min(40.0, budget.remaining() * 1000) if budget else 40.0
            with contextlib.suppress(Exception):
                page.wait_for_event("close", timeout=timeout)
            if budget:
                budget.check()
        return bool(page.is_closed())

    def _read_page(self, operation: Callable[[], _T]) -> _T:
        try:
            return self._call(operation)
        except TargetClosedError as error:
            # Detachment can arrive inside a protocol read. Only retry this
            # passive observation. Never replay a click, key or navigation.
            if not self._identity or self._closed or error.code != "web_target_closed":
                raise
            return self._call(operation)

    def snapshot(self) -> str:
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
        self._read_page(lambda: read(self._page, "wait_for_timeout", 0))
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
        nonce = watch_click(target, position, self._options.click_timeout_ms) if self._identity else None
        if self._page.is_closed():
            self._ensure_active_page()
            raise self._interrupted_lookup()
        try:
            super()._click_target(target, position)
        except Exception:
            if not nonce or not self._page_retired(self._page):
                raise
            self._ensure_active_page()
            if not received_click(self._page, nonce):
                raise UnconfirmedClick(
                    "Chrome reconnected but click delivery is unconfirmed.",
                    hint="Do not repeat the click. Check the current page or browser logs first.",
                ) from None
            # Only dispatch is confirmed here. The normal observation or
            # caller's arrival condition still has to verify the result.

    def _closed_page_error(self, message: str) -> DeviceError:
        # A debugger detachment can retire Playwright's Page while the Chrome
        # tab survives. Another page at the same URL is not proof of ownership.
        connected = self._browser.is_connected()
        return TargetClosedError(
            "the Playwright Extension lost its target"
            if connected
            else "the Playwright Extension disconnected",
            code="web_target_closed" if connected else "web_extension_disconnected",
            hint=(
                "The Chrome tab may still be open. Finish this session and verify the "
                "last action before opening another tab or repeating it."
            ),
        )

    def _native_png(self) -> bytes:
        # The extension supports page screenshots but refuses raw CDP sessions.
        return self._page_png()

    def close(self) -> None:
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
        result["tab_close_confirmed"] = self._tab_closed
        if not self._tab_closed:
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

        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="aua-web-extension")
        headers = extension_headers()

        def start() -> tuple[Any, Any]:
            playwright = sync_playwright().start()
            try:
                require_cancellable_driver()
                register_extension_readers(playwright)
                browser = playwright.chromium.connect_over_cdp(
                    extension_endpoint(options.profile),
                    headers=headers,
                    timeout=min(options.attach_timeout_ms, _MAX_ATTACH_MS),
                    no_defaults=True,
                )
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
