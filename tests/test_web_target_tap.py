"""Semantic taps bind the named DOM control, including when another control covers its center."""

from __future__ import annotations

import pytest

from android_ui_analyser.errors import DeviceError, UsageError
from android_ui_analyser.platforms.web_tools import PlaywrightLauncher, WebLaunchOptions
from android_ui_analyser.platforms.web_tree import normalize

pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module", params=("chromium", "firefox", "webkit"))
def browser(request, tmp_path_factory):
    path = tmp_path_factory.mktemp("target-tap") / "index.html"
    path.write_text("""<!doctype html><style>
      .box {position:relative;width:160px;height:40px}
      .box button {position:absolute;inset:0;width:100%;height:100%;border:0}
      .box #part {left:20%;width:80%}
    </style>
    <div class="box"><button id="hidden">Covered</button><button id="cover">Cover</button></div>
    <div class="box"><button id="under">Partial</button><button id="part">Cover center</button></div>
    <div id="shadow"></div><div class="box" role="button" id="outer">
      <button id="independent">Independent child</button></div>
    <p id="result">No action</p>
    <script>
      const root = shadow.attachShadow({mode:'open'});
      root.innerHTML = '<button id="host"><span>Shadow label</span></button>';
      window.addEventListener('click', event => {
        result.textContent = event.composedPath().find(node => node.id)?.id || 'missing';
      });
    </script>""")
    try:
        conn = PlaywrightLauncher().launch(path.as_uri(), WebLaunchOptions(browser=request.param))
    except DeviceError as exc:
        if exc.code == "web_driver_missing" or "Executable doesn't exist" in str(exc):
            pytest.skip(f"Playwright {request.param} unavailable")
        raise
    try:
        yield conn
    finally:
        conn.close()


def observed(browser):
    tree = normalize(browser.snapshot(), browser.viewport_size())
    return {element.resource_id: element for element in tree.elements}


def test_covered_target_never_sends_input_to_the_overlay(browser):
    elements = observed(browser)
    hidden = elements["hidden"]
    with pytest.raises(UsageError) as error:
        browser.click_element(hidden, *hidden.center)
    assert error.value.code == "unsafe_action_target"
    assert observed(browser)["result"].text == elements["result"].text


def test_partial_target_uses_exposed_edge_and_raw_point_reaches_overlay(browser):
    target = observed(browser)["under"]
    actual = browser.click_element(target, *target.center)
    assert actual != target.center
    assert observed(browser)["result"].text == "under"
    browser.click(*target.center)
    assert observed(browser)["result"].text == "part"


def test_shadow_label_is_owned_but_an_independent_inner_button_is_not(browser):
    target = observed(browser)["host"]
    browser.click_element(target, *target.center)
    assert observed(browser)["result"].text == "host"
    target = observed(browser)["outer"]
    with pytest.raises(UsageError):
        browser.click_element(target, *target.center)
    assert observed(browser)["result"].text == "host"


def test_replaced_target_refuses_using_the_old_geometry(browser):
    elements = observed(browser)
    old = elements["under"]
    update_id = "([el, value]) => { document.getElementById(el).id = value; }"
    browser._call(lambda: browser._page.evaluate(update_id, ["under", "replacement"]))
    try:
        with pytest.raises(UsageError):
            browser.click_element(old, *old.center)
        assert observed(browser)["result"].text == elements["result"].text
    finally:
        browser._call(lambda: browser._page.evaluate(update_id, ["replacement", "under"]))


def test_extension_validates_the_trusted_event_when_overlay_changes(browser):
    from android_ui_analyser.platforms.chrome_extension import (
        ChromeAttachOptions,
        ChromeExtensionConnection,
    )

    class BrowserBridge:
        # Exercise the same evaluate and trusted mouse operations as the extension
        # worker. Insert an overlay after validation but before delivering the press.
        intercept = False

        def request(self, method, params=None, *, timeout_ms):
            if method == "click_element":
                raise DeviceError("Unsupported AUA extension method: click_element")
            if method == "page_state":
                return {"viewport": {"width": 1280, "height": 800}}
            if method == "evaluate":
                return browser._call(lambda: browser._page.evaluate(params["expression"]))
            assert method == "click"
            if self.intercept:
                browser._call(lambda: browser._page.locator("#part").evaluate(
                    "el => { el.style.left = '0'; el.style.width = '100%'; }"
                ))
            return browser.click(params["x"], params["y"])

    bridge = BrowserBridge()
    extension = ChromeExtensionConnection(ChromeAttachOptions(), bridge=bridge)
    def controls():
        tree = normalize(extension.snapshot(), extension.viewport_size())
        return {el.resource_id: el for el in tree.elements}

    target = controls()["under"]
    extension.click_element(target, *target.center)
    before = controls()["result"].text
    assert before == "under"
    target = controls()["under"]
    bridge.intercept = True
    try:
        with pytest.raises(UsageError):
            extension.click_element(target, *target.center)
        assert controls()["result"].text == before
    finally:
        browser._call(lambda: browser._page.locator("#part").evaluate(
            "el => el.removeAttribute('style')"
        ))


def test_engine_handle_survives_reordered_controls_and_never_activates_cover(tmp_path):
    from android_ui_analyser.engine import Engine
    from test_web_platform import _adapter, _config

    path = tmp_path / "list.html"
    path.write_text("""<style>.stack {position:relative;width:110px;height:40px}
      .stack button {position:absolute;inset:0}</style>
      <div id="rows"><button id="alpha">Choose</button><button id="beta">Choose</button></div>
      <button id="reverse" onclick="rows.prepend(rows.lastElementChild)">Reverse</button>
      <div class="stack"><div role="button" id="covered">Action
      <button id="front">Other action</button></div></div>
      <div class="stack"><button id="partial">Partial</button>
      <button style="left:25%">Cover center</button></div>
      <output id="result">No action</output>
      <script>document.addEventListener('click', e => result.value=e.target.id)</script>""")
    try:
        conn = PlaywrightLauncher().launch(path.as_uri(), WebLaunchOptions())
    except DeviceError as exc:
        if exc.code == "web_driver_missing" or "Executable doesn't exist" in str(exc):
            pytest.skip("Playwright Chromium unavailable")
        raise
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, conn))
    try:
        elements = engine.analyze(source="hierarchy", with_ocr=False).elements
        choice = next(el for el in elements if el.resource_id == "alpha")
        assert choice.handle is not None
        engine.tap(selector={"rid": "reverse"}, observe=False)
        engine.tap(choice.handle, observe=False)
        assert observed(conn)["result"].text == "alpha"
        with pytest.raises(UsageError):
            engine.tap(selector={"rid": "covered"}, observe=False)
        assert observed(conn)["result"].text == "alpha"
        partial = next(el for el in elements if el.resource_id == "partial")
        result = engine.tap(partial.handle, observe=False)
        assert tuple(result.target) != partial.center
        assert observed(conn)["result"].text == "partial"
    finally:
        engine.close()


def test_extension_worker_confirms_navigating_link_and_blocks_a_late_overlay(tmp_path):
    import asyncio
    import json
    from pathlib import Path

    from playwright.async_api import async_playwright

    from android_ui_analyser.platforms.chrome_extension import _ARM_TAP_GUARD
    from android_ui_analyser.platforms.web_tap import PICK_TARGET, TapBinding
    from android_ui_analyser.platforms.web_tools import _DOM_SNAPSHOT_SCRIPT

    start = tmp_path / "start.html"
    start.write_text("""<style>a,button{position:absolute;inset:10px auto auto 10px;
      display:block;width:140px;height:50px}</style>
      <a id="link" href="next.html">Next page</a>
      <button style="display:none" onclick="document.title='wrong'">Cover</button>""")
    (tmp_path / "next.html").write_text("<h1>Done</h1>")
    worker = (Path(__file__).parents[1] / "src/android_ui_analyser/chrome_extension/worker.js").read_text()
    function = worker[worker.index("async function clickElement("):worker.index("function sendToAua(")]

    async def verify():
        async with async_playwright() as pw:
            if not Path(pw.chromium.executable_path).exists():
                pytest.skip("Playwright Chromium unavailable")
            chromium = await pw.chromium.launch()
            app = await chromium.new_page()
            worker_page = await chromium.new_page()
            session = await app.context.new_cdp_session(app)
            cover_during_dispatch = True

            async def send_cdp(_source, method, params):
                if (cover_during_dispatch and method == "Input.dispatchMouseEvent"
                        and params["type"] == "mousePressed"):
                    await app.locator("button").evaluate("el => el.style.display='block'")
                return await session.send(method, params)

            await worker_page.expose_binding("sendCDP", send_cdp)
            await worker_page.evaluate(
                "window.debuggee = () => ({tabId: 1});"
                "window.chrome = {debugger: {sendCommand: (_tab, op, args) => sendCDP(op, args)}};"
                f"window.checkedTap = {function}; void 0;"
            )
            await app.goto(start.as_uri())
            payload = await app.evaluate(_DOM_SNAPSHOT_SCRIPT)
            raw = next(node for node in payload["nodes"] if node["resource_id"] == "link")
            el = next(el for el in normalize(json.dumps(payload), (1280, 800)).elements
                      if el.resource_id == "link")
            request = json.dumps(TapBinding(raw, raw["bounds"]).request(el, *el.center))
            expression = f"({_DOM_SNAPSHOT_SCRIPT})(null, cs => ({_ARM_TAP_GUARD})(({PICK_TARGET})(cs, {request})))"
            try:
                assert await worker_page.evaluate("expr => checkedTap(expr)", expression) is False
                assert await app.title() != "wrong"
                assert app.url == start.as_uri()
                cover_during_dispatch = False
                await app.locator("button").evaluate("el => el.style.display='none'")
                assert await worker_page.evaluate("expr => checkedTap(expr)", expression) == list(el.center)
                await app.wait_for_url("**/next.html", timeout=2000)
            finally:
                await chromium.close()

    asyncio.run(verify())
