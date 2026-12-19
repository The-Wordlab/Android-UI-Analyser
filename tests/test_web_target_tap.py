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
      .layer,.face {display:block;width:352px;height:56px;position:relative;cursor:pointer}
      .face {background:#eee;border-radius:12px}
      .hint {position:absolute;left:124px;top:7px;width:18px;height:18px}
    </style>
    <div class="box"><button id="hidden">Covered</button><button id="cover">Cover</button></div>
    <div class="box"><button id="under">Partial</button><button id="part">Cover center</button></div>
    <div id="shadow"></div><div class="box" role="button" id="outer">
      <button id="independent">Independent child</button></div>
    <p id="result">No action</p>
    <div id="field"><div role="button" class="layer" tabindex="0">
      <div role="button" class="face" tabindex="0"><div>Sample item</div>
        <span class="hint" role="button" aria-label="Help" id="hint"></span>
        <div>None</div></div></div></div>
    <div role="button" class="layer" aria-disabled="true">
      <div role="button" class="face">Disabled field</div></div>
    <div class="box"><button>Same item</button><button>Same item</button></div>
    <p id="calls">0</p>
    <script>
      document.getElementById('field').addEventListener('click', event => {
        if (event.target.id !== 'hint') calls.textContent = String(Number(calls.textContent) + 1);
      });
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


def test_modal_excludes_obscured_controls_and_frames_until_dismissed(browser):
    browser._call(lambda: browser._page.evaluate("""() => {
        const area = document.createElement('section');
        area.id = 'modal-fixture';
        area.innerHTML = `
            <button id="outside">Continue</button>
            <iframe srcdoc="<button id='behind'>Continue</button>"></iframe>
            <dialog id="front"><h2>Confirm</h2>
                <button id="inside" autofocus>Continue</button>
                <iframe srcdoc="<button id='embedded'>Details</button>"></iframe>
            </dialog>`;
        document.body.prepend(area);
        document.getElementById('inside').onclick = () => document.getElementById('front').close();
    }"""))
    try:
        browser._call(lambda: browser._page.wait_for_load_state())
        before = observed(browser)
        assert "outside" in before
        browser._call(lambda: browser._page.evaluate("document.getElementById('front').showModal()"))
        browser._call(lambda: browser._page.frame_locator("#front iframe").locator("#embedded")
                      .wait_for(state="visible", timeout=2500))
        elements = observed(browser)
        assert elements["front"].type == "Dialog"
        assert not elements["front"].clickable
        assert not {"outside", "behind", "hidden"}.intersection(elements)
        assert "embedded" in elements
        inside = elements["inside"]
        assert inside.clickable and inside.focused
        with pytest.raises(UsageError):
            browser.click_element(before["outside"], *before["outside"].center)
        browser.click_element(inside, *inside.center)
        final = observed(browser)
        assert "inside" not in final and "outside" in final and "behind" in final
    finally:
        browser._call(lambda: browser._page.evaluate("document.getElementById('modal-fixture').remove()"))


def test_focusable_dialog_waits_for_choices_despite_unrelated_mutations(browser):
    observed(browser)
    browser._call(lambda: browser._page.evaluate("""() => {
        const modal = document.createElement('dialog');
        modal.id = 'noisy-picker';
        modal.tabIndex = 0;
        modal.setAttribute('aria-label', 'Select a destination');
        modal.innerHTML = '<button autofocus>Close</button>';
        const counter = document.createElement('p');
        document.body.append(counter, modal);
        modal.showModal();
        let tick = 0;
        const timer = setInterval(() => counter.textContent = String(++tick), 15);
        setTimeout(() => {
            clearInterval(timer);
            counter.remove();
            modal.insertAdjacentHTML('beforeend', '<button id="ready-option">Destination</button>');
        }, 250);
    }"""))
    try:
        elements = observed(browser)
        assert not elements["noisy-picker"].clickable
        assert elements["ready-option"].clickable
    finally:
        browser._call(lambda: browser._page.evaluate("document.getElementById('noisy-picker').remove()"))


def test_shadow_dialog_focus_and_modeless_surfaces(browser):
    browser._call(lambda: browser._page.evaluate("""() => {
        const area = document.createElement('section');
        area.id = 'dialog-fixture';
        area.innerHTML = '<button id="opener">Open</button><dialog id="modeless">Help</dialog>';
        const host = document.createElement('div');
        const root = host.attachShadow({mode:'open'});
        root.innerHTML = '<div role="dialog" aria-modal="true" tabindex="0" id="sheet"><input id="query"></div>';
        area.appendChild(host);
        document.body.prepend(area);
        document.getElementById('modeless').show();
        document.getElementById('opener').focus();
    }"""))
    try:
        before = observed(browser)
        assert "opener" in before and "modeless" in before and "query" in before
        browser._call(lambda: browser._page.locator("#query").focus())
        elements = observed(browser)
        assert "opener" not in elements and "modeless" not in elements
        assert elements["sheet"].type == "Dialog" and elements["query"].focused
        assert not elements["sheet"].clickable
    finally:
        browser._call(lambda: browser._page.evaluate("document.getElementById('dialog-fixture').remove()"))


def test_covered_target_never_sends_input_to_the_overlay(browser):
    elements = observed(browser)
    hidden = elements["hidden"]
    with pytest.raises(UsageError) as error:
        browser.click_element(hidden, *hidden.center)
    assert error.value.code == "unsafe_action_target"
    assert observed(browser)["result"].text == elements["result"].text


def test_identical_nested_surfaces_publish_one_control_and_preserve_help(browser):
    def buttons():
        return [e for e in normalize(browser.snapshot(), browser.viewport_size()).elements
                if e.text == "Sample item None"]

    before = int(observed(browser)["calls"].text)
    target, = buttons()
    assert target.clickable and target.enabled
    browser.click_element(target, *target.center)
    assert int(observed(browser)["calls"].text) == before + 1
    assert observed(browser)["result"].text == "field"
    help_button = observed(browser)["hint"]
    browser.click_element(help_button, *help_button.center)
    assert observed(browser)["result"].text == "hint"
    assert int(observed(browser)["calls"].text) == before + 1


def test_nested_button_never_bypasses_disabled_ancestor_or_merges_siblings(browser):
    elements = normalize(browser.snapshot(), browser.viewport_size()).elements
    field, = [e for e in elements if e.text == "Disabled field"]
    assert not field.enabled
    peers = [e for e in elements if e.text == "Same item"]
    assert len(peers) == 2
    before = observed(browser)["result"].text
    for button in [field, *peers]:
        with pytest.raises(UsageError) as error:
            browser.click_element(button, *button.center)
        assert error.value.code == "unsafe_action_target"
    assert observed(browser)["result"].text == before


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


@pytest.mark.parametrize("browser_name,ratio", [
    ("chromium", 1.25), ("chromium", 2), ("firefox", 1), ("webkit", 1),
])
def test_capture_preserves_editors_animations_and_control_geometry(
    tmp_path, monkeypatch, browser_name, ratio,
):
    """Run the attached-tab capture path in an isolated HiDPI browser."""
    from io import BytesIO

    from PIL import Image

    from android_ui_analyser.platforms import web_tools
    from android_ui_analyser.platforms.playwright_extension import PlaywrightExtensionConnection

    native = []

    class HiDPI(web_tools.PlaywrightConnection):
        screenshot_png = PlaywrightExtensionConnection.screenshot_png

        def _context_kwargs(self, storage_state=None):
            return {**super()._context_kwargs(storage_state), "device_scale_factor": ratio}

        def _native_png(self):
            data = PlaywrightExtensionConnection._native_png(self)
            with Image.open(BytesIO(data)) as img:
                native.append(img.size)
            return data

    if ratio != 1:
        monkeypatch.setattr(web_tools, "PlaywrightConnection", HiDPI)
    path = tmp_path / "edit.html"
    path.write_text("""<!doctype html><style>
      @keyframes fade {from{opacity:0.6} to{opacity:1}}
      #pulse {animation:fade 120s linear both}
      button {position:absolute;left:300px;top:200px;width:120px;height:60px;
              background:blue;color:white;border:0}
    </style>
    <input autofocus><textarea></textarea><p contenteditable>Draft</p>
    <div id="pulse">Progress</div><button id="submit">Inspect</button>
    <p id="result">Ready</p>
    <script>
      let writes=0, ended=0, resized=0;
      const start = [innerWidth,innerHeight,devicePixelRatio].join(',');
      const watcher = new MutationObserver(list=>writes+=list.length);
      for (const editor of document.querySelectorAll('input,textarea,[contenteditable]'))
        watcher.observe(editor, {attributes:true,attributeFilter:['style']});
      pulse.addEventListener('animationend',()=>ended++);
      addEventListener('resize',()=>{
        if ([innerWidth,innerHeight,devicePixelRatio].join(',')!==start) resized++;
      });
      submit.onclick=()=>result.textContent=[writes,ended,resized].join(',');
    </script>""")
    try:
        conn = PlaywrightLauncher().launch(
            path.as_uri(), WebLaunchOptions(browser=browser_name, viewport_width=800, viewport_height=600)
        )
    except DeviceError as exc:
        if exc.code == "web_driver_missing" or "Executable doesn't exist" in str(exc):
            pytest.skip(f"Playwright {browser_name} unavailable")
        raise
    try:
        first = observed(conn)["submit"]
        for _ in range(3):
            with Image.open(BytesIO(conn.screenshot_png())) as frame:
                assert frame.size == (800, 600)
                assert frame.convert("RGB").getpixel((315, 220)) == (0, 0, 255)
        if ratio != 1:
            assert native == [(800 * ratio, 600 * ratio)] * 3
        assert observed(conn)["submit"].bounds == first.bounds
        conn.click_element(first, *first.center)
        assert observed(conn)["result"].text == "0,0,0"
    finally:
        conn.close()


@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
def test_plain_taps_wait_for_late_feedback_and_complete_dialog(tmp_path, browser_name):
    """The page stays perfectly still after submit, then shows a failure or a partial dialog."""
    from android_ui_analyser.engine import Engine
    from test_web_platform import _adapter, _config

    path = tmp_path / "feedback.html"
    path.write_text("""<!doctype html>
      <button id="submit">Save</button><button id="choose">Choose</button>
      <p id="result">Ready</p><p>First entry</p><p>Second entry</p><p>Third entry</p>
      <dialog id="picker"><h2>Destination</h2><button autofocus>Cancel</button></dialog>
      <script>
        let saves = 0, opens = 0;
        submit.onclick = () => {
          ++saves;
          setTimeout(() => result.textContent = 'Save failed ' + saves, 365);
        };
        choose.onclick = () => {
          ++opens;
          picker.showModal();
          setTimeout(() => {
            const option = document.createElement('button');
            option.textContent = 'Choice ' + opens;
            picker.append(option);
          }, 325);
        };
      </script>""")
    try:
        conn = PlaywrightLauncher().launch(path.as_uri(), WebLaunchOptions(browser=browser_name))
    except DeviceError as exc:
        if exc.code == "web_driver_missing" or "Executable doesn't exist" in str(exc):
            pytest.skip(f"Playwright {browser_name} unavailable")
        raise
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, conn))
    try:
        frame = engine.analyze(source="hierarchy", with_ocr=False, with_image=False)
        for rid, text in (("submit", "Save failed 1"), ("choose", "Choice 1")):
            button = next(el for el in frame.elements if el.resource_id == rid)
            result = engine.tap(button.handle, observe=True, with_image=False)
            assert result.ok and result.observation and not result.stale_risk
            frame = result.observation
            assert any(el.text == text for el in frame.elements)
            assert result.settle["via"] == "hierarchy"
        assert conn._call(lambda: conn._page.evaluate("() => [saves, opens]")) == [1, 1]
    finally:
        engine.close()


@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
def test_verified_click_returns_late_choice_beside_search_and_close(tmp_path, browser_name):
    from android_ui_analyser import daemon
    from android_ui_analyser.engine import Engine
    from test_web_platform import _adapter, _config

    path = tmp_path / "choices.html"
    path.write_text("""<!doctype html>
      <button id="choose">Choose</button>
      <dialog id="picker"><input type="search" aria-label="Filter">
      <button>Close</button></dialog>
      <script>
        let clicks = 0;
        document.addEventListener('click', () => ++clicks);
        choose.onclick = () => {
          picker.showModal();
          setTimeout(() => picker.insertAdjacentHTML('beforeend',
            '<button id="north">North</button>'), 920);
        };
      </script>""")
    try:
        conn = PlaywrightLauncher().launch(path.as_uri(), WebLaunchOptions(browser=browser_name))
    except DeviceError as exc:
        if exc.code == "web_driver_missing" or "Executable doesn't exist" in str(exc):
            pytest.skip(f"Playwright {browser_name} unavailable")
        raise
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, conn))
    try:
        frame = engine.analyze(source="hierarchy", with_ocr=False, with_image=False)
        handle = next(el.handle for el in frame.elements if el.resource_id == "choose")
        reply = daemon.dispatch(engine, {
            "cmd": "verify_tap", "args": {"element_id": handle, "with_image": False},
            "until": "rid:north", "until_timeout": 4000, "compact": True,
        })
        assert reply["ok"], reply
        result = reply["result"]
        assert result["observation_contract"]["readiness"] == "ready"
        assert any(el.get("text") == "North" for el in result["observation"]["elements"])
        assert conn._call(lambda: conn._page.evaluate("clicks")) == 1
    finally:
        engine.close()


@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
def test_terminal_click_checks_the_response_body_and_its_own_console_events(tmp_path, browser_name):
    """Headers arrive before the test lets the server complete its body."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event, Thread

    from android_ui_analyser.config import Config
    from android_ui_analyser.engine import Engine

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
                if release.wait(timeout=10):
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
        "platforms": {"web": {"url": f"http://127.0.0.1:{server.server_port}/", "browser": browser_name}},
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
                pytest.skip(f"Playwright {browser_name} is unavailable")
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
