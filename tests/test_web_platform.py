from __future__ import annotations

import asyncio
import io
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from PIL import Image

from android_ui_analyser.config import Config
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import ConfigError, DeviceError, UnsupportedPlatformCapabilityError
from android_ui_analyser.platforms import registry
from android_ui_analyser.platforms.registry import PlatformFactory
from android_ui_analyser.platforms.web import WebPlatform
from android_ui_analyser.platforms.web_tools import PlaywrightConnection, WebLaunchOptions

URL = "https://example.test/app"


def _config(tmp_path: Path, **options) -> Config:
    return Config.model_validate(
        {
            "device": {"platform": "web", "serial": URL},
            "platforms": {"web": options},
            "cache": {"dir": str(tmp_path / "cache")},
            "memory": {"enabled": False},
            # Element handles persist here even when lease enforcement is disabled.
            "lease": {"enabled": False, "registry_dir": str(tmp_path / "lease-registry")},
            "teardown": {"enabled": False},
            "capture": {"enabled": False},
            "ocr": {"enabled": False},
            "perf": {
                "prefetch": False,
                "predictive_prefetch": False,
                "auto_daemon": False,
                "stable_delay_ms": {"default": 0, "tap": 0},
            },
        }
    )


def _png() -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (360, 640), "white").save(stream, format="PNG")
    return stream.getvalue()


class FakeConnection:
    def __init__(self) -> None:
        self.url = URL
        self.calls: list[tuple] = []
        self.closed = False

    def viewport_size(self) -> tuple[int, int]:
        return (360, 640)

    def snapshot(self) -> str:
        return (
            '{"format":"aua-web-dom/1","url":"https://example.test/app","nodes":['
            '{"tag":"h1","text":"Web fixture","bounds":[20,20,220,60]},'
            '{"tag":"input","description":"Email","resource_id":"email",'
            '"bounds":[20,90,300,130],"clickable":true,"enabled":true},'
            '{"tag":"button","text":"Continue","resource_id":"submit",'
            '"bounds":[20,160,180,210],"clickable":true,"enabled":true}]}'
        )

    def screenshot_png(self) -> bytes:
        return _png()

    def click_element(self, element, x: int, y: int) -> tuple[int, int]:
        self.calls.append(("target", element.resource_id))
        self.click(x, y)
        return x, y

    def click(self, x: int, y: int) -> None:
        self.calls.append(("click", x, y))

    def long_click(self, x: int, y: int, duration_ms: int) -> None:
        self.calls.append(("long_click", x, y, duration_ms))

    def type_text(self, text: str) -> None:
        self.calls.append(("type", text))

    def clear_text(self) -> None:
        self.calls.append(("clear",))

    def press(self, key: str) -> None:
        self.calls.append(("press", key))

    def go_back(self) -> None:
        self.calls.append(("back",))

    def reload(self) -> None:
        self.calls.append(("reload",))

    def scroll(self, x: int, y: int, delta_x: int, delta_y: int) -> None:
        self.calls.append(("scroll", x, y, delta_x, delta_y))

    def drag(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int, hold_ms: int) -> None:
        self.calls.append(("drag", x1, y1, x2, y2, duration_ms, hold_ms))

    def goto(self, url: str) -> None:
        self.url = url
        self.calls.append(("goto", url))

    def wait_idle(self, timeout_ms: int) -> None:
        self.calls.append(("idle", timeout_ms))

    def storage(self, *, include_values: bool = False) -> dict:
        self.calls.append(("storage", include_values))
        return {"ok": True, "include_values": include_values}

    def storage_export(self, path: str) -> dict:
        self.calls.append(("storage_export", path))
        return {"ok": True, "path": path}

    def storage_import(self, path: str) -> dict:
        self.calls.append(("storage_import", path))
        return {"ok": True, "path": path}

    def storage_clear(self, kinds) -> dict:
        self.calls.append(("storage_clear", tuple(kinds)))
        return {"ok": True, "cleared": list(kinds)}

    def cache_clear(self) -> dict:
        self.calls.append(("cache_clear",))
        return {"ok": True}

    def reset(self) -> dict:
        self.calls.append(("reset",))
        return {"ok": True}

    def network_status(self) -> dict:
        self.calls.append(("network_status",))
        return {"ok": True, "offline": False}

    def set_offline(self, offline: bool) -> dict:
        self.calls.append(("offline", offline))
        return {"ok": True, "offline": offline}

    def set_throttle(self, *, latency_ms: int, download_kbps: int, upload_kbps: int) -> dict:
        self.calls.append(("throttle", latency_ms, download_kbps, upload_kbps))
        return {"ok": True}

    def set_cors(self, *, origin, hosts, methods, headers, credentials) -> dict:
        self.calls.append(("cors", origin, tuple(hosts), tuple(methods), tuple(headers), credentials))
        return {"ok": True}

    def clear_cors(self) -> dict:
        self.calls.append(("cors_clear",))
        return {"ok": True}

    def set_proxy(self, server, *, bypass, username, password) -> dict:
        self.calls.append(("proxy", server, bypass, username, password))
        return {"ok": True, "password_configured": password is not None}

    def clear_proxy(self) -> dict:
        self.calls.append(("proxy_clear",))
        return {"ok": True}

    def har_start(self, path: str) -> dict:
        self.calls.append(("har_start", path))
        return {"ok": True}

    def har_stop(self) -> dict:
        self.calls.append(("har_stop",))
        return {"ok": True}

    def har_replay(self, path: str, *, url: str | None, not_found: str) -> dict:
        self.calls.append(("har_replay", path, url, not_found))
        return {"ok": True}

    def har_clear(self) -> dict:
        self.calls.append(("har_clear",))
        return {"ok": True}

    def mock_add(self, url: str, *, status: int, body: str, headers, abort: bool) -> dict:
        self.calls.append(("mock_add", url, status, body, headers, abort))
        return {"ok": True}

    def mock_clear(self, rule_id: str | None = None) -> dict:
        self.calls.append(("mock_clear", rule_id))
        return {"ok": True}

    def diagnostics(self, *, limit: int, kinds, since_ms: int | None) -> dict:
        self.calls.append(("diagnostics", limit, tuple(kinds), since_ms))
        return {
            "ok": True,
            "events": [
                {
                    "timestamp_ms": 123,
                    "kind": "console",
                    "level": "warning",
                    "message": "fixture warning",
                    "url": URL,
                }
            ],
        }

    def diagnostics_clear(self) -> dict:
        self.calls.append(("diagnostics_clear",))
        return {"ok": True}

    def mark_diagnostics(self, name: str, *, clear: bool = False) -> dict:
        self.calls.append(("diagnostics_mark", name, clear))
        return {"ok": True, "timestamp_ms": 123}

    def pages(self) -> dict:
        self.calls.append(("pages",))
        return {"ok": True, "pages": [{"id": "page-1", "active": True}]}

    def page_select(self, page_id: str) -> dict:
        self.calls.append(("page_select", page_id))
        return {"ok": True}

    def page_close(self, page_id: str) -> dict:
        self.calls.append(("page_close", page_id))
        return {"ok": True}

    def trace_start(self) -> dict:
        self.calls.append(("trace_start",))
        return {"ok": True}

    def trace_stop(self, path: str) -> dict:
        self.calls.append(("trace_stop", path))
        return {"ok": True}

    def session_begin(self, session_id: str) -> dict:
        self.calls.append(("session_begin", session_id))
        return {"ok": True}

    def session_finish(self, session_id: str) -> dict:
        self.calls.append(("session_finish", session_id))
        return {"ok": True}

    def close(self) -> None:
        self.closed = True


class FakeLauncher:
    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection
        self.calls: list[tuple[str, WebLaunchOptions]] = []

    def launch(self, url: str, options: WebLaunchOptions) -> FakeConnection:
        self.calls.append((url, options))
        return self.connection


def _adapter(tmp_path: Path, connection: FakeConnection, **options) -> WebPlatform:
    platform = WebPlatform(_config(tmp_path, **options), launcher=FakeLauncher(connection))
    platform.options = platform.validate_options(options)
    platform.validate_declared_capabilities()
    return platform


def test_web_is_a_built_in_platform_selected_without_loading_android(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(registry, "_REGISTRY", dict(registry._REGISTRY))
    loaded: list[str] = []
    original = registry._load_builtin

    def spy(name: str) -> None:
        loaded.append(name)
        original(name)

    monkeypatch.setattr(registry, "_load_builtin", spy)

    assert "web" in registry.available_platforms()
    platform = PlatformFactory(_config(tmp_path)).create()

    assert isinstance(platform, WebPlatform)
    assert platform.name == "web"
    assert "android" not in loaded


def test_web_options_are_closed_typed_and_safe(tmp_path: Path) -> None:
    platform = WebPlatform(_config(tmp_path))
    options = platform.validate_options(
        {
            "url": "https://example.test/app",
            "browser": "chromium",
            "headless": False,
            "viewport_width": 390,
            "viewport_height": 844,
            "channel": "chrome",
        }
    )
    assert options["url"] == URL
    assert options["headless"] is False
    assert options["viewport_width"] == 390
    with pytest.raises(ConfigError, match="does not accept options"):
        platform.validate_options({"endpoint": "x"})
    with pytest.raises(ConfigError, match="must not contain credentials"):
        platform.validate_options({"url": "https://user:secret@example.test"})
    with pytest.raises(ConfigError, match="channel is supported only"):
        platform.validate_options({"browser": "firefox", "channel": "firefox"})


@pytest.mark.parametrize("with_extension", [False, True])
def test_web_engine_reuses_the_shared_analysis_and_action_path(
    tmp_path: Path, with_extension: bool
) -> None:
    connection = FakeConnection()
    options = {"headless": True}
    if with_extension:
        extension = tmp_path / "extension"
        extension.mkdir()
        (extension / "manifest.json").write_text(json.dumps({"manifest_version": 3}))
        options["extension_paths"] = [str(extension)]
    platform = _adapter(tmp_path, connection, **options)
    engine = Engine(_config(tmp_path, **options), platform=platform)

    result = engine.analyze(source="hierarchy", with_ocr=False)
    assert result.screen.package == "example.test"
    assert result.screen.activity == "/app"
    assert [element.text for element in result.elements] == ["Web fixture", None, "Continue"]
    assert result.elements[2].stable_key == "rid:submit"

    action = engine.tap(selector={"rid": "submit"}, observe=False)
    assert action.ok is True
    assert ("target", "submit") in connection.calls
    assert ("click", 100, 185) in connection.calls


@pytest.mark.parametrize("action", ["key", "scroll"])
@pytest.mark.parametrize("request_image", [True, False])
def test_verified_action_only_captures_requested_arrival_frame(
    tmp_path, monkeypatch, action, request_image,
):
    from mcp.shared.memory import create_connected_server_and_client_session

    from android_ui_analyser.mcp_server import build_server

    class Connection(FakeConnection):
        def actions(self):
            return [call for call in self.calls if call[0] in {"press", "scroll"}]

        def snapshot(self):
            return super().snapshot().replace("Web fixture", "Arrived" if self.actions() else "Before")

        def screenshot_png(self):
            captures.append(self.actions())
            return _png()

    captures = []
    connection = Connection()
    config = _config(tmp_path)
    config.output.with_image = not request_image
    engine = Engine(config, platform=_adapter(tmp_path, connection))
    default = engine._default_with_image
    assert bool(default) is (not request_image)

    def move(*args, **kwargs):
        connection.calls.append(("scroll",))
        return 80, True, "scroll-offset"

    monkeypatch.setattr(engine, "_swipe_once", move)
    destination = tmp_path / "final.png"

    async def invoke():
        async with create_connected_server_and_client_session(build_server(engine)) as client:
            args = {"name": "escape"} if action == "key" else {"direction": "page-down"}
            result = await client.call_tool(
                f"{action}_and_analyze",
                {**args, "until": "text:Arrived", "until_timeout": 1000,
                 "with_image": str(destination) if request_image else False},
            )
            assert not result.isError, result
            return json.loads(result.content[0].text)

    try:
        engine.analyze(source="hierarchy", with_image=False)
        captures.clear()
        payload = asyncio.run(invoke())
        assert payload["await_outcome"] == "satisfied"
        assert connection.actions() == ([("press", "Escape")] if action == "key" else [("scroll",)])
        assert captures == ([connection.actions()] if request_image else [])
        assert engine._default_with_image is default
        meta = payload["observation"]["meta"]
        if request_image:
            assert meta["raw_image"] == str(destination)
            assert destination.read_bytes() == _png()
        else:
            assert not meta.get("raw_image")
    finally:
        engine.close()


@pytest.mark.parametrize("action,surface", [
    ("tap", "cli"), ("click", "cli"), ("input", "cli"), ("tap", "mcp"), ("input", "mcp"),
])
def test_web_action_until_executes_once_and_returns_arrival(tmp_path, monkeypatch, action, surface):
    from mcp.shared.memory import create_connected_server_and_client_session
    from typer.testing import CliRunner

    from android_ui_analyser import cli
    from android_ui_analyser.mcp_server import build_server

    class Connection(FakeConnection):
        arrived = False

        def __init__(self):
            super().__init__()
            self.events = []

        def emit_diagnostics(self):
            now = int(time.time() * 1000)
            self.events.extend([
                {"timestamp_ms": now, "kind": "console", "level": "log", "message": "Loading fixture"},
                {"timestamp_ms": now, "kind": "response", "level": "warning",
                 "message": "401 https://api.fixture.test/data", "status": 401,
                 "method": "GET", "url": "https://api.fixture.test/data"},
            ])

        def diagnostics(self, *, limit, kinds, since_ms):
            events = [event for event in self.events if event["timestamp_ms"] >= since_ms]
            return {"events": events, "total_count": len(events), "truncated": False}

        def snapshot(self):
            return (
                super().snapshot().replace("Web fixture", "Arrived" if self.arrived else "Waiting")
            )

        def click(self, x, y):
            super().click(x, y)
            if y > 150:
                self.arrived = True
                self.emit_diagnostics()

        def type_text(self, text):
            super().type_text(text)
            self.arrived = True
            self.emit_diagnostics()

    connection = Connection()
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, connection))
    engine.config.daemon.enabled = False
    settle_calls = []
    monkeypatch.setattr(
        engine, "_await_post_action_ready", lambda **kwargs: settle_calls.append(kwargs)
    )
    try:
        if surface == "cli":
            monkeypatch.setattr(cli.GlobalOpts, "engine", lambda self: engine)
            monkeypatch.setattr(cli.GlobalOpts, "load", lambda self: engine.config)
            argv = [
                "--until",
                "text:Arrived",
                "--until-timeout",
                "500",
                f"{action}-and-analyze",
                "--rid",
                "email" if action == "input" else "submit",
            ]
            if action == "input":
                argv.append("fixture")
            result = CliRunner().invoke(cli.app, argv)
            assert result.exit_code == 0, result.output
            payload = json.loads(result.stdout)
        else:

            async def invoke():
                async with create_connected_server_and_client_session(
                    build_server(engine)
                ) as client:
                    args = {
                        "rid": "email" if action == "input" else "submit",
                        "until": "text:Arrived",
                        "until_timeout": 500,
                    }
                    if action == "input":
                        args["text"] = "fixture"
                        observation = engine.analyze()
                        args["id"] = next(
                            element.published_id
                            for element in observation.elements
                            if element.resource_id == "email"
                        )
                        del args["rid"]
                    result = await client.call_tool(f"{action}_and_analyze", args)
                    assert not result.isError, result
                    return json.loads(
                        next(block.text for block in result.content if block.type == "text")
                    )

            payload = asyncio.run(invoke())
        assert payload.get("ok"), payload
        assert payload["await_outcome"] == "satisfied", payload
        assert payload["observation_present"], payload
        assert not settle_calls, "the arrival predicate already takes a fresh observation"
        assert payload["change"]["node_count_before"] == 3
        assert any(e.get("text") == "Arrived" for e in payload["observation"]["elements"])
        summary = payload["action_diff_summary"]
        assert summary["prev_count"] == 3 and summary["curr_count"] == 3
        assert summary["changed"] or (summary["added"] and summary["removed"])
        diagnostics = payload["observation"]["meta"]["browser_diagnostics"]
        assert diagnostics["status"] == "ok", diagnostics
        assert diagnostics["scope"] == "action"
        assert diagnostics["events"] == connection.events
        assert diagnostics["since_unix_ms"] <= connection.events[0]["timestamp_ms"]
        assert sum(call[0] == "click" for call in connection.calls) == 1
        assert sum(call[0] == "type" for call in connection.calls) == (action == "input")
    finally:
        engine.close()


@pytest.mark.parametrize(
    "labels,confirmed",
    [
        (["Arrived", "Arrived"], True),
        (["Arrived", "Changed again"], False),
        (["Loading", "Loading"], False),
        (["Web fixture", "Web fixture"], False),
    ],
)
def test_tree_confirmation_requires_new_stable_content(tmp_path, monkeypatch, labels, confirmed):
    from android_ui_analyser.engine_observation import _confirmed_tree_change

    monkeypatch.setenv("AUA_ARRIVAL_EXTENSION_MS", "0")
    connection = FakeConnection()
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, connection))
    try:
        engine.analyze(source="hierarchy", with_ocr=False)
        before = engine._tree_fingerprint()
        assert before
        samples = iter([connection.snapshot().replace("Web fixture", text) for text in labels])
        monkeypatch.setattr(connection, "snapshot", lambda: next(samples))
        assert bool(_confirmed_tree_change(engine, before, 0, time.monotonic() + 1)) is confirmed
    finally:
        engine.close()


@pytest.mark.parametrize("signal", ["busy", "disabled", "unchanged", "unrelated", "new_match"])
def test_previous_confirmation_cannot_certify_a_repeated_click(tmp_path, monkeypatch, signal):
    from android_ui_analyser.observation_contract import build_observation_contract

    class Connection(FakeConnection):
        samples = 0

        def snapshot(self):
            page = json.loads(super().snapshot())
            status, _, button = page["nodes"]
            status["text"] = "Saved"
            if 0 < self.samples <= 2:
                if signal == "busy":
                    status["busy"] = True
                elif signal == "disabled":
                    button["enabled"] = False
                elif signal == "new_match":
                    status["text"] = "Saving"
                elif signal == "unrelated":
                    button["text"] = "Retry"
            elif self.samples > 2 and signal in {"busy", "disabled"}:
                status["text"] = "Write failed"
            return json.dumps(page)

    conn = Connection()
    cfg = _config(tmp_path)
    cfg.perf.differential = False
    engine = Engine(cfg, platform=_adapter(tmp_path, conn))
    try:
        screen = engine.analyze(source="hierarchy", with_ocr=False)
        sample = engine._sample_action_destination

        def advance():
            conn.samples += 1
            return sample()

        monkeypatch.setattr(engine, "_sample_action_destination", advance)
        engine.tap(screen.elements[-1].published_id, observe=True, _await_arrival=True)
        out = engine.await_predicate(
            "text:Saved", adopt_action=True, observe=True, timeout_ms=2000,
        )
        contract = build_observation_contract(out.model_dump(mode="json"), command="tap")
        if signal in {"unchanged", "unrelated"}:
            assert out.await_outcome == "satisfied"  # the label itself is still there
            assert out.arrival["evidence"] == ["condition_already_met"]
            assert contract["readiness"] == "unconfirmed"
            assert "Do not replay" in out.note
        elif signal == "new_match":
            assert out.await_outcome == "satisfied" and contract["readiness"] == "ready"
        else:
            assert out.await_outcome == "settled-unmet" and contract["readiness"] == "unmet"
            assert out.observation.elements[0].text == "Write failed"
        assert sum(c[0] == "click" for c in conn.calls) == 1
    finally:
        engine.close()


def test_plain_click_returns_the_confirmed_tree_without_older_prefetch(tmp_path, monkeypatch):
    class Connection(FakeConnection):
        samples = 0

        def snapshot(self):
            page = super().snapshot()
            if not self.calls:
                return page
            self.samples += 1
            return page.replace("Web fixture", "Saving" if self.samples < 3 else "Saved")

    conn = Connection()
    cfg = _config(tmp_path)
    cfg.perf.prefetch = True
    engine = Engine(cfg, platform=_adapter(tmp_path, conn))
    try:
        # A fresh dispatch sample can be younger than 350ms and already
        # obsolete by the time the destination has been confirmed twice.
        started = []
        monkeypatch.setattr(engine._prefetch, "kick", lambda *a: started.append(True))
        monkeypatch.setattr(engine._prefetch, "take", lambda: pytest.fail("stale dispatch frame"))
        first = engine.analyze(source="hierarchy", with_ocr=False)
        out = engine.tap(element_id=first.elements[-1].published_id, observe=True)
        assert out.ok and not out.stale_risk and out.observation
        assert out.observation.elements[0].text == "Saved"
        assert out.settle["via"] == "hierarchy" and "content_ms" not in out.settle
        assert not started
        assert sum(c[0] == "click" for c in conn.calls) == 1
    finally:
        engine.close()


def test_element_diff_compares_the_click_with_its_final_frame_after_a_private_poll(
    tmp_path, monkeypatch,
):
    class Connection(FakeConnection):
        label = "Web fixture"

        def snapshot(self):
            return super().snapshot().replace("Web fixture", self.label)

    conn = Connection()
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, conn))
    try:
        first = engine.analyze(source="hierarchy", with_ocr=False)
        poll = engine._await_rendered_destination

        def progress(**kw):
            conn.label = "Saving"
            return {"via": "progress", "changed": True, "timeout": True}

        def complete(*a, **kw):
            conn.label = "Saved"
            return poll(*a, **kw, poll_ms=1)

        monkeypatch.setattr(engine, "_await_post_action_ready", progress)
        monkeypatch.setattr(engine, "_await_rendered_destination", complete)
        out = engine.tap(element_id=first.elements[-1].published_id, observe=True)
        assert out.ok and out.arrival["state"] == "settled"
        assert out.change["text_added"] == ["Saved"]
        diff = out.observation.meta.element_diff
        assert diff["added"] or diff["changed"]
        assert out.action_diff_summary == engine._compact_action_diff(diff)
        assert not out.observation.meta.unchanged
    finally:
        engine.close()


@pytest.mark.parametrize("focused", [False, True])
def test_smaller_page_requires_a_stable_focused_dialog(tmp_path, focused):
    from android_ui_analyser.engine_observation import _confirmed_tree_change

    conn = FakeConnection()
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, conn))
    try:
        before = tuple(f"row:{n}" for n in range(50))
        page = json.loads(conn.snapshot())
        page["nodes"][0].update(tag="dialog", text="Confirm choice", bounds=[10, 10, 350, 360])
        page["nodes"][1].update(parent=0, focused=focused)
        page["nodes"][2].update(parent=0)
        conn.snapshot = lambda: json.dumps(page)
        assert bool(_confirmed_tree_change(engine, before, 0, time.monotonic() + 1)) is focused
        if focused:
            samples = iter([conn.snapshot(), conn.snapshot().replace("Continue", "Still moving")])
            conn.snapshot = lambda: next(samples)
            assert _confirmed_tree_change(engine, before, 0, time.monotonic() + 1) == 0
    finally:
        engine.close()


def test_progress_does_not_settle_on_static_pixels_or_retry_the_click(tmp_path, monkeypatch):
    class Connection(FakeConnection):
        def snapshot(self):
            page = super().snapshot()
            return page.replace("Web fixture", "Saving") if self.calls else page

    conn = Connection()
    monkeypatch.setenv("AUA_ARRIVAL_EXTENSION_MS", "75")
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, conn))
    try:
        first = engine.analyze(source="hierarchy", with_ocr=False)
        out = engine.tap(element_id=first.elements[-1].published_id, observe=True)
        assert out.ok and out.stale_risk
        assert out.arrival["state"] == "loading"
        assert out.settle["via"] == "progress"
        assert sum(c[0] == "click" for c in conn.calls) == 1
    finally:
        engine.close()


@pytest.mark.parametrize("effect", ["immediate", "delayed", "noise", "disabled"])
def test_activity_is_only_a_wakeup_never_proof_of_change(tmp_path, monkeypatch, effect):
    from android_ui_analyser.engine_observation import _confirmed_tree_change

    class Connection(FakeConnection):
        wakes = 0

        def wait_for_tree_activity(self, timeout_ms):
            assert 0 < timeout_ms <= 250
            self.wakes += 1

        def snapshot(self):
            page = super().snapshot()
            if effect == "immediate" or (effect == "delayed" and self.wakes >= 2):
                return page.replace("Web fixture", "Write failed")
            return page

    if effect == "disabled":
        monkeypatch.setenv("AUA_ARRIVAL_EXTENSION_MS", "0")
    conn = Connection()
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, conn))
    try:
        before = (":Web fixture", "email:Email", "submit:Continue")
        changed = _confirmed_tree_change(engine, before, 0, time.monotonic() + 1)
        assert bool(changed) == (effect in {"immediate", "delayed"})
        expected = {"immediate": 0, "delayed": 2, "noise": 8, "disabled": 0}
        assert conn.wakes == expected[effect]
        assert not conn.calls
    finally:
        engine.close()


def test_closed_tab_ends_the_content_wait_immediately(tmp_path, monkeypatch):
    from android_ui_analyser.errors import TargetClosedError

    conn = FakeConnection()
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, conn))
    try:
        initial = engine.analyze(source="hierarchy", with_ocr=False)

        def closed(**kw):
            raise TargetClosedError("page closed", code="web_target_closed")

        monkeypatch.setattr(engine, "analyze", closed)
        with pytest.raises(TargetClosedError):
            engine._await_rendered_destination(initial, {}, budget_ms=150, poll_ms=1)
    finally:
        engine.close()


def test_screenshot_size_comes_from_the_captured_frame(tmp_path: Path, monkeypatch) -> None:
    connection = FakeConnection()
    runtime = _adapter(tmp_path, connection).connect(URL)
    monkeypatch.setattr(connection, "viewport_size", lambda: pytest.fail("redundant viewport read"))
    frame = runtime.screenshot()
    assert (frame.width, frame.height) == (360, 640)


def test_web_runtime_routes_input_scroll_keys_and_links(tmp_path: Path) -> None:
    connection = FakeConnection()
    runtime = _adapter(tmp_path, connection).connect(URL)

    runtime.input_text(30, 100, "me@example.test", submit=True)
    runtime.swipe(180, 500, 180, 200)
    runtime.press("back")
    runtime.press("refresh")
    runtime.press("home")
    runtime.open_link("https://example.test/next")

    assert connection.calls[:4] == [
        ("click", 30, 100),
        ("clear",),
        ("type", "me@example.test"),
        ("press", "Enter"),
    ]
    assert ("scroll", 180, 500, 0, 300) in connection.calls
    assert ("back",) in connection.calls
    assert ("reload",) in connection.calls
    assert connection.calls[-2:] == [("goto", URL), ("goto", "https://example.test/next")]


def test_web_refuses_android_only_services_without_loading_android(tmp_path: Path) -> None:
    platform = _adapter(tmp_path, FakeConnection())
    with pytest.raises(UnsupportedPlatformCapabilityError, match="network"):
        platform.capability("network")


def test_web_browser_lab_controls_share_the_engine_runtime_path(tmp_path: Path) -> None:
    connection = FakeConnection()
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, connection))

    assert engine.browser_storage(include_values=True)["include_values"] is True
    assert engine.browser_offline(True)["offline"] is True
    engine.browser_throttle(latency_ms=40, download_kbps=512, upload_kbps=128)
    engine.browser_cors_add(origin="https://fixture.test", hosts=["api.fixture.test"])
    engine.browser_mock_add("**/api/**", body="fixture")
    assert engine.browser_pages()["pages"][0]["id"] == "page-1"
    engine.browser_trace_start()

    assert ("storage", True) in connection.calls
    assert ("offline", True) in connection.calls
    assert ("throttle", 40, 512, 128) in connection.calls
    assert ("trace_start",) in connection.calls


@pytest.mark.parametrize("fails", [True, False])
def test_reset_drops_the_old_page_even_if_navigation_fails(tmp_path, monkeypatch, fails):
    connection = FakeConnection()
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, connection))
    try:
        engine.analyze(source="hierarchy", with_ocr=False)
        assert engine._read_cache() is not None
        if fails:
            def lost():
                raise RuntimeError("navigation failed")

            monkeypatch.setattr(connection, "reset", lost)
            with pytest.raises(RuntimeError, match="navigation failed"):
                engine.browser_reset()
        else:
            assert engine.browser_reset()["ok"]
        assert engine._read_cache() is None
        assert engine._last_analyze_result is None
        assert engine._last_analyze_elements is None
        assert engine._last_analyze_image is None
    finally:
        engine.close()


@pytest.mark.parametrize("mixed", [False, True])
def test_unknown_or_mixed_checked_state_cannot_verify_unchecked(tmp_path, mixed):
    from android_ui_analyser.schema import Element

    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, FakeConnection()))
    try:
        element = Element(
            id=0, type="Checkbox", checkable=True, checked=None,
            indeterminate=mixed, bounds=(10, 10, 20, 20), center=(15, 15),
        )
        state = engine._node_state("", element)
        assert state["checked"] is None
        for expected in [True, False]:
            failures = engine._check_predicates(element, state, {"checked": expected})
            assert failures and ("mixed" if mixed else "unknown") in failures[0]
    finally:
        engine.close()


def test_web_diagnostics_are_normalized_for_existing_app_log_features(tmp_path: Path) -> None:
    connection = FakeConnection()
    platform = _adapter(tmp_path, connection)
    runtime = platform.connect(URL)

    mark = platform.mark_diagnostics(runtime, "before", clear=True)
    window = platform.diagnostic_window(runtime, since="before", app_id="example.test")

    assert mark["clock"] == "host"
    assert window.lines == ["console | fixture warning"]
    assert window.events[0].level.value == "warning"
    assert ("diagnostics_mark", "before", True) in connection.calls


def test_goal_session_registers_and_restores_browser_state(tmp_path: Path) -> None:
    connection = FakeConnection()
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, connection))
    observation = engine.analyze(source="hierarchy", with_ocr=False)

    started = engine.session_start("verify the fictional checkout", observation=observation)
    finished = engine.session_finish(started["session_id"], allow_incomplete=True)

    assert "browser_session_restore" in started["cleanup"]
    assert ("session_begin", started["session_id"]) in connection.calls
    assert ("session_finish", started["session_id"]) in connection.calls
    assert finished["terminated"] is True


def test_cli_goal_session_baseline_stays_in_the_daemon_that_mutates_it(tmp_path, monkeypatch):
    from android_ui_analyser import cli, daemon

    class StatefulConnection(FakeConnection):
        offline = False

        def __init__(self):
            super().__init__()
            self.baselines = {}

        def set_offline(self, offline):
            self.offline = offline
            return super().set_offline(offline)

        def session_begin(self, session_id):
            self.baselines[session_id] = self.offline
            return super().session_begin(session_id)

        def session_finish(self, session_id):
            self.offline = self.baselines.pop(session_id)
            return super().session_finish(session_id)

    connection = StatefulConnection()
    cfg = _config(tmp_path)
    warm_engine = Engine(cfg, platform=_adapter(tmp_path, connection))
    routed = []

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def call(self, method, **kwargs):
            routed.append(method)
            response = daemon.dispatch(warm_engine, {"cmd": method, "args": kwargs})
            response["response_decorated"] = True
            return response

    monkeypatch.setattr(daemon, "is_running", lambda config: True)
    monkeypatch.setattr(daemon, "running_version", lambda config: daemon._aua_version())
    monkeypatch.setattr(daemon, "running_policy_fingerprint", daemon.policy_config_fingerprint)
    monkeypatch.setattr(daemon, "running_runtime_fingerprint", daemon.runtime_config_fingerprint)
    monkeypatch.setattr(daemon, "DaemonClient", Client)
    monkeypatch.setattr(daemon, "_adopt_client_owner", lambda *a, **kw: None)

    def command(method, **kwargs):
        # Each CLI invocation creates a new Engine; none may connect a disposable page.
        caller = Engine(cfg, platform=_adapter(tmp_path, FakeConnection()))
        monkeypatch.setattr(caller, "_connect_target", lambda *a: pytest.fail("cold context"))
        return cli._route(caller, method, **kwargs)

    try:
        started = command("session_start", goal="verify the fictional checkout")
        command("browser_offline", offline=True)
        assert connection.offline
        finished = command("session_finish", session_id=started["session_id"], allow_incomplete=True)
        assert finished["ok"], finished
        assert not connection.offline
        assert routed == ["session_start", "browser_offline", "session_finish"]
        assert not connection.baselines
    finally:
        warm_engine.close()


def test_web_requires_a_url_and_reports_install_help(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path)
    config.device.serial = None
    platform = WebPlatform(config)
    platform.options = platform.validate_options({})
    with pytest.raises(DeviceError, match="no web URL configured"):
        platform.connect()

    monkeypatch.setattr("importlib.util.find_spec", lambda _name: None)
    with pytest.raises(DeviceError, match="optional Playwright") as exc:
        platform.prepare_host()
    assert "playwright install chromium" in str(exc.value.hint)


def test_playwright_connection_keeps_sync_transport_off_the_async_mcp_thread() -> None:
    calls: list[tuple[str, int]] = []
    executor = ThreadPoolExecutor(max_workers=1)
    owner_thread = executor.submit(threading.get_ident).result()

    class Keyboard:
        def press(self, key: str) -> None:
            calls.append((f"press:{key}", threading.get_ident()))

    class Page:
        keyboard = Keyboard()

        def is_closed(self) -> bool:
            return False

        @property
        def url(self) -> str:
            calls.append(("url", threading.get_ident()))
            return URL

    class Closable:
        def __init__(self, name: str) -> None:
            self.name = name

        def close(self) -> None:
            calls.append((self.name, threading.get_ident()))

    class Playwright:
        def stop(self) -> None:
            calls.append(("playwright", threading.get_ident()))

    connection = PlaywrightConnection(
        executor,
        Playwright(),
        Closable("browser"),
        object(),
        WebLaunchOptions(),
        URL,
    )
    connection._context = Closable("context")
    connection._page = Page()

    async def invoke_like_mcp() -> None:
        assert connection.url == URL
        connection.press("Enter")

    asyncio.run(invoke_like_mcp())
    connection.close()

    assert [name for name, _thread in calls] == [
        "url",
        "press:Enter",
        "context",
        "browser",
        "playwright",
    ]
    assert {thread for _name, thread in calls} == {owner_thread}


def test_web_snapshot_pumps_intercepted_responses_before_reading_dom() -> None:
    calls: list[str] = []
    executor = ThreadPoolExecutor(max_workers=1)

    class Page:
        main_frame = object()
        frames: tuple = ()
        url = URL

        def is_closed(self) -> bool:
            return False

        def wait_for_timeout(self, timeout_ms: int) -> None:
            assert timeout_ms == 0
            calls.append("event-loop")

        def title(self) -> str:
            calls.append("title")
            return "Fixture"

    class Closable:
        def close(self) -> None:
            pass

    class Playwright:
        def stop(self) -> None:
            pass

    connection = PlaywrightConnection(
        executor,
        Playwright(),
        Closable(),
        object(),
        WebLaunchOptions(),
        URL,
    )
    connection._context = Closable()
    connection._page = Page()

    payload = json.loads(connection.snapshot())
    connection.close()

    assert payload["url"] == URL
    assert calls == ["event-loop", "title"]


def test_web_drag_is_a_runtime_capability_and_swipe_stays_a_wheel_scroll(tmp_path: Path) -> None:
    connection = FakeConnection()
    platform = _adapter(tmp_path, connection)
    runtime = platform.connect(URL)

    assert platform.supports("device.drag")
    runtime.drag(40, 500, 300, 200, 400, 150)
    runtime.swipe(180, 500, 180, 200)

    assert connection.calls == [
        ("drag", 40, 500, 300, 200, 400, 150),
        ("scroll", 180, 500, 0, 300),
    ]


def test_playwright_drag_is_a_mouse_press_move_release_at_the_requested_points() -> None:
    events: list[tuple] = []

    class Mouse:
        def move(self, x: int, y: int) -> None:
            events.append(("move", x, y))

        def down(self) -> None:
            events.append(("down",))

        def up(self) -> None:
            events.append(("up",))

        def wheel(self, dx: int, dy: int) -> None:  # pragma: no cover - a drag never scrolls
            events.append(("wheel", dx, dy))

    class Page:
        mouse = Mouse()

        def wait_for_timeout(self, ms: float) -> None:
            events.append(("wait", round(ms)))

    connection = object.__new__(PlaywrightConnection)
    connection._page = Page()
    connection._call = lambda operation: operation()  # type: ignore[method-assign]

    connection.drag(10, 20, 110, 220, 320, 200)

    assert events[:4] == [("move", 10, 20), ("down",), ("wait", 200), ("move", 15, 30)]
    moves = [event for event in events if event[0] == "move"]
    assert len(moves) > 5 and moves[-1] == ("move", 110, 220)
    assert events[-1] == ("up",)
    assert events.index(("up",)) > events.index(("move", 110, 220))
    assert not [event for event in events if event[0] == "wheel"]


def test_playwright_drag_releases_the_button_when_a_move_fails() -> None:
    events: list[str] = []

    class Mouse:
        def move(self, x: int, y: int) -> None:
            if events.count("move") == 2:
                raise RuntimeError("page closed")
            events.append("move")

        def down(self) -> None:
            events.append("down")

        def up(self) -> None:
            events.append("up")

    class Page:
        mouse = Mouse()

        def wait_for_timeout(self, ms: float) -> None:
            return None

    connection = object.__new__(PlaywrightConnection)
    connection._page = Page()
    connection._call = lambda operation: operation()  # type: ignore[method-assign]

    with pytest.raises(RuntimeError):
        connection.drag(0, 0, 50, 50, 200, 0)
    assert events[-1] == "up"


@pytest.mark.parametrize(("name", "pressed"), [("PageDown", "PageDown"), ("End", "End"),
                                               ("ArrowUp", "ArrowUp"), ("page_down", "PageDown")])
def test_web_keys_accept_the_browsers_own_names(tmp_path: Path, name: str, pressed: str) -> None:
    connection = FakeConnection()
    runtime = _adapter(tmp_path, connection).connect(URL)

    runtime.press(name)

    assert connection.calls[-1] == ("press", pressed)


def test_target_click_has_a_separate_budget_and_respects_explicit_settings(tmp_path):
    platform = WebPlatform(_config(tmp_path))
    assert platform.validate_options({})["click_timeout_ms"] == 1800
    assert platform.validate_options({"action_timeout_ms": 3200})["click_timeout_ms"] == 3200
    assert platform.validate_options({"click_timeout_ms": 700})["click_timeout_ms"] == 700
    with pytest.raises(ConfigError):
        platform.validate_options({"click_timeout_ms": 0})


def test_web_compound_queries_share_one_frame_and_refresh_each_poll(tmp_path: Path) -> None:
    class MovingPage(FakeConnection):
        reads = 0

        def snapshot(self):
            self.reads += 1
            text = "Working" if self.reads == 1 else "Saved"
            return super().snapshot().replace("Web fixture", text)

    connection = MovingPage()
    platform = _adapter(tmp_path, connection)
    engine = Engine(_config(tmp_path), platform=platform)
    try:
        runtime = platform.runtime_capability("ui.query_batch", engine.device)
        queries = [("Working", "text"), ("Saved", "text"), ("email", "rid"), ("Email", "desc")]
        assert runtime.find_texts([]) == []
        assert connection.reads == 0
        assert [bool(b) for b in runtime.find_texts(queries)] == [True, False, True, True]
        assert connection.reads == 1
        assert [bool(b) for b in runtime.find_texts(queries)] == [False, True, True, True]
        assert connection.reads == 2
    finally:
        engine.close()


@pytest.mark.parametrize("failure", ["closed", "transient"])
def test_failed_readback_after_a_web_click_never_claims_arrival(tmp_path, failure):
    from android_ui_analyser import cli
    from android_ui_analyser.errors import TargetClosedError
    from android_ui_analyser.observation_contract import build_observation_contract

    class Connection(FakeConnection):
        def snapshot(self):
            if any(row[0] == "click" for row in self.calls):
                if failure == "closed":
                    raise TargetClosedError("page closed", code="web_target_closed")
                raise RuntimeError("private content in the transport exception")
            return super().snapshot()

    connection = Connection()
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, connection))
    try:
        shown = engine.analyze(source="hierarchy", with_ocr=False)
        button = shown.elements[-1].published_id
        if failure == "closed":
            with pytest.raises(TargetClosedError) as err:
                engine.tap(element_id=button, observe=True)
            decoded = cli._daemon_error(err.value.to_dict()["error"])
            assert decoded.to_dict()["error"]["retry_safe"] is False
            assert decoded.code == "web_target_closed"
        else:
            result = engine.tap(element_id=button, observe=True)
            assert result.ok and result.observation_present is False
            assert result.observation_error == "read_failed"
            assert "private content" not in result.model_dump_json()
            contract = build_observation_contract(result.model_dump(mode="json"), command="tap")
            assert contract["action_succeeded"] and not contract["reusable"]
            assert contract["readiness"] == "unconfirmed" and not contract["evidence_fresh"]
        assert sum(row[0] == "click" for row in connection.calls) == 1
    finally:
        engine.close()


@pytest.mark.parametrize("already_visible", [False, True])
def test_web_flow_terminal_click_uses_one_fresh_arrival(tmp_path, monkeypatch, already_visible):
    from android_ui_analyser.agent_compact import compact_result
    from android_ui_analyser.schema import publish_ids

    class Connection(FakeConnection):
        arrived = False

        def diagnostics(self, *, limit, kinds, since_ms):
            return {"ok": True, "events": []}

        def snapshot(self):
            before = "Details ready" if already_visible else "Ready"
            screen = super().snapshot().replace("Web fixture", before)
            if self.arrived:
                return (
                    super().snapshot().replace("Web fixture", "Details ready")
                    .replace("Continue", "Review details").replace("submit", "review")
                )
            return screen

        def click(self, x, y):
            super().click(x, y)
            self.arrived = True

    conn = Connection()
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, conn))
    settles = []
    waits = []
    real_wait = engine.await_predicate

    def wait(*args, **kwargs):
        waits.append(kwargs.get("adopt_action", False))
        return real_wait(*args, **kwargs)

    monkeypatch.setattr(engine, "wait_stable", lambda **kw: settles.append(kw))
    monkeypatch.setattr(engine, "await_predicate", wait)
    try:
        result = engine.flow_run(yaml="""
name: open_details
app: example.test
arrival: text:Details ready
steps:
  - tap: {id: submit}
""")
        assert result["ok"] and result["arrival_verified"]
        assert bool(settles) == already_visible
        assert waits == [not already_visible]
        assert [c for c in conn.calls if c[0] == "target"] == [("target", "submit")]
        compact = compact_result(publish_ids(result))
        assert list(compact).index("arrival_verified") < list(compact).index("elements")
        control = next(row for row in compact["elements"] if row.get("text") == "Review details")
        assert control["id"].startswith("el:")
        if not already_visible:
            assert compact["arrival"]["observation_contract"]["reusable"]
            assert compact["arrival"]["observation"]["elements_ref"] == "#/elements"
            assert compact["new_controls"][0]["id"] == control["id"]
        assert engine.tap(control["id"], observe=False).ok
        assert ("target", "review") in conn.calls
    finally:
        engine.close()
