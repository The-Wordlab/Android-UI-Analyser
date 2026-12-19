"""Native fallback is bound to the area seen before a debugger drop, never an address lookup."""
from __future__ import annotations

import contextlib
import json

import pytest

from android_ui_analyser.element_handles import descriptors
from android_ui_analyser.errors import TargetClosedError, UsageError
from android_ui_analyser.platforms.web_mac_access import MacAccessError
from android_ui_analyser.platforms.web_mac_fallback import ChromeFallback
from android_ui_analyser.platforms.web_tools import UnconfirmedClick
from android_ui_analyser.platforms.web_tree import normalize

URL = "https://example.test/items"


def node(role, *children, title="", **attrs):
    return {"AXRole": role, "AXChildren": list(children), "AXTitle": title, "AXEnabled": True, **attrs}


class Access:
    pool = contextlib.nullcontext

    def __init__(self):
        self.close = node("AXButton", title="Close")
        self.save = node("AXButton", title="Save")
        self.heading = node("AXHeading", title="Choose item")
        self.dialog = node("AXGroup", self.heading, self.close, self.save,
                           AXSubrole="AXApplicationDialog")
        self.secret = node("AXTextField", AXValue="private")
        self.inner = node("AXWebArea", node("AXButton", title="Never read"))
        self.area = node("AXWebArea", self.dialog, self.secret, self.inner, AXURL=URL)
        self.other = node("AXWebArea", AXURL="chrome://other")
        self.top = node("AXWindow", self.area, self.other, AXDocument=URL)
        self.active = True
        self.presses = []
        self.ack = True

    def get(self, item, name):
        if item is self.inner or item is self.secret or item is self.other:
            assert name in {"AXRole", "AXSubrole", "AXURL"}
        return item.get(name)

    def window(self):
        if not self.active:
            raise MacAccessError
        return self.top

    def same(self, a, b):
        return a is b

    def attrs(self, el, names):
        return tuple(self.get(el, key) for key in names)

    def box(self, item):
        return (15, 60, 800, 490) if item is self.area else (36, 90, 100, 72)

    def press(self, item):
        self.presses.append(item)
        return self.ack


@pytest.fixture
def bound():
    native = Access()
    fallback = ChromeFallback(native)
    assert fallback.bind(URL)
    fallback.activate(URL)
    return fallback, native


def inspect(fallback):
    raw = fallback.snapshot()
    assert "private" not in raw and "Never read" not in raw
    return normalize(raw, screen_size=fallback.viewport()).elements


def test_dynamic_content_keeps_only_the_proved_button_and_heading(bound):
    fallback, native = bound
    before = inspect(fallback)
    assert all(e.window == "sheet" for e in before)
    close, = [e for e in before if e.clickable]
    assert close.text == "Close" and close.bounds == (21, 30, 121, 102)
    assert close.runtime_binding and "runtime_binding" not in close.model_dump()
    original = descriptors(before)[close.id]
    native.dialog["AXChildren"].append(node("AXStaticText", AXValue="Late row"))
    assert descriptors(inspect(fallback))[close.id] == original
    native.heading["AXTitle"] = "Another subject"
    assert descriptors(inspect(fallback))[close.id] != original
    assert native.presses == []


@pytest.mark.parametrize("switched", [False, True])
def test_slow_first_web_area_must_still_belong_to_the_selected_window(monkeypatch, switched):
    native = Access()
    fallback = ChromeFallback(native)
    window = native.top
    bounds = native.box(window)
    window["AXDocument"] = "about:blank"

    def paint(_seconds):
        window["AXDocument"] = URL
        if switched:
            native.top = dict(window)

    monkeypatch.setattr("android_ui_analyser.platforms.web_mac_fallback.time.sleep", paint)
    assert fallback.bind(URL, bounds=bounds) is (not switched)
    assert fallback.bound is (not switched)


@pytest.mark.parametrize("change", ["window", "tab", "focus", "route", "duplicate"])
def test_swapped_surface_never_receives_native_input(bound, change):
    fallback, native = bound
    close, = [e for e in inspect(fallback) if e.clickable]
    if change == "window":
        native.top = dict(native.top)
    if change == "tab":
        native.top["AXChildren"][0] = dict(native.area)
    if change == "duplicate":
        native.top["AXChildren"].append(dict(native.area))
    if change == "focus":
        native.active = False
    if change == "route":
        native.top["AXDocument"] = URL + "/new"
    with pytest.raises(TargetClosedError):
        fallback.press(close, *close.center)
    native.active = True
    with pytest.raises(TargetClosedError):
        fallback.snapshot()
    assert not native.presses


def test_new_origin_refused_even_when_native_area_is_the_same():
    native = Access()
    fallback = ChromeFallback(native)
    assert fallback.bind(URL)
    different = "https://other.example.test/items"
    native.top["AXDocument"] = native.area["AXURL"] = different
    with pytest.raises(TargetClosedError):
        fallback.activate(different)
    assert not native.presses


@pytest.mark.parametrize("change", ["replace", "disable", "rename", "second-dialog", "new-heading"])
def test_unproven_or_disabled_target_never_pressed(bound, change):
    fallback, native = bound
    close, = [e for e in inspect(fallback) if e.clickable]
    if change == "replace":
        native.dialog["AXChildren"][1] = dict(native.close)
    elif change == "disable":
        native.close["AXEnabled"] = False
    elif change == "rename":
        native.close["AXTitle"] = "Cancel membership"
    elif change == "new-heading":
        native.heading["AXTitle"] = "Changed"
    else:
        native.area["AXChildren"].append(node("AXDialog", node("AXButton", title="Cancel")))
    with pytest.raises(UsageError):
        fallback.press(close, *close.center)
    assert not native.presses


@pytest.mark.parametrize("success", [True, False])
def test_one_fresh_dismissal_request_no_replay_even_when_ack_lost(bound, success):
    fallback, native = bound
    native.ack = success
    items = inspect(fallback)
    close, = [e for e in items if e.clickable]
    save, = [e for e in items if e.text == "Save"]
    with pytest.raises(UsageError):
        fallback.press(save, *save.center)
    if success:
        assert fallback.press(close, *close.center) == close.center
    else:
        with pytest.raises(UnconfirmedClick):
            fallback.press(close, *close.center)
    with pytest.raises(UsageError):
        fallback.press(close, *close.center)
    assert native.presses == [native.close]


def test_forged_browser_property_is_ignored():
    data = {"format": "aua-web-dom/1", "nodes": [
        {"role": "button", "bounds": [10, 10, 60, 60], "binding": "test"}
    ]}
    el, = normalize(json.dumps(data), screen_size=(100, 100)).elements
    assert el.runtime_binding is None
