"""One caller turn can cover up to four guarded inputs. Fakes use no live device."""

from __future__ import annotations

import threading
from collections import Counter

import pytest

from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import UsageError
from android_ui_analyser.platforms.base import NavigationCheckpoint
from android_ui_analyser.schema import ActionResult
from android_ui_analyser.walk import parse_steps
from conftest import FakeDevice, make_config


def _tree(*titles: str) -> str:
    nodes = "".join(
        f'<node text="{title}" class="android.widget.Button" clickable="true" '
        f'enabled="true" checked="false" bounds="[10,{i * 100 + 10}][300,{i * 100 + 90}]" '
        'package="com.test.app" />'
        for i, title in enumerate(titles)
    )
    return f'<hierarchy rotation="0">{nodes}</hierarchy>'


class Device(FakeDevice):
    home = _tree("Catalog", "Directory")
    changed = False

    def __init__(self):
        super().__init__(hierarchy_xml=self.home, width=360, height=640)
        self.events = []

    def click(self, x, y):
        self.events.append(("tap", x, y))
        self._xml = _tree("Books" if y < 100 else "Locations")

    click_once = click

    def press(self, key):
        self.events.append(("key", key))
        self._xml = _tree("Catalog", "Other") if self.changed else self.home


@pytest.fixture
def host(monkeypatch):
    device = Device()
    config = make_config(memory={"enabled": False}, output={"with_image": False})
    engine = Engine(config, device=device)
    engine.session_start("Open Catalog and check Books")
    device.events.clear()
    # Test the real Android hierarchy, identity, selectors and action dispatch. Static
    # fixture pixels are not an animation clock.
    monkeypatch.setattr(engine, "_await_post_action_ready", lambda **kw: {
        "changed": True, "timeout": False, "via": "hierarchy", "ms": 0, "masked": 0,
    })
    try:
        yield engine, device
    finally:
        engine.close()


@pytest.mark.parametrize("plan,compare", [
    ([], False), (["a"] * 5, False), ("catalog", False), ([{}], False),
    (["ok", {"target": "step", "until": "!text:Busy"}], False),
    (["ok", {"target": "step", "until": "net:GET /x=200"}], False),
    (["ok", {"target": "step", "tap": "other"}], False),
    (["ok", {"target": "step", "option": 2}], False),
    ([{"intent": "Open the catalog"}], False),
    ([{"intent": "Open", "until": "text:New", "target": "Open"}], False),
    (["a"], True), (["a", "b", "c"], True),
    (["a", {"intent": "Books", "until": "text:Books"}], True),
    (["a", {"target": "b", "option": "c"}], True),
])
def test_invalid_tail_is_rejected_before_first_action(plan, compare):
    with pytest.raises(UsageError):
        parse_steps(plan, compare)


def test_native_compare_returns_only_live_handles_and_four_ordered_images(host):
    from pathlib import Path

    engine, device = host
    result = engine.session_walk(["Catalog", "Directory"], compare=True, with_image=True)
    assert result["status"] == "compared", result
    assert device.events == [
        ("tap", 155, 50), ("key", "back"), ("tap", 155, 150), ("key", "back"),
    ]
    rows = result["steps"]
    assert [r["status"] for r in rows] == ["observed", "restored"] * 2
    assert [r["appeared"] for r in rows[::2]] == [["Books"], ["Locations"]]
    assert result["comparison"] == [
        {"choice": 1, "step": 1, "target": "Catalog", "unique_labels": ["Books"]},
        {"choice": 2, "step": 3, "target": "Directory", "unique_labels": ["Locations"]},
    ]
    assert all("id" not in row for row in rows)
    files = {Path(r["meta"]["raw_image"]) for r in rows}
    assert len(files) == 4 and all(p.is_file() for p in files)
    assert Path(result["overview"]["meta"]["raw_image"]).is_file()
    assert result["overview"]["steps"] == [1, 3, 2, 4]
    assert result["recording"]["status"] == "unavailable"
    assert result["observation_contract"]["reusable"]
    assert all(r["id"].startswith("el:") for r in result["observation"]["elements"])


def test_return_drift_stops_before_second_choice(host):
    engine, device = host
    device.changed = True
    result = engine.session_walk(["Catalog", "Directory"], compare=True, with_image=False)
    assert not result["ok"] and not result["retry_safe"]
    assert result["reason"] == "return_mismatch"
    assert len(device.events) == 2
    assert "overview" not in result
    assert not any("meta" in row for row in result["steps"])
    assert "Other" in result["steps"][-1]["appeared"]


@pytest.mark.parametrize("other,reason", [
    ("Delete history", "consequential_target"), ("Sign out", "consequential_target"),
    ("Pay", "consequential_target"), ("Apply", "consequential_target"),
    ("Share", "consequential_target"), ("Send", "consequential_target"),
    ("Save", "consequential_target"), ("Subscribe", "consequential_target"),
    ("Catalog", "ambiguous_target"),
])
def test_preflight_both_choices_and_do_nothing_on_risk(host, other, reason):
    engine, device = host
    device._xml = _tree("Catalog", other)
    result = engine.session_walk(["Catalog", other], compare=True)
    assert result["reason"] == reason
    assert not result["steps"] and not device.events


def test_same_button_named_two_ways_is_one_target(host):
    engine, device = host
    frame = engine.analyze(with_image=False)
    result = engine.session_walk(["Catalog", frame.elements[0].handle], compare=True)
    assert result["reason"] == "same_target"
    assert not device.events


def test_navigation_rejects_loading_and_changed_views(host, monkeypatch):
    engine, device = host
    device._xml = _tree("Catalog", "Loading")
    result = engine.session_walk(["Catalog"])
    assert result["reason"] == "unconfirmed_screen" and not result["steps"]
    device._xml = device.home
    old_target = engine._target

    def change(*args, **kwargs):
        device._xml = _tree("Catalog", "Other")
        return old_target(*args, **kwargs)

    monkeypatch.setattr(engine, "_target", change)
    result = engine.session_walk(["Catalog"])
    assert result["reason"] == "context_changed", result.get("reason")
    assert not result["observation_contract"]["reusable"] and not device.events


def test_missing_result_cannot_replay_or_reuse_old_handles(host, monkeypatch):
    engine, device = host
    def uncertain(*args, **kwargs):
        device.events.append(("unknown",))
        return ActionResult(action="tap", ok=True)

    monkeypatch.setattr(engine, "tap", uncertain)
    result = engine.session_walk(["Catalog", "Directory"], compare=True)
    assert not result["ok"] and result["reason"] == "no_observation"
    assert "observation" not in result and not result["observation_contract"]["reusable"]
    assert device.events == [("unknown",)]


def test_compare_uses_only_the_selected_adapter(monkeypatch):
    from types import SimpleNamespace

    from android_ui_analyser.platforms.base import NormalizedTree
    from android_ui_analyser.schema import Element
    from test_platform_runtime import _NeutralAdapter, _NeutralRuntime

    events = []

    class Target(_NeutralRuntime):
        labels = "Catalog|Directory"

        def dump_hierarchy(self, compressed=False):
            return self.labels

        def click(self, x, y):
            events.append((x, y))
            self.labels = "Books" if y < 100 else "Locations"

        def press(self, key):
            events.append(key)
            self.labels = "Catalog|Directory"

    class Neutral(_NeutralAdapter):
        capabilities = frozenset({"ui.tree", "ui.input"})

        def normalize_tree(self, raw_tree, screen_size, **kwargs):
            return NormalizedTree([
                Element(
                    id=i + 1, type="Button", text=label, clickable=True, enabled=True,
                    bounds=(10, i * 100 + 10, 290, i * 100 + 90), center=(150, i * 100 + 50),
                )
                for i, label in enumerate(raw_tree.split("|"))
            ], app_id="example.app", surface_id="main")

    config = make_config(memory={"enabled": False}, output={"with_image": False},
                         lease={"enabled": False})
    device = Target()
    engine = Engine(config, device=device, platform=Neutral(config))
    state = SimpleNamespace(session_id="test", finished_ms=None, serial=device.serial,
                            platform="neutral", owner=None)
    monkeypatch.setattr(engine, "_session_state", lambda *args: state)
    monkeypatch.setattr(engine, "_await_post_action_ready", lambda **kw: {
        "changed": True, "timeout": False, "via": "hierarchy", "ms": 0, "masked": 0,
    })
    try:
        result = engine.session_walk(["Catalog", "Directory"], compare=True)
        assert result["status"] == "compared", (result.get("reason"), events)
        assert events == [(150, 50), "back", (150, 150), "back"]
        with pytest.raises(UsageError, match="native option"):
            engine.session_walk([{"target": "Catalog", "option": "North"}])
        assert len(events) == 4
    finally:
        engine.close()


def test_history_identity_and_context_before_any_return_key():
    start = NavigationCheckpoint(scope=("app",), location="home", depth=2, entry="origin")
    assert start.return_key(start) is None
    for scope, previous, key in [(("other",), "origin", None), (("app",), "other", None),
                                 (("app",), "origin", "back")]:
        here = NavigationCheckpoint(scope=scope, location="next", depth=3,
                                    entry="new", previous=previous)
        assert here.return_key(start) == key
    assert NavigationCheckpoint(scope=("app",), location="home", depth=2, entry="origin",
                                modal=True).return_key(start) == "escape"


def test_disabled_policy_stops_before_any_input_even_for_later_intent(host):
    engine, device = host
    engine.config.policy.mode = "off"
    with pytest.raises(UsageError, match="advisory"):
        engine.session_walk(["Catalog", {"intent": "Open Books", "until": "text:Title"}])
    assert not device.events


def test_short_job_does_not_store_options_or_intent_in_routine_logs(tmp_path):
    from android_ui_analyser import journal

    secret = "sensitive preference"
    args = {"steps": [
        {"target": "Region", "option": secret},
        {"intent": "Open " + secret, "until": "text:Done"},
    ]}
    assert secret not in str(journal.redact_args(args, cmd="session_walk"))
    assert journal.record(
        cache_dir=tmp_path, serial="fixture", source="mcp", cmd="session_walk", args=args,
        result={"ok": True, "steps": [{"appeared": [secret]}], "observation": {
            "elements": [{"text": secret}],
        }},
    )
    saved = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert saved and all(secret.encode() not in p.read_bytes() for p in saved)


@pytest.mark.parametrize("behavior", ["normal", "late", "stale", "operator_off"])
def test_optional_selector_must_still_pass_guard_after_deciding(host, monkeypatch, behavior):
    from test_functiongemma_engine_policy import _Factory, _Selector

    engine, device = host
    engine.config.policy.mode = "advisory"
    engine.config.policy.candidate_scope = "safe_visible"
    changed = threading.Event()
    release = threading.Event()
    returned = threading.Event()

    def choose(context):
        if behavior == "late":
            release.wait(5)
        if behavior == "stale":
            device._xml = _tree("Catalog", "Other")
        changed.set()
        returned.set()
        return next(c.candidate_id for c in context.candidates if "Catalog" in c.purpose)

    if behavior == "operator_off":
        monkeypatch.setattr(engine.model_control, "intercept_override",
                            lambda: False if changed.is_set() else None)
    selector = _Selector(choose)
    build = engine.factory.build_chain
    monkeypatch.setattr(engine.factory, "build_chain",
                        lambda kind: _Factory(selector).build_chain(kind)
                        if kind == "policy" else build(kind))
    try:
        result = engine.session_walk([{"intent": "Open Catalog", "until": "text:Books"}])
    finally:
        release.set()
    assert returned.wait(1)
    assert selector.select_calls == 1
    if behavior == "normal":
        assert Counter(e[0] for e in device.events) == {"tap": 1}
        assert result["steps"][0]["model_used"]
    else:
        assert result["reason"] == {
            "late": "selection_timeout", "stale": "selection_stale", "operator_off": "policy_handoff",
        }[behavior]
        assert not device.events
