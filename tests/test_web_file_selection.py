"""Real AUA proof for native file inputs, hidden inputs and filechooser events."""
from __future__ import annotations

import hashlib
import os
from contextlib import ExitStack
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from android_ui_analyser.config import Config
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import AuaError, DeviceError, InterruptedInputError, UsageError
from android_ui_analyser.platforms import web_files

pytest.importorskip("playwright.sync_api")

PAGE = '''<!doctype html><title>File selection fixture</title>
<label for="single">Single file</label><input id="single" type="file" accept="image/png"><br>
<label for="multiple">Multiple files</label><input id="multiple" type="file" multiple><br>
<label id="hidden-label" for="hidden">Hidden file label</label><input id="hidden" type="file" hidden><br>
<button id="chooser" onclick="document.getElementById('dynamic').click()">Choose attachment</button>
<input id="dynamic" type="file" hidden><br>
<button id="fresh" onclick="const i=document.createElement('input');i.type='file';i.multiple=true;i.id='made';i.addEventListener('input',changed);i.addEventListener('change',changed);i.click()">Fresh input</button>
<div id="wrapper">Wrapped<input id="inner" type="file" hidden></div>
<div style="position:relative;width:120px;height:30px"><button id="under" style="position:absolute;inset:0">Overlaid</button><input id="over" type="file" style="position:absolute;inset:0;opacity:0"></div>
<button id="no-chooser" onclick="clicks.textContent=Number(clicks.textContent)+1">Ordinary button</button>
<output id="clicks">0</output><br>
<input id="disabled" type="file" disabled>
<label id="disabled-label" for="disabled">Disabled label</label><br>
<input id="directory" type="file" webkitdirectory><br>
<input id="text-field" value="Untouched"><br>
<input id="duplicate" type="file"><input id="duplicate" type="file"><br>
<input type="file" aria-label="No DOM id"><br>
<iframe src="/frame.html" title="Upload frame" style="height:80px"></iframe>
<div id="shadow"></div>
<p id="result">No selection</p><p id="digest">none</p>
<script>
let events = 0;
async function changed(e) {
 if (e.type === 'input') { events++; return; }
 result.textContent = `Selected ${e.target.id || 'anonymous'}: ${Array.from(e.target.files).map(f=>f.name).join(',')}; input events ${events}`;
 const all = await Promise.all(Array.from(e.target.files, f=>f.arrayBuffer()));
 digest.textContent = (await Promise.all(all.map(b=>crypto.subtle.digest('SHA-256', b))))
  .map(d=>Array.from(new Uint8Array(d), b=>b.toString(16).padStart(2,'0')).join('')).join(' ');
}
document.querySelectorAll('input[type=file]').forEach(input => {
 input.addEventListener('input', changed); input.addEventListener('change', changed);
});
const root = shadow.attachShadow({mode:'open'});
root.innerHTML = '<label>Shadow upload<input id="shadow-file" type="file"></label>';
root.querySelector('input').addEventListener('input', changed);
root.querySelector('input').addEventListener('change', changed);
</script>'''


@pytest.fixture
def file_engine(tmp_path):
    (tmp_path / "index.html").write_text(PAGE)
    (tmp_path / "frame.html").write_text('''<input id="frame-file" type="file" onchange="document.getElementById('frame-result').textContent='Frame received '+this.files.length">
<p id="frame-result">No frame selection</p>''')
    for name in ["first.png", "second.png"]:
        (tmp_path / name).write_bytes(b"fictional image data")
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(tmp_path)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    config = Config.model_validate({
        "device": {"platform": "web"},
        "platforms": {"web": {"url": f"http://127.0.0.1:{server.server_port}/index.html", "action_timeout_ms": 500}},
        "cache": {"dir": str(tmp_path / "cache")},
        "lease": {"registry_dir": str(tmp_path / "leases")},
        "memory": {"enabled": False}, "capture": {"enabled": False},
        "teardown": {"enabled": False}, "ocr": {"enabled": False},
        "perf": {"auto_daemon": False, "prefetch": False, "predictive_prefetch": False,
                 "stable_delay_ms": {"default": 0, "tap": 0}},
    })
    engine = Engine(config)
    started = False
    try:
        try:
            engine.session_start("Verify file selection through AUA", provision_target=False)
            started = True
        except DeviceError as exc:
            if "Executable doesn't exist" in str(exc) or exc.code == "web_driver_missing":
                pytest.skip(f"Playwright Chromium unavailable: {exc}")
            raise
        yield engine, tmp_path
    finally:
        if started:
            engine.session_finish(allow_incomplete=True)
        engine.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _handle(engine, rid=None, desc=None):
    before = engine.analyze(source="hierarchy", with_ocr=False)
    target = next(el for el in before.elements if (el.resource_id == rid if rid else el.content_desc == desc))
    assert target.handle and target.handle.startswith("el:")
    return target.handle


def _text(action, rid="result"):
    return next(el.text for el in action.observation.elements if el.resource_id == rid)


@pytest.fixture(params=["path", "copy"])
def way(request, monkeypatch):
    """A browser that reads local paths, and one that refuses them like a store extension."""
    if request.param == "copy":
        monkeypatch.setattr(web_files, "_reads_paths", lambda *a: False)
    return request.param


@pytest.mark.parametrize("rid,selected", [
    ("single", "single"), ("hidden-label", "hidden"), ("chooser", "dynamic"), ("fresh", "made"),
    ("wrapper", "inner"), ("under", "over"), ("shadow-file", "shadow-file"), (None, "anonymous"),
])
def test_selection_by_observed_id_fires_frontend_events(file_engine, way, rid, selected):
    engine, root = file_engine
    result = engine.set_files(_handle(engine, rid, "No DOM id"), files=[str(root / "first.png")])
    assert result.ok and "The app reports these files" in result.detail
    assert _text(result) == f"Selected {selected}: first.png; input events 1"
    assert all("fakepath" not in (el.text or "") for el in result.observation.elements)


@pytest.mark.parametrize("target", [
    {"selector": {"rid": "dynamic"}}, {"selector": {"text": "Choose attachment"}}, {"point": "chooser"},
])
def test_hidden_input_text_and_point_targets(file_engine, target):
    engine, root = file_engine
    if "point" in target:
        screen = engine.analyze(source="hierarchy", with_ocr=False)
        target = {"point": next(el.center for el in screen.elements if el.resource_id == "chooser")}
    result = engine.set_files(files=[str(root / "first.png")], **target)
    assert _text(result) == "Selected dynamic: first.png; input events 1"


def test_contents_types_and_names_survive_both_ways(file_engine, way):
    engine, root = file_engine
    # More than one piece, not a multiple of the piece size.
    big = os.urandom(web_files._CHUNK + 12_345)
    (root / "clip one.mp4").write_bytes(big)
    files = [str(root / "clip one.mp4"), str(root / "second.png")]
    result = engine.set_files(_handle(engine, "multiple"), files=files)
    assert _text(result) == "Selected multiple: clip one.mp4,second.png; input events 1"
    expected = " ".join(hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in files)
    engine.await_predicate(f"text:{expected}", timeout_ms=5000)
    screen = engine.analyze(source="hierarchy", with_ocr=False)
    assert next(el.text for el in screen.elements if el.resource_id == "digest") == expected


def test_replace_multiple_and_clear(file_engine, way):
    engine, root = file_engine
    handle = _handle(engine, "multiple")
    result = engine.set_files(handle, files=[str(root / "first.png"), str(root / "second.png")])
    assert _text(result) == "Selected multiple: first.png,second.png; input events 1"
    result = engine.set_files(handle, files=[str(root / "second.png")])
    assert _text(result) == "Selected multiple: second.png; input events 2"
    result = engine.set_files(handle, files=[])
    assert _text(result) == "Selected multiple: ; input events 3"


@pytest.mark.parametrize("by_point", [False, True])
def test_file_in_child_frame(file_engine, way, by_point):
    engine, root = file_engine
    screen = engine.analyze(source="hierarchy", with_ocr=False)
    field = next(el for el in screen.elements if el.resource_id == "frame-file")
    target = {"point": field.center} if by_point else {"element_id": field.handle}
    result = engine.set_files(files=[str(root / "first.png")], **target)
    assert _text(result, "frame-result") == "Frame received 1"


@pytest.mark.parametrize("rid,files", [
    ("single", ["first.png", "second.png"]), ("disabled", ["first.png"]),
    ("disabled-label", ["first.png"]), ("directory", ["first.png"]),
    ("text-field", ["first.png"]), ("missing", ["first.png"]),
    ("duplicate", ["first.png"]), (None, ["first.png"]),
])
def test_invalid_selection_never_dispatches_events(file_engine, rid, files):
    engine, root = file_engine
    with pytest.raises(AuaError):
        engine.set_files(
            selector={"rid": rid} if rid else None, files=[str(root / name) for name in files],
        )
    observed = engine.analyze(source="hierarchy", with_ocr=False)
    values = {el.resource_id: el.text for el in observed.elements}
    assert values["result"] == "No selection"
    assert values["text-field"] == "Untouched"
    assert values["clicks"] == "0"


def test_a_button_without_a_file_request_is_clicked_once(file_engine):
    engine, root = file_engine
    with pytest.raises(InterruptedInputError) as caught:
        engine.set_files(_handle(engine, "no-chooser"), files=[str(root / "first.png")])
    assert caught.value.code == "web_no_file_chooser" and caught.value.retry_safe is False
    assert str(root) not in str(caught.value)
    # The error carries the screen, so a menu that opened instead is visible at once.
    assert caught.value.observation is not None
    observed = engine.analyze(source="hierarchy", with_ocr=False)
    assert next(el.text for el in observed.elements if el.resource_id == "clicks") == "1"


class _Probe:
    """An off-page input in a browser that cannot see this machine's files."""

    def __init__(self, answer):
        self.answer = answer

    def evaluate_handle(self, script):
        return self

    def as_element(self):
        return self

    def dispose(self):
        pass

    def set_input_files(self, files, *, timeout):
        if isinstance(self.answer, Exception):
            raise self.answer

    def evaluate(self, script):
        return self.answer


@pytest.mark.parametrize("answer,reads", [
    ([["a.png", 4]], True), ([["a.png", 0]], False), (RuntimeError("Not allowed"), False),
])
def test_paths_are_only_used_when_the_browser_really_reads_them(answer, reads):
    with ExitStack() as handles:
        assert web_files._reads_paths(handles, _Probe(answer), ["/x/a.png"], [["a.png", 4]], 100) is reads


def test_a_copy_too_large_for_the_browser_names_the_setting():
    with ExitStack() as handles, pytest.raises(UsageError) as caught:
        web_files._copy(handles, None, ["/x/huge.mov"], web_files._MAX_COPIED + 1)
    assert "Allow access to file URLs" in caught.value.hint and "huge" not in str(caught.value)
