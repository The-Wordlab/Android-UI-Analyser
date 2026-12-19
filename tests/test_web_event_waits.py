"""One dispatch can wait for its own completed HTTP exchange and console events."""
from __future__ import annotations

import pytest

from android_ui_analyser.platforms.diagnostics import match_browser_event
from test_wait_wall_deadline import REAL_WAIT_MS, Adapter, Runtime, engine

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


@pytest.mark.parametrize("poll_ms,expected", [(500, 30), (82, 82)])
def test_direct_event_wait_checks_early_and_honors_custom_poll(monkeypatch, poll_ms, expected):
    class Later(EventRuntime):
        def browser_diagnostics(self, **kw):
            events = super().browser_diagnostics(**kw)
            if len(self.windows) == 1:
                events["events"] = []
            return events

    runtime = Later()
    eng = engine(runtime, adapter=EventAdapter)
    eng._last_action_started_epoch_ms = 100
    waits = []
    monkeypatch.setattr(eng.platform, "direct_arrival_wait", True)
    monkeypatch.setattr(eng, "_sleep_between_polls", lambda ms, deadline: waits.append(ms))
    try:
        result = eng.await_predicate(
            "log:Sent,net:POST /drafts=201", adopt_action=True,
            observe=False, timeout_ms=1000, poll_ms=poll_ms,
        )
        assert result.ok and waits == [expected]
        assert runtime.windows == [100, 100]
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


@pytest.mark.parametrize("observe", [False, True])
def test_no_browser_or_proxy_is_needed_for_ordinary_ui_terms(observe):
    runtime = Runtime()
    eng = engine(runtime)
    try:
        result = eng.await_predicate(
            "text:Ready", timeout_ms=REAL_WAIT_MS, observe=observe, hierarchy_only=True,
        )
        assert result.ok and result.await_outcome == "satisfied"
        if observe:
            assert result.observation is not None
            assert result.observation.elements[0].text == "Ready"
    finally:
        eng.close()
