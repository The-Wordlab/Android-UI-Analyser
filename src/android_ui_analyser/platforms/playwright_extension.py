"""Drive an AUA tab in the user's own Chrome through Microsoft's Playwright Extension."""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ..errors import DeviceError, TargetClosedError
from .macos_tools import macos_fallback_hint
from .web_bounded_reads import require_cancellable_driver
from .web_cdp import CdpConnection
from .web_tools import WebLaunchOptions

ATTACHED_TARGET_ID = "existing-chrome"
EXTENSION_ID = "mmlmfjhmonkocbjadbfplnigmagldckm"
INSTALL_URL = f"https://chromewebstore.google.com/detail/playwright-extension/{EXTENSION_ID}"
TOKEN_ENV = "PLAYWRIGHT_MCP_EXTENSION_TOKEN"
_CLOSE_ON_DISCONNECT = "x-playwright-extension-close-tabs-on-disconnect"
INSTALL_HINT = f"Install Microsoft's Playwright Extension in your Chrome profile: {INSTALL_URL}."
# The CLI gives a daemon call 60 s; a longer wait would end as daemon_outcome_unknown.
_MAX_ATTACH_MS = 45_000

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
        "x-playwright-extension-client-name": "AUA",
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
        headers["x-playwright-extension-tab-group-title"] = "AUA"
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

    def open(self, url: str, *, close_on_disconnect: bool = False) -> None:
        self._close_on_disconnect = close_on_disconnect

        def navigate() -> None:
            context = self._browser.contexts[0]
            pages = context.pages
            if len(pages) != 1 or pages[0].url != "about:blank":
                raise DeviceError(
                    "the Playwright Extension did not supply a single blank tab",
                    code="web_extension_tab_missing",
                    hint="Leave all existing tabs and groups unselected when approving AUA.",
                )
            page = pages[0]
            # Retain this exact handle for cleanup even when navigation times out.
            self._page = page
            self._context = context
            page.set_default_timeout(self._options.action_timeout_ms)
            page.set_default_navigation_timeout(self._options.navigation_timeout_ms)
            page.goto(url, wait_until="domcontentloaded")
            self._home_url = url
            self._on_page(page)

        self._call(navigate)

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

    def screenshot_png(self) -> bytes:
        # The extension refuses the raw CDP session CdpConnection captures through.
        return self._call(lambda: self._page_png(scale="css"))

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
                    f"{INSTALL_HINT} Approve AUA on the page it opens, or export {TOKEN_ENV} "
                    "(the extension shows it) to connect without asking. AUA used Chrome "
                    f"profile {options.profile!r}; set platforms.web.chrome_profile to the "
                    "folder chrome://version shows under Profile Path." + macos_fallback_hint()
                ),
            ) from None
