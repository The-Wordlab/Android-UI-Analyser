"""Portable gesture semantics and scoped, measured list movement."""

from dataclasses import replace

import pytest

from android_ui_analyser import cli, mcp_server
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import UsageError
from android_ui_analyser.platforms.base import ScrollPosition
from android_ui_analyser.schema import ActionResult
from conftest import FakeDevice, make_config
from test_scroll_context import engine, listing, node


def panel(y, **kwargs):
    return replace(listing(), scroll_offsets={10: ScrollPosition(0, y, 0, 500)}, **kwargs)


@pytest.mark.parametrize(
    "start,stop,direction,ok,evidence",
    [
        (0, 100, "page-down", True, "scroll-offset"),
        (100, 0, "page-up", True, "scroll-offset"),
        (0, 100, "up", True, "scroll-offset"),
        (100, 0, "down", True, "scroll-offset"),
        (0, 0, "page-down", False, "container-unverified"),
        (100, 0, "page-down", False, "container-unverified"),
        (500, 500, "page-down", False, "scroll-edge"),
    ],
)
def test_measured_panel_checks_axis_and_edge_without_pixels(
    monkeypatch,
    start,
    stop,
    direction,
    ok,
    evidence,
):
    eng, runtime = engine(monkeypatch, [panel(start), panel(stop)])
    monkeypatch.setattr(eng, "_settle_after_swipe", lambda: pytest.fail("unnecessary pixel wait"))
    result = eng.scroll(direction, observe=False)
    assert result.ok == ok
    assert f"evidence={evidence}" in result.detail
    assert len(runtime.swipes) == 1
    if ok:
        assert "dy=100" in result.detail


def test_scroll_cannot_certify_blocked_or_replaced_panel_as_end(monkeypatch):
    for after in (panel(0), panel(100, surface_id="different")):
        eng, runtime = engine(monkeypatch, [panel(0), after])
        result = eng.scroll("page-down", to_end=True, observe=False)
        assert not result.ok and result.detail.startswith("movement-unverified")
        assert len(runtime.swipes) == 1


def test_scoped_scroll_to_ignores_matching_label_in_another_panel(monkeypatch):
    before, after = panel(0), panel(100)
    for tree in (before, after):
        # Deliberately overlapping the scroller but outside its ownership tree.
        tree.elements.append(node(77, (10, 140, 50, 180), parent=100, text="Item Z"))
    after.elements[-2].text = "Item Z"
    eng, runtime = engine(monkeypatch, [before, after])
    monkeypatch.setattr(eng, "_target", lambda *a, **k: before.elements[1])
    result = eng.scroll_to(
        "item z",
        direction="page-down",
        selector={"key": "el:fixture"},
        match="exact",
        ignore_case=True,
        observe=False,
    )
    assert result.ok and result.target == [10, 400, 100, 430]
    assert len(runtime.swipes) == 1 and not runtime.lookups


def test_android_page_alias_keeps_the_existing_direction(monkeypatch):
    def swipe(direction):
        runtime = FakeDevice(hierarchy_xml="<hierarchy/>", width=300, height=600)
        cfg = make_config(memory={"enabled": False}, capture={"enabled": False})
        eng = Engine(cfg, device=runtime)
        monkeypatch.setattr(eng, "_settle_after_swipe", lambda: None)
        eng.scroll(direction, observe=False)
        return next(x for x in runtime.calls if x[0] == "swipe")

    assert swipe("page-down") == swipe("up")
    assert swipe("page-up") == swipe("down")
    assert swipe("up") != swipe("down")


def test_gesture_ids_are_consistent_across_cli_and_mcp(monkeypatch):
    key = "el:" + "1" * 32
    assert cli._scroll_anchor(key, None) == {"from_id": None, "selector": {"key": key}}
    assert cli._scroll_anchor("2", None) == {"from_id": 2, "selector": None}
    for invalid in [(" ", None), (key, "panel")]:
        with pytest.raises(UsageError):
            cli._scroll_anchor(*invalid)
    calls = []

    def record(*args, **kwargs):
        calls.append(kwargs)
        return ActionResult(action="scroll", ok=True)

    eng, _runtime = engine(monkeypatch, [panel(0)])
    monkeypatch.setattr(eng, "scroll", record)
    monkeypatch.setattr(eng, "scroll_to", record)
    defs = {t.name: t for t in mcp_server._tool_definitions()}
    for name in ("scroll_and_analyze", "scroll_to_and_analyze"):
        props = defs[name].inputSchema["properties"]
        assert "string" in props["id"]["type"]
        assert "page-up" in props["direction"]["enum"]
        args = {"id": key, "direction": "page-down"}
        if name.startswith("scroll_to"):
            args["text"] = "Example"
        mcp_server._dispatch_tool(eng, name, args)
        assert calls[-1]["selector"] == {"key": key} and calls[-1]["from_id"] is None
