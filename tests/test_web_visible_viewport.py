"""Observations and presence checks use the visible portion of each document."""

from __future__ import annotations

import json
import time
from html import escape
from pathlib import Path

import pytest

from android_ui_analyser.errors import DeviceError
from android_ui_analyser.platforms.web_tools import PlaywrightLauncher, WebLaunchOptions
from android_ui_analyser.platforms.web_tree import find_bounds, normalize

pytest.importorskip("playwright.sync_api")


def _frame(contents: str, attributes: str) -> str:
    return f'<iframe srcdoc="{escape(contents, quote=True)}" {attributes}></iframe>'


@pytest.fixture(scope="module", params=["chromium", "firefox", "webkit"])
def browser(request, tmp_path_factory):
    path: Path = tmp_path_factory.mktemp("visible-viewport") / "index.html"
    # Two independent document boundaries, both with borders. The outer scrollport
    # clips its descendants, including the ones in the inner cross-origin document.
    inner = """<style>* {margin:0;padding:0;box-sizing:border-box}
        button {position:absolute;left:5px;width:50px;height:20px;top:7px}</style>
        <button id="choice" onclick="this.textContent='Chosen'">Choose</button>
        <p id="beyond" style="position:absolute;top:65px">Outside outer viewport</p>"""
    embed = _frame(inner, 'sandbox="allow-scripts" style="position:absolute;left:10px;top:5px;'
                           'border:6px solid;width:160px;height:120px"')
    nested = _frame(embed, 'style="position:absolute;left:0;top:0;width:200px;height:130px;'
                           'border:10px solid;padding:4px"')
    hidden = _frame('<button>Transparent child</button>', 'style="opacity:0;pointer-events:none"')
    path.write_text(f"""<!doctype html><style>
          * {{margin:0;padding:0}} .box {{position:absolute;left:20px;top:30px;width:160px;height:80px;
                                          overflow:hidden}}
          .cut {{position:absolute;left:300px;top:20px;width:70px;height:40px;overflow:hidden}}
          .cut button {{position:absolute;top:25px;height:50px;width:60px}}
        </style>
        <div class="box">{nested}</div>{hidden}
        <div class="cut"><button id="partial">Partial</button>
          <div style="position:absolute;top:80px">Clipped confirmation</div></div>
        <div style="position:absolute;left:300px;top:200px;width:50px;overflow:hidden">
          <select style="width:160px"><option>First</option><option>Second</option></select></div>
        <div style="opacity:0"><span>Invisible descendant</span></div>
        <div id="in-progress" aria-busy="true" style="position:absolute;top:380px">Draft</div>
        <div style="position:absolute;top:500px">
          <label><input id="toggle" type="checkbox">Updates</label>
          <label><input id="colour" type="radio" value="unrendered-value">Blue</label>
          <label><input id="partial-group" type="checkbox">Children</label>
          <button role="checkbox" aria-checked="mixed" id="group">Groups</button>
          <button role="checkbox" id="unknown">Others</button>
        </div>
        <script>document.getElementById('partial-group').indeterminate = true;</script>
        <button id="mixed" aria-label="Review selected samples" style="position:absolute;top:200px">
          Review <span style="opacity:0">Hidden receipt</span><strong>samples</strong>
          <span style="display:inline-block;width:3px;height:3px;overflow:hidden">
            <span style="display:block;margin-top:30px">Hidden stamp</span></span></button>
        <div style="overflow:hidden;width:1px;height:1px">
           <button style="position:fixed;left:450px;top:20px">Floating choice</button></div>""")
    try:
        conn = PlaywrightLauncher().launch(path.as_uri(), WebLaunchOptions(browser=request.param))
    except DeviceError as exc:
        if exc.code == "web_driver_missing" or "Executable doesn't exist" in str(exc):
            pytest.skip(f"Playwright {request.param} unavailable")
        raise
    try:
        # Launch returns at DOMContentLoaded; the nested srcdoc frames load after it.
        conn._call(lambda: conn._page.wait_for_load_state("load"))
        yield conn
    finally:
        conn.close()


def test_ancestor_clipping_and_transparency_apply_to_presence_and_bounds(browser):
    snapshot = browser.snapshot()
    for missing in ("Clipped confirmation", "Invisible descendant", "Transparent child",
                    "Outside outer viewport", "Hidden receipt", "Hidden stamp"):
        assert find_bounds(snapshot, screen_size=(1280, 800), query=missing) is None
    mixed = next(node for node in json.loads(snapshot)["nodes"] if node["resource_id"] == "mixed")
    assert mixed["text"] == "Review samples"
    assert mixed["description"] == "Review selected samples"
    assert find_bounds(snapshot, screen_size=(1280, 800), query="partial", by="rid") == (300, 45, 360, 60)
    partial = next(el for el in normalize(snapshot, (1280, 800)).elements if el.resource_id == "partial")
    assert partial.clipped is True
    status = next(el for el in normalize(snapshot, (1280, 800)).elements if el.resource_id == "in-progress")
    assert status.busy is True
    # Only the top edge of the button is visible; its vertically centered label is clipped.
    assert find_bounds(snapshot, screen_size=(1280, 800), query="Partial") is None
    assert find_bounds(snapshot, screen_size=(1280, 800), query="Floating choice") is not None


def test_choices_report_visible_labels_and_preserve_mixed_and_unknown_states(browser):
    from android_ui_analyser.assertions import evaluate_assertion_step
    from android_ui_analyser.memory import RouteStep

    snapshot = browser.snapshot()
    items = normalize(snapshot, (1280, 800)).elements
    fields = {e.resource_id: e for e in items}
    for rid, label in [("toggle", "Updates"), ("colour", "Blue")]:
        assert fields[rid].content_desc == label
        assert fields[rid].text is None and fields[rid].checked is False
    for query in ("on", "unrendered-value"):
        assert find_bounds(snapshot, screen_size=(1280, 800), query=query, match="exact") is None
    for rid in ("partial-group", "group", "unknown"):
        field = fields[rid]
        assert field.checked is None
        assert bool(field.indeterminate) == (rid != "unknown")
        for checked in [False, True]:
            step = RouteStep(kind="assert", resource_id=rid, assertion={"checked": checked})
            assert not evaluate_assertion_step(step, items).ok
    toggle = fields["toggle"]
    browser.click_element(toggle, *toggle.center)
    toggled = normalize(browser.snapshot(), (1280, 800)).elements
    assert next(e for e in toggled if e.resource_id == "toggle").checked is True


def test_nested_frame_border_padding_and_clipping_deliver_the_published_point(browser):
    snapshot = browser.snapshot()
    button, = [node for node in json.loads(snapshot)["nodes"] if node["resource_id"] == "choice"]
    assert button["bounds"] == pytest.approx((55, 62, 105, 82), abs=1)
    left, top, right, bottom = button["bounds"]
    browser.click(round((left + right) / 2), round((top + bottom) / 2))
    # Chromium runs the sandboxed frame in its own process; its handler can run after click().
    deadline = time.monotonic() + 5
    while find_bounds(browser.snapshot(), screen_size=(1280, 800), query="Chosen") is None:
        assert time.monotonic() < deadline, "the click never reached the nested frame"
        time.sleep(0.1)


def test_clipped_select_without_an_id_uses_the_same_visible_bounds_for_selection(browser):
    tree = normalize(browser.snapshot(), (1280, 800))
    control, = [element for element in tree.elements if element.type == "ComboBox"]
    assert control.resource_id is None and control.bounds[2] - control.bounds[0] == 50
    assert browser.select_option(control, label="Second") == "Second"
    assert find_bounds(browser.snapshot(), screen_size=(1280, 800), query="Second") == control.bounds
