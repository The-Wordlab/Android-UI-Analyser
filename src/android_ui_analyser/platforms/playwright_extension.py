"""Drive an AUA tab group in the user's own Chrome through Microsoft's Playwright Extension."""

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

from ..errors import DeviceError
from .macos_tools import macos_fallback_hint
from .web_bounded_reads import read as _read
from .web_bounded_reads import require_cancellable_driver
from .web_cdp import CdpConnection
from .web_tools import WebLaunchOptions

ATTACHED_TARGET_ID = "existing-chrome"
EXTENSION_ID = "mmlmfjhmonkocbjadbfplnigmagldckm"
INSTALL_URL = f"https://chromewebstore.google.com/detail/playwright-extension/{EXTENSION_ID}"
TOKEN_ENV = "PLAYWRIGHT_MCP_EXTENSION_TOKEN"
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
        "x-playwright-extension-tab-group-title": "AUA",
        "x-playwright-extension-background": "true",
    }
    token = os.environ.get(TOKEN_ENV)
    if token:
        headers["x-playwright-extension-token"] = token
    return headers


@dataclass(frozen=True)
class PlaywrightExtensionOptions:
    profile: str
    url: str
    attach_timeout_ms: int = 30_000
    action_timeout_ms: int = 5_000


class PlaywrightExtensionConnection(CdpConnection):
    """The one tab AUA opens in its own tab group; the user's other tabs stay out of reach."""

    def open(self, url: str) -> None:
        def navigate() -> None:
            context = self._browser.contexts[0]
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(self._options.action_timeout_ms)
            page.set_default_navigation_timeout(self._options.navigation_timeout_ms)
            page.goto(url)
            self._page = page
            self._context = context
            self._home_url = url
            self._on_page(page)

        self._call(navigate)

    def screenshot_png(self) -> bytes:
        # The extension refuses the raw CDP session CdpConnection captures through.
        return self._call(lambda: _read(self._page, "screenshot", type="png", scale="css"))

    def close(self) -> None:
        # Every connection opens a new tab group, so a tab left behind would pile up.
        page = self._page
        if not self._closed and page is not None and not page.is_closed():
            with contextlib.suppress(Exception):
                self._executor.submit(page.close).result(timeout=5)
        super().close()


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

        def start() -> tuple[Any, Any]:
            playwright = sync_playwright().start()
            try:
                require_cancellable_driver()
                browser = playwright.chromium.connect_over_cdp(
                    extension_endpoint(options.profile),
                    headers=extension_headers(),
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
                WebLaunchOptions(action_timeout_ms=options.action_timeout_ms),
                options.url,
            )
            connection.open(options.url)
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
