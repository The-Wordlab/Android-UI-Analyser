"""Live owned browsers only. No account, external network or installed browser profile."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from android_ui_analyser import mcp_server
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import DeviceError
from android_ui_analyser.platforms.web_tools import PlaywrightLauncher, WebLaunchOptions
from test_web_platform import _adapter, _config

_PAGE = b"""<!doctype html><meta charset=utf-8><title>Browsing</title>
<style>button,a,select{display:block;padding:9px;margin:6px}</style>
<main id=root></main>
<dialog id=sheet><b id=sheetName></b><button>Close</button></dialog>
<script>
let hits = [];
function show() {
  if (location.pathname == '/') {
    root.innerHTML = '<h1>Home</h1><a href="/news">News</a><a href="/books">Books</a>'
      + '<button onclick="popup(1)">First</button><button onclick="popup(2)">Second</button>'
      + '<button onclick="catalog()">Catalog</button><button onclick="directory()">Directory</button>'
      + '<button onclick="replace()">Change view</button><form><button>Lookup</button></form>';
  } else {
    root.innerHTML = '<h1>'+location.pathname.slice(1)+' overview</h1><button>Highlights</button>';
  }
}
function popup(n) { sheetName.textContent = 'Sheet ' + n; sheet.showModal() }
function replace() { history.replaceState(null, '', '/replaced'); show() }
function catalog() {
  setTimeout(() => root.innerHTML = '<h1>Catalog</h1><button onclick="filterNow()">Filter</button>', 230)
}
function filterNow() {
  setTimeout(() => root.innerHTML = '<h1>Options</h1><button onclick="pick()">Featured</button>', 170)
}
function pick() { root.innerHTML = '<h1>Filtered</h1><button>Popular</button>' }
function directory() {
  root.innerHTML = '<h1>Directory</h1><select id=region aria-label=Region onchange="message.textContent=this.value">'
  + '<option>All</option><option>North</option></select><p id=message>Waiting</p>';
}
document.addEventListener('click', e => {
  hits.push(e.target.textContent);
  if(e.target.tagName === 'A') {
    e.preventDefault(); history.pushState(null, '', e.target.href); show()
  }
});
window.addEventListener('popstate', show);
show();
</script>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/html")
        self.end_headers()
        self.wfile.write(_PAGE)

    def log_message(self, *args):
        pass


@pytest.fixture(params=["chromium", "firefox", "webkit"])
def site(tmp_path, request):
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/"
        try:
            try:
                conn = PlaywrightLauncher().launch(url, WebLaunchOptions(browser=request.param))
            except DeviceError as exc:
                if exc.code == "web_driver_missing" or "Executable doesn't exist" in str(exc):
                    pytest.skip(f"Playwright {request.param} unavailable")
                raise
            engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, conn))
            try:
                engine.session_start("Compare the news and books and check featured items")
                yield engine, conn, url
            finally:
                engine.close()
        finally:
            server.shutdown()


def test_compare_route_and_modal_and_refuse_unproven_return(site):
    engine, conn, _ = site
    for targets, key, titles in [
        (["News", "Books"], "back", ["news overview", "books overview"]),
        (["First", "Second"], "escape", ["Sheet 1", "Sheet 2"]),
    ]:
        result = engine.session_walk(targets, compare=True, with_image=False)
        assert result["status"] == "compared", result
        assert [r["action"] for r in result["steps"]] == ["open", key] * 2
        for row, title in zip(result["steps"][::2], titles, strict=True):
            assert title in row["appeared"]
        assert all(r["status"] == "restored" for r in result["steps"][1::2])
        assert [row["unique_labels"] for row in result["comparison"]] == [[s] for s in titles]
        assert result["observation_contract"]["reusable"]
        assert "overview" not in result
    bad = engine.session_walk(["News", "Lookup"], compare=True)
    assert bad["reason"] == "unsafe_context" and not bad["steps"]
    result = engine.session_walk(["Change view", "Books"], compare=True, with_image=False)
    assert result["reason"] == "return_not_proven"
    assert conn._call(lambda: conn._page.evaluate("() => hits")) == [
        "News", "Books", "First", "Second", "Change view",
    ]


def test_safety_facts_checked_again_after_the_screen_is_bound(site, monkeypatch):
    engine, conn, _ = site

    def change_link(attr):
        conn._call(lambda: conn._page.evaluate(
            "(attr) => document.querySelector('a').setAttribute(...attr)", attr,
        ))

    for pair in [
        ["href", "/accounts/log%2Dout"], ["href", "/?action=delete"],
        ["href", "https://example.test/"], ["target", "_blank"], ["ping", "/ping"],
    ]:
        change_link(pair)
        refused = engine.session_walk(["Books", "News"], compare=True)
        assert refused["reason"] == "unsafe_context" and not refused["steps"]
        conn._call(lambda: conn._page.evaluate("show()"))

    # Change only a non-visual fact after the final resolution, before the live hit test.
    click = conn.click_element

    def changed(*args):
        change_link(["href", "/signout"])
        return click(*args)

    monkeypatch.setattr(conn, "click_element", changed)
    refused = engine.session_walk(["News", "Books"], compare=True)
    assert refused["reason"] == "unsafe_action_target", refused.get("reason")
    assert not refused["observation_contract"]["reusable"]
    assert conn._call(lambda: conn._page.evaluate("() => hits")) == []


def test_compact_mcp_one_request_and_explicit_failure(site):
    engine, conn, url = site
    server = mcp_server.build_server(engine, tool_profile="web-compact")

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            response = await client.call_tool("session_walk", {
                "steps": ["Catalog", "Filter", {"target": "Featured", "until": "text:Filtered"}],
                "with_image": True,
            })
            assert not response.isError, response.content[0]
            result = json.loads(response.content[0].text)
            assert result["status"] == "verified", result
            assert len(response.content) == 2 and response.content[1].type == "image"
            assert result["observation_contract"]["readiness"] == "ready"
            assert result["overview"]["steps"] == [1, 2, 3]
            assert all(Path(r["meta"]["raw_image"]).is_file() for r in result["steps"])
            assert conn._call(lambda: conn._page.evaluate("() => hits")) == [
                "Catalog", "Filter", "Featured",
            ]
            conn._call(lambda: conn._page.goto(url))
            failed = await client.call_tool(
                "session_walk", {"steps": ["Catalog", "Absent"], "with_image": False},
            )
            assert failed.isError and len(failed.content) == 1
            result = json.loads(failed.content[0].text)
            assert result["reason"] == "condition_unmet"
            assert result["steps"][0]["expected"] == "text:Absent"
            assert result["observation_contract"]["readiness"] == "unmet"
            assert "overview" not in result and "meta" not in result["steps"][0]
            assert not result["retry_safe"] and not result["ok"]
            assert conn._call(lambda: conn._page.evaluate("() => hits")) == ["Catalog"]
            conn._call(lambda: conn._page.goto(url))
            result = engine.session_walk([
                "Directory", {"target": "rid:region", "option": "North", "until": "text:North"},
            ], with_image=False)
            assert result["status"] == "verified", result
            assert conn._call(lambda: conn._page.evaluate("() => region.value")) == "North"

    anyio.run(run)
