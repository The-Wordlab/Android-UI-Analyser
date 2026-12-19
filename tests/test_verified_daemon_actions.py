"""One physical dispatch and its arrival check share one fence and one journal entry."""

from types import SimpleNamespace

import pytest

from android_ui_analyser import daemon, journal
from android_ui_analyser.schema import ActionResult
from test_action_until_predicate import _screen_with


class Receiver:
    def __init__(self):
        self.events = []

    def begin_device_use(self):
        self.events.append("begin")

    def release_device_use(self):
        self.events.append("end")

    def tap(self, **args):
        assert args["_await_arrival"] is True
        self.events.append("tap")
        return ActionResult(action="tap", ok=True, observation_present=False)

    def await_predicate(self, predicate, **args):
        assert args["observe"] and args["adopt_action"]
        self.events.append("await")
        return ActionResult(
            action="await",
            ok=True,
            await_outcome="satisfied",
            observation_present=True,
            observation=_screen_with("Saved"),
        )


@pytest.mark.parametrize(
    "bad",
    [
        {"until": ""},
        {"until": "!text:Ready"},
        {"until": "broken"},
        {"until": "net:=200"},
        {"until": "net:POST /drafts=OK"},
        {"until_timeout": 0},
        {"until_poll": -1},
        {"until_poll": True},
        {"args": {"observe": False}},
        {"args": {"_await_arrival": False}},
    ],
)
def test_bad_predicates_and_bounds_never_dispatch(bad):
    receiver = Receiver()
    req = {"cmd": "verify_tap", "args": {"element_id": 1}, "until": "text:Saved", **bad}
    reply = daemon.dispatch(receiver, req)
    assert not reply["ok"] and reply["error"]["code"] == "usage"
    assert "tap" not in receiver.events


def test_native_verified_action_returns_adopted_contract_inside_one_fence():
    receiver = Receiver()
    reply = daemon.dispatch(
        receiver,
        {
            "cmd": "verify_tap",
            "args": {"element_id": 1},
            "until": "text:Saved",
            "compact": True,
        },
    )
    assert receiver.events == ["begin", "tap", "await", "end"]
    assert reply["ok"] and reply["result"]["action"] == "tap"
    assert reply["result"]["observation"]["elements"][0]["text"] == "Saved"
    assert reply["result"]["observation_contract"]["readiness"] == "ready"


@pytest.mark.parametrize("op,field", [("input", "text"), ("select_option", "value"), ("select_option", "label")])
def test_native_verified_input_has_normal_input_journal_privacy(tmp_path, op, field):
    from conftest import make_config

    cfg = make_config()
    cfg.cache.dir = str(tmp_path)
    engine = SimpleNamespace(config=cfg)
    value = "fictional-private-value"
    daemon._journal_dispatch(
        engine,
        {"cmd": "verify_" + op, "args": {field: value, "element_id": 1}, "until": "text:" + value},
        {"ok": True, "result": {"ok": True, "action": op, "note": value}},
        duration_ms=80,
    )
    events = journal.read_since(cfg.cache.dir, None)
    assert len(events) == 1 and events[0]["cmd"] == op
    assert value not in str(events)
    assert all(
        value.encode() not in path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()
    )
