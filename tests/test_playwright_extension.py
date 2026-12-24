"""existing-chrome drives one AUA tab in the user's Chrome through Microsoft's Playwright Extension."""

from __future__ import annotations

import os
import sys
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from PIL import Image, ImageDraw

from android_ui_analyser import read_budget
from android_ui_analyser.config import Config
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import ConfigError, DeviceError, TargetClosedError
from android_ui_analyser.platforms import playwright_extension, web_extension_document, web_tools
from android_ui_analyser.platforms.playwright_extension import (
    ATTACHED_TARGET_ID,
    INSTALL_URL,
    TOKEN_ENV,
    PlaywrightExtensionLauncher,
    PlaywrightExtensionOptions,
    extension_endpoint,
    extension_headers,
)
from android_ui_analyser.platforms.registry import PlatformFactory
from android_ui_analyser.platforms.web import WebPlatform
from test_web_platform import FakeConnection

URL = "https://example.test/"


def _config(tmp_path: Path, **web_options) -> Config:
    return Config.model_validate(
        {
            "device": {"platform": "web", "serial": None},
            "platforms": {"web": {"connection": "existing-chrome", "url": URL, **web_options}},
            "cache": {"dir": str(tmp_path / "cache")},
            "memory": {"enabled": False},
            "lease": {"enabled": False, "registry_dir": str(tmp_path / "leases")},
            "teardown": {"enabled": False},
            "capture": {"enabled": False},
            "ocr": {"enabled": False},
            "perf": {"prefetch": False, "predictive_prefetch": False, "auto_daemon": False},
        }
    )


class FakeLauncher:
    def __init__(self, connection) -> None:
        self.connection = connection
        self.calls: list[PlaywrightExtensionOptions] = []

    def launch(self, options: PlaywrightExtensionOptions):
        self.calls.append(options)
        return self.connection


class Page:
    def __init__(self) -> None:
        self.url = "about:blank"
        self.closed = False
        self.frames: list = []
        self.main_frame = self
        self.viewport_size = None
        self.listeners: dict = {}
        self.captures: list[dict] = []
        self.ratio = 1.0
        self.native = b""
        self.settle_calls = 0

    def wait_for_function(self, script, *, timeout):
        assert self.url == "about:blank" and timeout <= 300
        assert "requestAnimationFrame" in script and "innerHeight" in script
        self.settle_calls += 1
        return SimpleNamespace(dispose=lambda: None)

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    def on(self, event, callback) -> None:
        self.listeners[event] = callback

    def opener(self):
        return None

    def wait_for_timeout(self, ms):
        assert ms == 0

    def set_default_timeout(self, timeout) -> None:
        pass

    def set_default_navigation_timeout(self, timeout) -> None:
        pass

    def goto(self, url, *, wait_until, timeout=None) -> None:
        assert wait_until == ("commit" if timeout is None else "domcontentloaded")
        self.url = url

    def wait_for_load_state(self, state, *, timeout):
        assert state == "domcontentloaded" and timeout > 0

    def evaluate(self, script):
        assert "innerWidth" in script and "innerHeight" in script
        return {"width": 320, "height": 240}

    def screenshot(self, **options) -> bytes:
        self.captures.append(options)
        image = Image.new("RGB", (int(320 * self.ratio), int(240 * self.ratio)), "white")
        ImageDraw.Draw(image).rectangle(
            tuple(int(x * self.ratio) for x in (100, 100, 240, 160)), fill="blue",
        )
        buf = BytesIO()
        image.save(buf, format="PNG")
        self.native = buf.getvalue()
        return self.native


def _fake_playwright(monkeypatch, connect):
    stopped: list[bool] = []
    playwright = SimpleNamespace(
        _impl_obj=SimpleNamespace(_connection=object()),
        selectors=SimpleNamespace(register=lambda *args, **kwargs: None),
        chromium=SimpleNamespace(connect_over_cdp=connect),
        stop=lambda: stopped.append(True),
    )
    monkeypatch.setitem(
        sys.modules,
        "playwright.sync_api",
        SimpleNamespace(sync_playwright=lambda: SimpleNamespace(start=lambda: playwright)),
    )
    monkeypatch.setattr(
        "android_ui_analyser.platforms.playwright_extension.require_cancellable_driver",
        lambda: None,
    )
    return stopped


def test_the_endpoint_names_the_profile_and_on_macos_hands_chrome_to_launch_services(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(playwright_extension.sys, "platform", "linux")
    assert extension_endpoint("Profile 1") == "extension://chrome/Profile%201"

    monkeypatch.setattr(playwright_extension.sys, "platform", "darwin")
    endpoint = extension_endpoint("Profile 1")
    prefix, launcher = endpoint.split("?executablePath=")
    assert prefix == "extension://chrome/Profile%201"
    path = Path(unquote(launcher))
    assert path == tmp_path / "android-ui-analyser" / "open-chrome"
    assert os.access(path, os.X_OK)
    assert '/usr/bin/open $background -n -a "Google Chrome"' in path.read_text()
    assert '--args "$profile" $chrome_background "$page"' in path.read_text()


def test_token_route_recovery_releases_each_detached_tab_before_connecting(monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, "test")
    monkeypatch.setattr(playwright_extension.sys, "platform", "linux")
    events = []

    def connect(endpoint, **kwargs):
        events.append("attach")
        assert kwargs["headers"]["x-playwright-extension-background"] == "true"
        return SimpleNamespace(
            contexts=[SimpleNamespace(pages=[Page()])],
            is_connected=lambda: True, close=lambda: events.append("release"),
        )

    _fake_playwright(monkeypatch, connect)
    connection = PlaywrightExtensionLauncher().launch(
        PlaywrightExtensionOptions(profile="Default", url=URL, desktop_fallback=False)
    )
    try:
        for route in ("gallery", "photos"):
            page = connection._page
            connection._route_source = page.url
            connection._route_destination = page.url = URL + route
            connection._route_clicked = connection._frame_drop = True
            page.close()
            connection._context.pages.clear()
            assert connection._resume_route()
            assert connection._page is not page and connection._page.url == URL + route
        assert events == ["attach", "release", "attach", "release", "attach"]
    finally:
        connection.close()


def test_the_token_comes_only_from_the_environment(monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    headers = extension_headers()
    assert "x-playwright-extension-token" not in headers
    assert headers["x-playwright-extension-tab-group-title"] == "AuA"
    assert headers["x-playwright-extension-client-name"] == "AuA"
    assert "x-playwright-extension-close-tabs-on-disconnect" not in headers

    monkeypatch.setenv(TOKEN_ENV, "secret")
    headers = extension_headers()
    assert headers["x-playwright-extension-token"] == "secret"
    assert headers["x-playwright-extension-tab-group"] == "false"
    assert headers["x-playwright-extension-close-tabs-on-disconnect"] == "true"
    assert "x-playwright-extension-resume-session" not in headers


@pytest.mark.parametrize("ratio", [1, 1.25, 2, 3])
def test_the_launcher_opens_the_page_in_its_own_tab_and_closes_that_tab_at_finish(
    monkeypatch, ratio,
):
    page = Page()
    page.ratio = ratio
    context = SimpleNamespace(pages=[page], new_page=lambda: pytest.fail("reuses the blank tab"))
    calls = []

    def connect(endpoint, **kwargs):
        calls.append((endpoint, kwargs))
        return SimpleNamespace(contexts=[context])

    stopped = _fake_playwright(monkeypatch, connect)
    monkeypatch.setattr(playwright_extension.sys, "platform", "linux")
    connection = PlaywrightExtensionLauncher().launch(
        PlaywrightExtensionOptions(profile="Profile 1", url=URL, attach_timeout_ms=180_000)
    )

    assert page.url == URL
    png = connection.screenshot_png()
    assert page.settle_calls == 1
    assert page.captures == [{
        "type": "png", "scale": "device", "timeout": 600,
        "animations": "allow", "caret": "initial",
    }]
    with Image.open(BytesIO(png)) as image:
        assert image.size == (320, 240)
        assert image.getpixel((175, 130)) == (0, 0, 255)
        assert image.getpixel((255, 130)) == (255, 255, 255)
    if ratio == 1:
        assert png == page.native
    endpoint, kwargs = calls[0]
    assert endpoint == "extension://chrome/Profile%201"
    assert kwargs["timeout"] == 45_000
    finished = connection.session_finish("s1")
    assert finished["tab_close_confirmed"] is True
    summary = Engine._session_finish_summary({
        "cleanup": [{"action": "browser_session_restore", "ok": True, "result": finished}]
    })
    assert summary["cleanup"][0]["result"] == {"detached": True, "tab_close_confirmed": True}
    assert page.closed
    assert stopped == [True]


def test_extension_does_not_stretch_an_image_across_a_window_resize(monkeypatch):
    from android_ui_analyser.errors import ScreenNotDrawnError

    page = Page()
    page.ratio = 2
    context = SimpleNamespace(pages=[page])
    _fake_playwright(monkeypatch, lambda *a, **kw: SimpleNamespace(contexts=[context]))
    monkeypatch.setattr(playwright_extension.sys, "platform", "linux")
    connection = PlaywrightExtensionLauncher().launch(
        PlaywrightExtensionOptions(profile="Default", url=URL)
    )
    try:
        widths = iter([320, 400])
        monkeypatch.setattr(page, "evaluate", lambda js: {"width": next(widths), "height": 240})
        with pytest.raises(ScreenNotDrawnError, match="viewport changed"):
            connection.screenshot_png()
        assert len(page.captures) == 1 and not page.closed
    finally:
        connection.close()


def test_a_failed_connection_suggests_installing_the_extension(monkeypatch):
    def connect(endpoint, **kwargs):
        raise TimeoutError("no extension answered")

    stopped = _fake_playwright(monkeypatch, connect)
    with pytest.raises(DeviceError) as failure:
        PlaywrightExtensionLauncher().launch(PlaywrightExtensionOptions(profile="Default", url=URL))

    assert failure.value.code == "web_extension_unavailable"
    assert INSTALL_URL in (failure.value.hint or "")
    assert TOKEN_ENV in (failure.value.hint or "")
    assert stopped == [True]


@pytest.mark.parametrize("urls", [[], [URL], ["about:blank", URL]])
def test_missing_or_manually_selected_targets_are_never_reused_or_closed(monkeypatch, urls):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    pages = [Page() for _ in urls]
    for page, url in zip(pages, urls, strict=True):
        page.url = url
    context = SimpleNamespace(pages=pages, new_page=lambda: pytest.fail("no surprise tab"))
    browser = SimpleNamespace(contexts=[context])
    stopped = _fake_playwright(monkeypatch, lambda *a, **kw: browser)
    with pytest.raises(DeviceError) as failure:
        PlaywrightExtensionLauncher().launch(PlaywrightExtensionOptions(profile="Default", url=URL))
    assert failure.value.code == "web_extension_tab_missing"
    assert [page.url for page in pages] == urls
    assert not any(page.closed for page in pages)
    assert stopped == [True]


def test_ownership_checked_again_after_the_initial_resize(monkeypatch):
    page = Page()

    def change(script, *, timeout):
        page.url = "https://example.test/other"
        return SimpleNamespace(dispose=lambda: None)

    monkeypatch.setattr(page, "wait_for_function", change)
    browser = SimpleNamespace(contexts=[SimpleNamespace(pages=[page])])
    _fake_playwright(monkeypatch, lambda *a, **kw: browser)
    with pytest.raises(DeviceError) as failure:
        PlaywrightExtensionLauncher().launch(PlaywrightExtensionOptions(profile="Default", url=URL))
    assert failure.value.code == "web_extension_tab_missing"
    assert page.url == "https://example.test/other"
    assert not page.closed


def test_suspended_animation_clock_cannot_block_navigation(monkeypatch):
    page = Page()

    def suspended(script, *, timeout):
        assert 0 < timeout <= 300
        raise TimeoutError("no animation frames")

    monkeypatch.setattr(page, "wait_for_function", suspended)
    browser = SimpleNamespace(contexts=[SimpleNamespace(pages=[page])])
    _fake_playwright(monkeypatch, lambda *a, **kw: browser)
    sys.modules["playwright.sync_api"].TimeoutError = TimeoutError
    connection = PlaywrightExtensionLauncher().launch(
        PlaywrightExtensionOptions(profile="Default", url=URL)
    )
    try:
        assert page.url == URL
    finally:
        connection.close()


def test_failed_navigation_closes_the_original_blank_tab(monkeypatch):
    page = Page()

    def navigation_timeout(url, **options):
        raise TimeoutError("page took too long")

    monkeypatch.setattr(page, "goto", navigation_timeout)
    browser = SimpleNamespace(contexts=[SimpleNamespace(pages=[page])])
    stopped = _fake_playwright(monkeypatch, lambda *a, **kw: browser)
    with pytest.raises(DeviceError, match="page took too long"):
        PlaywrightExtensionLauncher().launch(PlaywrightExtensionOptions(profile="Default", url=URL))
    assert page.closed
    assert stopped == [True]


@pytest.mark.parametrize("connected", [True, False])
def test_a_lost_page_does_not_redirect_actions_or_close_a_lookalike(monkeypatch, connected):
    monkeypatch.setenv(TOKEN_ENV, "secret")
    page, other = Page(), Page()
    other.url = URL
    context = SimpleNamespace(pages=[page])
    browser = SimpleNamespace(contexts=[context], is_connected=lambda: connected)
    stopped = _fake_playwright(monkeypatch, lambda *a, **kw: browser)
    connection = PlaywrightExtensionLauncher().launch(
        PlaywrightExtensionOptions(profile="Default", url=URL)
    )
    clicks = []

    def lose_target(*args):
        clicks.append(args)
        page.closed = True
        context.pages = [other]
        raise RuntimeError("detached from target")

    monkeypatch.setattr(page, "mouse", SimpleNamespace(click=lose_target), raising=False)
    with pytest.raises(DeviceError) as failure:
        connection.click(40, 50)
    code = "web_target_closed" if connected else "web_extension_disconnected"
    assert failure.value.code == code
    assert "last action" in failure.value.hint
    assert failure.value.to_dict()["error"]["retry_safe"] is False
    with pytest.raises(DeviceError) as later:
        connection.screenshot_png()
    assert later.value.code == code
    assert len(clicks) == 1
    result = connection.session_finish("s1")
    assert result["detached"] and "unconfirmed" in result["detail"]
    assert not other.closed and not other.captures
    assert stopped == [True]


@pytest.fixture
def extension_session(monkeypatch):
    # A new Playwright handle does not necessarily mean a new document.
    page, replacement = Page(), Page()
    replacement.url = URL
    page.identity = replacement.identity = "original"
    probes = []

    def identity(target):
        probes.append(target)
        return target.identity

    monkeypatch.setattr(playwright_extension, "document_identity", identity)
    monkeypatch.setattr(web_extension_document, "document_identity", identity)
    def fake_read(obj, method, *args):
        return getattr(obj, method)(*args)

    monkeypatch.setattr(web_extension_document, "read", fake_read)
    monkeypatch.setattr(web_tools, "_read", fake_read)
    context = SimpleNamespace(pages=[page])
    browser = SimpleNamespace(contexts=[context], is_connected=lambda: True)
    _fake_playwright(monkeypatch, lambda *args, **kwargs: browser)
    connection = PlaywrightExtensionLauncher().launch(PlaywrightExtensionOptions("Default", URL))
    try:
        assert connection.viewport_size() == (320, 240)
        assert probes == [page]
        yield connection, context, page, replacement, probes
    finally:
        connection.close()


def test_detach_in_a_read_recovers_only_the_same_document(extension_session, monkeypatch):
    connection, context, page, replacement, probes = extension_session
    original_id = connection._page_id(page)
    waits = []

    def lose_handle(*args):
        page.closed = True
        context.pages = []
        raise RuntimeError("target detached")

    def reannounce(event, timeout):
        waits.append((event, timeout))
        context.pages = [replacement]

    context.wait_for_event = reannounce
    monkeypatch.setattr(page, "evaluate", lose_handle)
    with read_budget.activate(read_budget.ReadBudget(time.monotonic() + 0.4, time.monotonic)):
        assert connection.viewport_size() == (320, 240)
    assert len(waits) == 1 and waits[0][0] == "page" and 0 < waits[0][1] <= 400
    assert connection._page_id(replacement) == original_id
    assert connection.viewport_size() == (320, 240)
    assert probes == [page, replacement]
    log = connection.diagnostics(limit=10, kinds=["browser_reattached"], since_ms=None)
    assert len(log["events"]) == 1
    assert connection.session_finish("s")["tab_close_confirmed"] is True
    assert replacement.closed


def test_observed_dialog_is_evidence_only_after_detach(extension_session):
    connection, context, page, _, _ = extension_session
    connection._route_clicked = True
    connection._last_input = time.monotonic()
    connection._main_frame_observed(page, {"modal": True, "nodes": [{"text": "Private"}]})
    page.listeners["frameattached"](object())
    page.closed = True
    context.pages = []
    page.listeners["close"]()
    context.wait_for_event = lambda *a, **kw: None
    with pytest.raises(TargetClosedError, match="observed an open dialog") as err:
        connection.snapshot()
    assert err.value.code == "web_target_closed"
    assert "unverified" in err.value.message and "Do not repeat" in err.value.hint
    assert "another extension" in err.value.hint and err.value.retry_safe is False
    log = connection.diagnostics(limit=10, kinds=["dialog_observed", "browser_detached"], since_ms=None)
    assert [item["kind"] for item in log["events"]] == ["dialog_observed", "browser_detached"]
    assert "Private" not in str(log)
    assert not connection.session_finish("s")["tab_close_confirmed"]


def test_frame_drop_before_input_cannot_authorize_a_replacement_or_native_access(extension_session):
    connection, context, page, _, _ = extension_session
    page.listeners["frameattached"](object())
    page.closed = True
    context.pages = []
    page.listeners["close"]()
    context.wait_for_event = lambda *a, **kw: None
    connection._desktop = SimpleNamespace(
        bound=True, active=False, activate=lambda *a, **kw: pytest.fail("no click"),
    )
    connection._reconnect = lambda timeout: pytest.fail("no verified route")
    with pytest.raises(TargetClosedError) as err:
        connection.snapshot()
    assert err.value.code == "web_target_closed" and "another extension" in err.value.hint
    assert not connection._frame_drop
    event, = connection.diagnostics(limit=1, kinds=["browser_detached"], since_ms=None)["events"]
    assert event["after_frame"] and not event["click_confirmed"]


def test_busy_document_can_be_pinned_on_first_successful_dom_read(extension_session, monkeypatch):
    connection, context, page, replacement, _ = extension_session
    connection._identity = None
    connection._identity_pending = True
    results = iter([None, page.identity])
    monkeypatch.setattr(playwright_extension, "document_identity", lambda page: next(results))
    for _ in range(3):
        assert connection.viewport_size() == (320, 240)
    assert connection._identity is None
    connection._main_frame_observed(page, {"nodes": []})
    page.closed = True
    context.pages = [replacement]
    assert connection.viewport_size() == (320, 240)
    assert connection._page is replacement


@pytest.mark.parametrize("route", ["", "section", "section#tab"])
@pytest.mark.parametrize("notified", [False, True])
def test_verified_history_edit_during_detach_keeps_one_page(extension_session, route, notified):
    connection, context, page, replacement, probes = extension_session
    logical_id = connection._page_id(page)
    if notified:
        page.listeners["framenavigated"](page.main_frame)
    page.closed = True
    replacement.url = URL + route
    context.pages = [replacement]
    assert connection.viewport_size() == (320, 240)
    assert connection._page_id(replacement) == logical_id
    assert connection._page is replacement
    assert probes == [page, replacement]
    assert connection.session_finish("s")["tab_close_confirmed"] is True


@pytest.mark.parametrize("reason", ["copy", "popup", "multiple", "moved", "gone", "navigating", "origin"])
def test_recovery_refuses_ambiguous_or_unproved_targets(extension_session, reason):
    connection, context, page, replacement, probes = extension_session
    context.pages = [replacement]
    waits = []

    def missing(event, timeout):
        waits.append(timeout)
        raise TimeoutError

    if reason == "copy":
        replacement.identity = "new document at the same address"
    elif reason == "popup":
        replacement.opener = lambda: page
    elif reason == "multiple":
        context.pages.append(Page())
    elif reason == "moved":
        replacement.url += "other"
        replacement.identity = "new document"
    elif reason == "origin":
        replacement.url = "https://other.example.test/"
    elif reason == "gone":
        context.pages = []
        context.wait_for_event = missing
    else:
        page.listeners["framenavigated"](page.main_frame)
        replacement.identity = "page replaced at the original address"
    page.closed = True
    for _ in range(2):
        with pytest.raises(TargetClosedError) as failure:
            connection.screenshot_png()
        assert failure.value.retry_safe is False
    assert probes == ([page, replacement] if reason in {"copy", "moved", "navigating"} else [page])
    if reason == "gone":
        assert len(waits) == 2 and 0 < waits[1] <= 200
    else:
        assert not waits
    assert connection.session_finish("s")["tab_close_confirmed"] is False
    assert not replacement.captures and not replacement.closed


def test_late_announcement_requires_a_passive_read_and_original_document(extension_session):
    connection, context, page, replacement, _ = extension_session
    page.closed = True
    context.pages = []
    context.wait_for_event = lambda *a, **kw: None
    with pytest.raises(TargetClosedError) as lost:
        connection.viewport_size()
    assert lost.value.retry_safe is False
    assert "before session finish" in lost.value.hint
    assert "start a new session at the page that follows" in lost.value.hint
    replacement.url = URL + "section"
    context.pages = [replacement]
    sent = []
    replacement.keyboard = SimpleNamespace(press=sent.append)
    with pytest.raises(TargetClosedError):
        connection.press("Enter")
    assert not sent
    assert connection.viewport_size() == (320, 240)
    assert connection._page is replacement
    assert not sent


def test_late_announcement_of_a_new_document_is_terminal(extension_session):
    connection, context, page, replacement, _ = extension_session
    page.closed = True
    context.pages = []
    context.wait_for_event = lambda *a, **kw: None
    with pytest.raises(TargetClosedError):
        connection.viewport_size()
    context.pages = [replacement]
    replacement.identity = "different document"
    with pytest.raises(TargetClosedError):
        connection.viewport_size()
    replacement.identity = page.identity
    with pytest.raises(TargetClosedError):
        connection.viewport_size()
    assert not replacement.captures


def test_identity_refreshes_only_on_top_level_navigation(extension_session):
    connection, context, page, replacement, probes = extension_session
    page.listeners["framenavigated"](object())
    connection.viewport_size()
    assert probes == [page]
    page.identity = "new document"
    page.listeners["framenavigated"](page.main_frame)
    connection.viewport_size()
    assert probes == [page, page]
    page.closed = True
    context.pages = [replacement]
    with pytest.raises(TargetClosedError):
        connection.viewport_size()


def test_queued_detach_is_drained_before_the_next_input(extension_session):
    connection, context, page, replacement, _ = extension_session
    inputs = []

    def pump(ms):
        assert ms == 0
        page.closed = True
        context.pages = [replacement]
        raise RuntimeError("detach queued during image encoding")

    page.wait_for_timeout = pump
    page.keyboard = SimpleNamespace(press=lambda *_: pytest.fail("used retired page"))
    replacement.keyboard = SimpleNamespace(press=inputs.append)
    connection.press("Escape")
    assert inputs == ["Escape"]


def test_context_destruction_can_precede_the_close_event(extension_session):
    connection, context, page, replacement, _ = extension_session
    waits = []

    def destroyed(*args):
        raise RuntimeError("execution context destroyed")

    def on_close(event, timeout):
        waits.append((event, timeout))
        page.closed = True
        context.pages = [replacement]

    page.evaluate = destroyed
    page.wait_for_event = on_close
    assert connection.viewport_size() == (320, 240)
    assert waits == [("close", 40)]


def test_preparation_interrupted_before_dispatch_requests_a_fresh_lookup(extension_session):
    from android_ui_analyser.errors import TargetChangedBeforeInput

    connection, context, page, replacement, _ = extension_session

    def destroyed(*args):
        page.closed = True
        context.pages = [replacement]
        raise RuntimeError("execution context destroyed")

    page.evaluate = destroyed
    with pytest.raises(TargetChangedBeforeInput, match="No input"):
        connection.click_element(object(), 8, 8)
    assert connection._page is replacement


def test_resample_only_when_a_dialog_first_appears(extension_session, monkeypatch):
    connection, _, page, _, _ = extension_session
    responses = iter([False, True, True, True, False])
    samples, waits = [], []

    def sample(self):
        self._modal_visible = next(responses)
        samples.append(self._modal_visible)
        return str(len(samples))

    monkeypatch.setattr(web_tools.PlaywrightConnection, "snapshot", sample)
    page.wait_for_timeout = waits.append
    assert connection.snapshot() == "1"
    assert connection.snapshot() == "3"
    assert connection.snapshot() == "4"
    assert connection.snapshot() == "5"
    assert len(waits) == 1 and 0 < waits[0] <= 200


def test_key_in_flight_is_never_replayed(extension_session):
    connection, context, page, replacement, _ = extension_session
    inputs = []

    def lose_reply(key):
        inputs.append(key)
        page.closed = True
        context.pages = [replacement]
        raise RuntimeError("lost reply")

    page.keyboard = SimpleNamespace(press=lose_reply)
    replacement.keyboard = SimpleNamespace(press=inputs.append)
    with pytest.raises(TargetClosedError):
        connection.press("Enter")
    assert inputs == ["Enter"]


@pytest.mark.parametrize("received", [False, True])
def test_detach_inside_click_requires_one_delivery_receipt(extension_session, monkeypatch, received):
    connection, context, page, replacement, _ = extension_session
    clicks, checks = [], []

    def click(**kwargs):
        clicks.append(kwargs)
        page.closed = True
        context.pages = [replacement]
        raise RuntimeError("lost reply")

    def receipt(candidate, nonce):
        checks.append((candidate, nonce))
        return received

    monkeypatch.setattr(playwright_extension, "watch_click", lambda *args: "receipt")
    monkeypatch.setattr(playwright_extension, "received_click", receipt)
    target = SimpleNamespace(click=click)

    def dispatch():
        connection._click_target(target, {"x": 20, "y": 8})

    if received:
        connection._call(dispatch)
    else:
        with pytest.raises(web_tools.UnconfirmedClick) as failure:
            connection._call(dispatch)
        assert failure.value.retry_safe is False
    assert checks == [(replacement, "receipt")]
    assert len(clicks) == 1


def test_failed_manual_tab_cleanup_is_reported_without_holding_the_lease(monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    page = Page()
    browser = SimpleNamespace(contexts=[SimpleNamespace(pages=[page])])
    stopped = _fake_playwright(monkeypatch, lambda *a, **kw: browser)
    connection = PlaywrightExtensionLauncher().launch(
        PlaywrightExtensionOptions(profile="Default", url=URL)
    )

    def close_failed():
        raise RuntimeError("no debugger")

    monkeypatch.setattr(page, "close", close_failed)
    result = connection.session_finish("s1")
    assert result["detached"] and "Check Chrome" in result["detail"]
    assert result["tab_close_confirmed"] is False
    assert stopped == [True]


def test_existing_chrome_drives_the_extension_tab_through_the_engine(tmp_path):
    connection = FakeConnection()
    launcher = FakeLauncher(connection)
    config = _config(tmp_path, chrome_profile="Profile 1")
    platform = WebPlatform(config, extension_launcher=launcher)
    platform.options = platform.validate_options(config.platform_options("web"))
    engine = Engine(config, platform=platform)
    try:
        assert platform.list_targets()[0].target_id == ATTACHED_TARGET_ID
        assert not platform.supports("browser.storage")
        assert engine.tap(selector={"rid": "submit"}, observe=False).ok
        assert ("click", 100, 185) in connection.calls
        assert launcher.calls[0].profile == "Profile 1"
        assert launcher.calls[0].url == URL
    finally:
        engine.close()


def test_the_profile_defaults_to_default_and_only_matters_for_existing_chrome(tmp_path):
    platform = PlatformFactory(_config(tmp_path)).create("web")
    assert platform.options["chrome_profile"] == "Default"

    with pytest.raises(ConfigError, match="profile folder name"):
        platform.validate_options({"connection": "existing-chrome", "chrome_profile": "a/b"})
    # A profile kept in the user's config must not break sessions that launch a browser.
    assert "chrome_profile" not in platform.validate_options({"chrome_profile": "Profile 1"})


def test_doctor_suggests_installing_the_extension(tmp_path, monkeypatch):
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    platform = PlatformFactory(_config(tmp_path)).create("web")
    check = platform.doctor_checks()["chrome_extension"]
    assert "'Default'" in check["detail"]
    assert INSTALL_URL in check["hint"]
    assert TOKEN_ENV in check["hint"]


def test_the_install_command_points_to_the_web_store():
    import json

    from typer.testing import CliRunner

    from android_ui_analyser.cli import app

    result = CliRunner().invoke(app, ["browser", "extension", "install", "--no-open"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["install_url"] == INSTALL_URL
    assert payload["opened"] is False


def test_stalled_font_is_an_unavailable_image_without_losing_the_tab(monkeypatch):
    from android_ui_analyser.errors import ScreenNotDrawnError

    page = Page()
    context = SimpleNamespace(pages=[page])
    _fake_playwright(monkeypatch, lambda *a, **kw: SimpleNamespace(contexts=[context]))
    sys.modules["playwright.sync_api"].TimeoutError = TimeoutError
    monkeypatch.setattr(playwright_extension.sys, "platform", "linux")
    connection = PlaywrightExtensionLauncher().launch(
        PlaywrightExtensionOptions(profile="Profile 1", url=URL)
    )

    def stall(**kwargs):
        assert kwargs["timeout"] == 600
        raise TimeoutError("fonts pending")

    try:
        monkeypatch.setattr(page, "screenshot", stall)
        with pytest.raises(ScreenNotDrawnError, match="timed out"):
            connection.screenshot_png()
        assert not page.closed
    finally:
        connection.close()


@pytest.mark.parametrize("connection", ["existing-chrome", "existing-cdp", "isolated"])
@pytest.mark.parametrize("opt_in", [False, True])
def test_sampling_an_attached_tab_requires_opt_in(tmp_path, connection, opt_in):
    web = {"connection": connection}
    if connection == "existing-cdp":
        web.update(cdp_endpoint="http://127.0.0.1:9222")
    cfg = Config.model_validate({
        "device": {"platform": "web"},
        "platforms": {"web": web},
        "capture": {"enabled": True, "attached_browser": opt_in},
        "cache": {"dir": str(tmp_path / "cache")},
    })
    platform = WebPlatform(cfg)
    assert platform.allows_automatic_capture() == (opt_in or connection == "isolated")
    assert platform.supports("ui.screenshot")
