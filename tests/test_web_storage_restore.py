"""First-document and origin guarantees for isolated, dedicated browser state."""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from android_ui_analyser.errors import ConfigError, DeviceError
from android_ui_analyser.platforms.web_storage import load_state, open_with_session, save_state
from android_ui_analyser.platforms.web_tools import PlaywrightLauncher, WebLaunchOptions


def _payload(origin):
    return {
        "format": "aua-web-storage/1",
        "url": origin + "/first",
        "storage_state": {
            "cookies": [],
            "origins": [{"origin": origin, "localStorage": [{"name": "colour", "value": "blue"}]}],
        },
        "session_storage": {"item": "boat"},
    }


def test_dedicated_state_is_private_and_never_overwritten(tmp_path):
    dest = tmp_path / "private" / "state.json"
    payload = _payload("https://fixture.test")
    save_state(dest, payload)
    if os.name == "posix":
        assert dest.stat().st_mode & 0o077 == 0
    with pytest.raises(ConfigError, match="already exists"):
        save_state(dest, {})
    assert json.loads(dest.read_text()) == payload
    route = "https://FIXTURE.test:443/resume"
    state, session, target = load_state(dest, route, startup=True)
    assert (state, session, target) == (payload["storage_state"], {"item": "boat"}, route)
    assert load_state(dest, route, startup=False)[2] == payload["url"]
    plain = tmp_path / "plain.json"
    save_state(plain, state)
    assert load_state(plain, route, startup=True) == (state, {}, route)


@pytest.mark.parametrize("route", [
    "https://other.test/", "http://fixture.test", "https://fixture.test:8443/",
    "https://user@fixture.test", "https://fixture.test\\@other.test",
    "https://fixture.test:invalid", "data:text/html,test",
])
def test_storage_seed_refuses_wrong_or_ambiguous_origins(tmp_path, route):
    path = tmp_path / "state.json"
    save_state(path, _payload("https://fixture.test"))
    with pytest.raises(ConfigError):
        load_state(path, route, startup=True)


@pytest.mark.parametrize("data", [
    {"format": []}, {"url": ""}, {"storage_state": []},
    {"session_storage": {"item": ["not a string"]}},
])
def test_invalid_state_rejected_before_launch(tmp_path, data):
    path = tmp_path / "state.json"
    save_state(path, {**_payload("https://fixture.test"), **data})
    with pytest.raises(ConfigError):
        load_state(path, "https://fixture.test/", startup=True)


def test_registration_removed_even_if_navigation_fails():
    class Page:
        attached = False

        @contextmanager
        def add_init_script(self, *, script):
            self.attached = True
            try:
                yield
            finally:
                self.attached = False

        def goto(self, *args, **kwargs):
            assert self.attached
            raise RuntimeError("navigation failed")

    page = Page()
    with pytest.raises(RuntimeError, match="navigation failed"):
        open_with_session(page, "https://fixture.test/", {"item": "boat"})
    assert not page.attached


@contextmanager
def _site(redirect_to=None):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/redirect" and redirect_to:
                self.send_response(302)
                self.send_header("Location", redirect_to)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"""<!doctype html><p id="proof"></p>
            <script>
              const label = [location.pathname, localStorage.getItem('colour') || 'empty',
                             sessionStorage.getItem('item') || 'empty'];
              document.getElementById('proof').textContent = label.join(' ');
              sessionStorage.removeItem('item');
            </script>""")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize("browser", ["chromium", "firefox", "webkit"])
def test_first_render_uses_saved_tab_state_once_and_only_on_its_origin(browser, tmp_path):
    pytest.importorskip("playwright.sync_api")
    path = tmp_path / "state.json"

    def label():
        nodes = json.loads(conn.snapshot())["nodes"]
        return next(n["text"] for n in nodes if n["resource_id"] == "proof")

    with _site() as other, _site(other + "/elsewhere") as site:
        save_state(path, _payload(site))
        try:
            conn = PlaywrightLauncher().launch(
                site + "/resume", WebLaunchOptions(browser=browser, storage_state=str(path))
            )
        except DeviceError as exc:
            if exc.code == "web_driver_missing" or "Executable doesn't exist" in str(exc):
                pytest.skip(f"Playwright {browser} unavailable")
            raise
        try:
            assert label() == "/resume blue boat"
            conn.reload()
            assert label() == "/resume blue empty"
            conn.storage_import(str(path))
            assert label() == "/first blue boat"
            conn.reload()
            assert label() == "/first blue empty"
            other_path = tmp_path / "other.json"
            save_state(other_path, {**_payload(site), "url": site + "/redirect"})
            conn.storage_import(str(other_path))
            assert label() == "/elsewhere empty empty"
        finally:
            conn.close()
