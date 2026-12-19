"""One dispatch can wait for its own completed HTTP exchange and console events."""
from __future__ import annotations

import pytest

from android_ui_analyser.platforms.diagnostics import match_browser_event
from test_wait_wall_deadline import Adapter, Runtime, engine

DONE = {
    "kind": "request_finished", "method": "POST", "status": 201,
    "url": "https://example.test/drafts?next=/other", "timestamp_ms": 150,
    "page_id": "page-1", "started_ms": 115,
}


def _match(event, *, by="net", spec="POST /drafts=201", bound=True, **info):
    return match_browser_event(
        {"ok": True, "page_id": "page-1", "events": [event], **info},
        by, spec, since_ms=100, action_bound=bound, ignore_case=False,
    )


@pytest.mark.parametrize("change", [
    {"kind": "response"}, {"kind": "request_failed"}, {"method": "GET"}, {"status": 500},
    {"timestamp_ms": 99}, {"started_ms": 99}, {"page_id": "page-2"},
])
def test_unrelated_or_incomplete_request_cannot_confirm_dispatch(change):
    assert _match({**DONE, **change}) is False


def test_standalone_wait_can_watch_an_existing_response_and_drops_query_values():
    assert _match({**DONE, "started_ms": 99}, bound=False) is True
    assert _match(DONE, spec="/other") is False
    assert _match(DONE, spec="/drafts") is True
    assert _match({**DONE, "started_ms": None}) is None


@pytest.mark.parametrize("flag", ["truncated", "buffer_overflow"])
def test_missing_history_never_proves_absence(flag):
    assert _match(DONE, **{flag: True}) is True
    assert _match(DONE, spec="/missing", **{flag: True}) is None
    assert _match(DONE, by="log", spec="missing", **{flag: True}) is None


class EventAdapter(Adapter):
    capabilities = Adapter.capabilities | {"browser.diagnostics"}


class EventRuntime(Runtime):
    truncated = False

    def __init__(self):
        super().__init__()
        self.windows = []

    def browser_diagnostics_clear(self):
        raise AssertionError("a passive check must not clear events")

    def browser_diagnostics_mark(self, *args, **kwargs):
        raise AssertionError("a new marker would lose events during dispatch")

    def browser_diagnostics(self, *, since_ms, limit, kinds):
        self.windows.append(since_ms)
        return {
            "ok": True, "page_id": "page-1", "truncated": self.truncated,
            "events": [
                DONE,
                {"page_id": "page-1", "kind": "console", "timestamp_ms": 130, "message": "Sent"},
            ],
        }


def test_one_window_per_poll_includes_events_emitted_before_click_return():
    runtime = EventRuntime()
    eng = engine(runtime, adapter=EventAdapter)
    eng._last_action_started_epoch_ms = 100
    try:
        result = eng.await_predicate(
            "log:sent,net:POST /drafts=201", ignore_case=True, adopt_action=True,
            observe=False, timeout_ms=500,
        )
        assert result.ok and result.await_outcome == "satisfied"
        assert runtime.windows == [100]
        later = eng.await_predicate("log:Sent", timeout_ms=0)
        assert not later.ok
        assert runtime.windows[-1] > 150
    finally:
        eng.close()


def test_dropped_events_are_unconfirmed_even_for_a_negative_term():
    runtime = EventRuntime()
    runtime.truncated = True
    eng = engine(runtime, adapter=EventAdapter)
    try:
        result = eng.await_predicate("!net:GET /missing=200", timeout_ms=0)
        assert not result.ok
        assert result.await_terms[0]["evidence"] == "unconfirmed"
        assert result.await_terms[0]["present"] is None
    finally:
        eng.close()


def test_no_browser_or_proxy_is_needed_for_ordinary_ui_terms():
    runtime = Runtime()
    eng = engine(runtime)
    try:
        assert eng.await_predicate("text:Ready", timeout_ms=100).ok
    finally:
        eng.close()


def test_real_event_wait_uses_the_body_completion_and_the_click_window(tmp_path):
    """Headers arrive before the test lets the server complete its body."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread

    from android_ui_analyser.config import Config
    from android_ui_analyser.engine import Engine
    from android_ui_analyser.errors import DeviceError

    pytest.importorskip("playwright.sync_api")
    release = Event()
    headers = Event()
    writes = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/drafts?"):
                writes.append("write")
                self.send_response(201)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"O")
                self.wfile.flush()
                headers.set()
                if release.wait(timeout=5):
                    self.wfile.write(b"K")
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"""<button id="submit">Save</button><p id="result">Ready</p>
                <script>
                submit.onclick=async()=>{
                  console.log('Submitting draft')
                  const res=await fetch('/drafts?token=omitThisValue')
                  result.textContent=(await res.text())==='OK'?'Saved':'Failed'
                }
                </script>""")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    cfg = Config.model_validate({
        "device": {"platform": "web"},
        "platforms": {"web": {"url": f"http://127.0.0.1:{server.server_port}/"}},
        "cache": {"dir": str(tmp_path / "cache")},
        "lease": {"registry_dir": str(tmp_path / "leases")},
        "memory": {"enabled": False}, "capture": {"enabled": False},
        "teardown": {"enabled": False}, "ocr": {"enabled": False},
        "output": {"with_image": False}, "perf": {"auto_daemon": False},
    })
    eng = Engine(cfg)
    active = False
    try:
        try:
            eng.session_start("Verify save completion", provision_target=False)
            active = True
        except DeviceError as exc:
            if "Executable doesn't exist" in str(exc) or exc.code == "web_driver_missing":
                pytest.skip("Chromium is unavailable")
            raise
        frame = eng.analyze(source="hierarchy", with_image=False)
        target = next(row.handle for row in frame.elements if row.resource_id == "submit")
        assert target
        assert eng.tap(target, observe=True, _await_arrival=True).ok
        assert headers.wait(2)
        assert eng.await_predicate(
            "log:Submitting draft", timeout_ms=1000, adopt_action=True,
        ).ok
        assert not eng.await_predicate(
            "net:GET /drafts=201", timeout_ms=120, adopt_action=True,
        ).ok
        # Recheck the same dispatch after actually finishing its body.
        release.set()
        result = eng.await_predicate(
            "net:GET /drafts=201,text:Saved", timeout_ms=2500, poll_ms=50, observe=True,
            adopt_action=True,
        )
        assert result.ok and result.await_outcome == "satisfied"
        assert writes == ["write"]
        events = eng.browser_logs(kinds=("request_finished",))
        assert any(row["status"] == 201 for row in events["events"])
        assert "omitThisValue" not in str(events)
        assert "omitThisValue" not in str(result.observation.meta.browser_diagnostics)
    finally:
        release.set()
        if active:
            eng.session_finish(allow_incomplete=True)
        eng.close()
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)
