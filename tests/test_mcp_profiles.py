"""A smaller opt-in catalogue must preserve schemas, dispatch and the full default."""

import json

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from typer.testing import CliRunner

from android_ui_analyser import mcp_server
from android_ui_analyser.capabilities import render_mcp_instructions
from android_ui_analyser.cli import app
from android_ui_analyser.engine import Engine
from android_ui_analyser.mcp_profiles import MAC_TOOLS, WEB_TOOL_NAMES, ToolProfile
from conftest import FakeDevice, make_config


def _engine():
    return Engine(make_config(), device=FakeDevice())


@pytest.mark.parametrize("profile", list(ToolProfile))
def test_chat_name_in_every_profile(profile):
    engine = _engine()
    try:
        server = mcp_server.build_server(engine, tool_profile=profile)
        options = server.create_initialization_options()
        assert options.server_name == "AuA"
        assert "Call this tool AuA in chat. Never expand its name." in options.instructions
    finally:
        engine.close()


@pytest.mark.parametrize("profile", [None, "full"])
def test_full_profile_preserves_the_entire_catalogue_and_instructions(profile):
    server = mcp_server.build_server(
        _engine(), **({} if profile is None else {"tool_profile": profile})
    )
    assert server.instructions == render_mcp_instructions()

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            assert (await client.list_tools()).tools == mcp_server._tool_definitions()

    anyio.run(run)


def test_web_profile_is_exact_and_preserves_schemas():
    expected = {
        "companion_status",
        "desktop_access",
        "configure",
        "session_start",
        "session_progress",
        "session_walk",
        "session_review",
        "session_finish",
        "analyze_screen",
        "has",
        "tap_and_analyze",
        "input_and_analyze",
        "select_option",
        "upload_and_analyze",
        "clear_and_analyze",
        "swipe_and_analyze",
        "drag_and_analyze",
        "key_and_analyze",
        "scroll_and_analyze",
        "scroll_to_and_analyze",
        "wait_and_analyze",
        "wait_changed_and_analyze",
        "wait_stable_and_analyze",
        "await_and_analyze",
        "expect_and_analyze",
        "screenshot",
        "inspect",
        "open_link_and_analyze",
        "orient",
        "reach",
        "goto",
        "map_find",
        "flow_list",
        "flow_show",
        "flow_run",
        "flow_save",
        "flow_delete",
        "browser_status",
        "browser_logs",
        "browser_storage",
        "browser_network",
        "browser_cors",
        "browser_proxy",
        "browser_har",
        "browser_mock",
        "browser_pages",
        "browser_trace",
        "report_guide",
        "report_player",
        "report_publish",
    }
    assert expected == WEB_TOOL_NAMES
    server = mcp_server.build_server(_engine(), tool_profile="web")
    assert "analyze_screen next" not in server.instructions
    assert "do not follow them with analyze_screen" in server.instructions
    assert "a11y_scroll" not in server.instructions
    assert "prepare_start" not in server.instructions

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            listed = (await client.list_tools()).tools
            assert {tool.name for tool in listed} == expected
            assert listed == [t for t in mcp_server._tool_definitions() if t.name in expected]

    anyio.run(run)


def test_web_profile_rejects_cached_hidden_tool_before_dispatch(monkeypatch):
    server = mcp_server.build_server(_engine(), tool_profile="web")
    monkeypatch.setattr(
        mcp_server, "_dispatch", lambda *args: pytest.fail("hidden tool dispatched")
    )

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool("database_execute", {})
            assert result.isError
            assert json.loads(result.content[0].text)["error"]["code"] == "tool_profile_unavailable"

    anyio.run(run)


def test_web_profile_still_validates_listed_tool_arguments(monkeypatch):
    server = mcp_server.build_server(_engine(), tool_profile="web")
    monkeypatch.setattr(
        mcp_server, "_dispatch", lambda *args: pytest.fail("invalid tool dispatched")
    )

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            result = await client.call_tool("browser_pages", {"action": "invented"})
            assert result.isError
            assert "Input validation error" in result.content[0].text

    anyio.run(run)


def test_web_profile_uses_existing_engine_dispatch_and_capability_errors(monkeypatch):
    engine = _engine()
    monkeypatch.setattr(engine, "browser_status", lambda: {"ok": True, "marker": "shared-engine"})
    server = mcp_server.build_server(engine, tool_profile="web")

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            status = await client.call_tool("browser_status", {})
            assert json.loads(status.content[0].text)["marker"] == "shared-engine"
            # The profile does not switch the configured adapter or pretend native targets
            # provide web capabilities. An unsupported listed operation keeps its typed error.
            logs = await client.call_tool("browser_logs", {})
            assert (
                json.loads(logs.content[0].text)["error"]["code"]
                == "platform_capability_unsupported"
            )

    anyio.run(run)


@pytest.mark.parametrize("entry", ["build", "stdio"])
def test_invalid_programmatic_profile_fails_before_runtime_start(monkeypatch, entry):
    engine = _engine()
    monkeypatch.setattr(engine, "capture_service_start", lambda: pytest.fail("started capture"))
    monkeypatch.setattr(
        mcp_server, "build_default_engine", lambda *args: pytest.fail("built engine")
    )
    with pytest.raises(ValueError, match="invalid-profile"):
        if entry == "build":
            mcp_server.build_server(engine, tool_profile="invalid-profile")
        else:
            mcp_server.run_stdio(tool_profile="invalid-profile")


@pytest.mark.parametrize(
    ("args", "env", "expected"),
    [
        ([], {}, ToolProfile.full),
        (["--tool-profile", "web"], {}, ToolProfile.web),
        ([], {"AUA_MCP_TOOL_PROFILE": "web"}, ToolProfile.web),
        (["--tool-profile", "full"], {"AUA_MCP_TOOL_PROFILE": "web"}, ToolProfile.full),
    ],
)
def test_cli_profile_and_environment_are_forwarded(monkeypatch, args, env, expected):
    monkeypatch.delenv("AUA_MCP_TOOL_PROFILE", raising=False)
    calls = []
    monkeypatch.setattr(mcp_server, "run_stdio", lambda config, **kwargs: calls.append(kwargs))
    result = CliRunner().invoke(app, ["mcp", *args], env=env)
    assert result.exit_code == 0, result.output
    assert calls == [{"tool_profile": expected}]


@pytest.mark.parametrize(
    "args,env", [(["--tool-profile", "unknown"], {}), ([], {"AUA_MCP_TOOL_PROFILE": "unknown"})]
)
def test_invalid_cli_profile_fails_without_starting_server(monkeypatch, args, env):
    monkeypatch.setattr(mcp_server, "run_stdio", lambda *a, **kw: pytest.fail("started server"))
    result = CliRunner().invoke(app, ["mcp", *args], env=env)
    assert result.exit_code == 2
    assert "unknown" in result.output
    assert "full" in result.output and "web" in result.output


def test_compact_profile_keeps_the_verified_loop_and_rejects_unlisted_tools():
    from android_ui_analyser.mcp_profiles import COMPACT_WEB_TOOLS
    from conftest import FIXTURES

    device = FakeDevice(hierarchy_xml=(FIXTURES / "normal_views.xml").read_text())
    server = mcp_server.build_server(Engine(make_config(), device=device), tool_profile="web-compact")

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert tools.keys() == COMPACT_WEB_TOOLS < WEB_TOOL_NAMES
            assert {"scroll_and_analyze", "goto", "flow_run", "flow_list"} <= tools.keys()
            assert "full_result" in tools["analyze_screen"].inputSchema["properties"]
            assert {name for name in WEB_TOOL_NAMES if name.startswith("browser_")} <= tools.keys()
            hidden = await client.call_tool("flow_delete", {})
            assert hidden.isError and "tool_profile_unavailable" in hidden.content[0].text
            read = await client.call_tool("analyze_screen", {"no_cache": True})
            full = await client.call_tool("analyze_screen", {"full_result": True})
            a, b = [json.loads(x.content[0].text) for x in (read, full)]
            assert a["elements"] and [e["id"] for e in a["elements"]] == [
                e["id"] for e in b["elements"]
            ]
            assert "center" in b["elements"][0] and "center" not in a["elements"][0]
            assert a["meta"]["observation_contract"]["evidence_fresh"]
            assert len(read.content[0].text) < len(full.content[0].text)

    anyio.run(run)


def test_compact_results_keep_ambiguity_state_and_negative_evidence():
    from android_ui_analyser.agent_compact import compact_result

    rows = [
        {"id": "el:a", "text": "Next", "bounds": [2, 4, 9, 8], "enabled": False},
        {"id": "el:b", "text": "Next", "bounds": [2, 9, 9, 16], "pointer_blocked": True},
        {"id": "el:c", "text": "Option", "checkable": True, "checked": False,
         "source": "ocr", "confidence": 0.4, "id_reusable": False, "selector": {"rid": "box"}},
    ]
    error = {"status": "warning", "events": [{"message": "Request failed"}]}
    data = {
        "ok": True, "await_outcome": "settled-unmet",
        "observation_contract": {"evidence_fresh": False, "readiness": "unmet"},
        "observation": {"elements": rows, "meta": {"browser_diagnostics": error}},
    }
    small = compact_result(data)
    assert small == data
    assert compact_result({"ok": False, "error": {"result": data}})["error"]["result"] == data


def test_route_change_does_not_make_old_navigation_controls_new():
    from android_ui_analyser.agent_compact import compact_result

    labels = ["Home", "Catalog", "Help", "Profile", "Review details"]
    elements = [
        {"id": f"el:{i}", "clickable": True, "text": label}
        for i, label in enumerate(labels)
    ]
    data = {
        "action": "tap", "ok": True,
        "change": {"activity_changed": True, "text_added": ["Review details"]},
        "observation_contract": {"readiness": "ready", "reusable": True, "evidence_fresh": True},
        "observation": {
            "elements": elements,
            "meta": {"element_diff": {"added": [row["id"] for row in elements]}},
        },
    }
    assert compact_result(data)["new_controls"] == [{"id": "el:4", "label": "Review details"}]
    data["change"]["activity_changed"] = False
    assert compact_result(data)["new_controls"][0]["id"] == "el:4"


def test_compact_action_leads_with_the_verdict_and_only_unambiguous_new_controls():
    from android_ui_analyser.agent_compact import compact_result

    rows = [
        {"id": f"el:{i}", "text": label, "clickable": True}
        for i, label in enumerate(["Next", "NEXT", "Send", "Update", "Apply", "Save", "Read"])
    ]
    rows[2]["pointer_blocked"] = True
    rows[3]["enabled"] = False
    rows[4]["id_reusable"] = False
    rows[5]["password"] = True
    rows.append({"id": "el:7", "content_desc": "Home", "named_by": "guess", "clickable": True})
    meta = {"element_diff": {"added": [r["id"] for r in rows]}}
    data = {
        "ok": True, "action": "tap", "observation": {"elements": rows, "meta": meta},
        "observation_contract": {"evidence_fresh": True, "reusable": True, "readiness": "ready"},
        "await_outcome": "satisfied",
    }
    result = compact_result(data)
    assert list(result)[:4] == ["ok", "action", "await_outcome", "observation_contract"]
    assert result["new_controls"] == [{"id": "el:6", "label": "Read"}]
    assert result["observation"]["elements"] == rows
    meta["element_diff"]["added"] = []
    assert "new_controls" not in compact_result(data)
    data["change"] = {"text_added": ["Read"]}
    assert compact_result(data)["new_controls"] == result["new_controls"]
    assert "new_controls" not in compact_result({**data, "stale_risk": "still loading"})
    meta["browser_diagnostics"] = {
        "status": "ok", "truncated": True,
        "events": [{"level": "error", "status": 503, "message": "untrusted", "url": "private"}],
    }
    failed = compact_result(data)
    assert failed["browser_issues"] == {"error": 1, "http": [503], "incomplete": True}
    assert "new_controls" not in failed
    assert failed["observation"]["meta"]["browser_diagnostics"] == meta["browser_diagnostics"]


def test_compact_context_changes_return_new_ids_without_extra_read(monkeypatch):
    from conftest import FIXTURES

    device = FakeDevice(hierarchy_xml=(FIXTURES / "normal_views.xml").read_text())
    engine = Engine(make_config(), device=device)
    changes = []

    def change(page_id):
        changes.append(page_id)
        return {"action": "browser-page-select", "ok": True}

    monkeypatch.setattr(engine, "browser_page_select", change)
    server = mcp_server.build_server(engine, tool_profile="web-compact")

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            args = {"action": "select", "page_id": "page-2"}
            success = await client.call_tool("browser_pages", args)
            result = json.loads(success.content[0].text)
            assert result["observation_present"] and result["observation"]["elements"]
            assert result["observation_contract"]["reusable"]

            def failed(**kwargs):
                raise RuntimeError("tab closed")

            monkeypatch.setattr(engine, "analyze", failed)
            closed = await client.call_tool("browser_pages", args)
            result = json.loads(closed.content[0].text)
            assert result["ok"] and not result["observation_present"]
            assert not result["observation_contract"]["reusable"]
            assert changes == ["page-2", "page-2"]

    anyio.run(run)


@pytest.mark.parametrize(("tool", "args", "method"), [
    ("browser_storage", {"action": "import", "path": "fixture.json"}, "browser_storage_import"),
    ("browser_storage", {"action": "clear"}, "browser_storage_clear"),
    ("browser_storage", {"action": "reset"}, "browser_reset"),
    ("browser_storage", {"action": "cache_clear"}, "browser_cache_clear"),
    ("browser_har", {"action": "clear"}, "browser_har_clear"),
])
def test_compact_context_replacement_returns_the_new_page_once(monkeypatch, tool, args, method):
    from conftest import FIXTURES

    device = FakeDevice(hierarchy_xml=(FIXTURES / "normal_views.xml").read_text())
    engine = Engine(make_config(), device=device)
    calls = []

    def replace(*args):
        calls.append(method)
        return {"action": method, "ok": True}

    monkeypatch.setattr(engine, method, replace)
    server = mcp_server.build_server(engine, tool_profile="web-compact")

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            response = await client.call_tool(tool, args)
            result = json.loads(response.content[0].text)
            assert result["observation_present"] and result["observation"]["elements"]
            assert result["observation_contract"]["reusable"]
            assert calls == [method]

    anyio.run(run)


def test_storage_inspection_does_not_read_the_page_again(monkeypatch):
    engine = _engine()
    monkeypatch.setattr(engine, "browser_storage", lambda **kw: {"ok": True, "count": 2})
    monkeypatch.setattr(engine, "analyze", lambda **kw: pytest.fail("unexpected page read"))
    server = mcp_server.build_server(engine, tool_profile="web-compact")

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            response = await client.call_tool("browser_storage", {"action": "show"})
            result = json.loads(response.content[0].text)
            assert result["count"] == 2 and "observation" not in result

    anyio.run(run)


def test_context_change_scopes_diagnostics_to_the_new_page(monkeypatch):
    from conftest import FIXTURES

    device = FakeDevice(hierarchy_xml=(FIXTURES / "normal_views.xml").read_text())
    engine = Engine(make_config(), device=device)
    read = engine.analyze
    boundaries = []

    def spy(**kwargs):
        boundaries.append(kwargs["diagnostics_since_ms"])
        return read(**kwargs)

    monkeypatch.setattr(engine, "analyze", spy)
    result = {"ok": True, "action": "browser-proxy-clear"}
    mcp_server._observe_context_change(engine, result, since_ms=2000)
    assert boundaries == [2000]
    assert result["observation_present"]


def test_compact_action_puts_the_verified_result_and_nested_control_before_the_page():
    from android_ui_analyser.agent_compact import compact_result

    rows = [
        {"id": "el:save", "text": "Review", "clickable": True},
        {"id": "el:label", "text": "Review", "parent": "el:save"},
        {"id": "el:edge", "text": "Next", "clickable": True, "clipped": True},
        {"id": "el:busy", "text": "More", "clickable": True, "busy": True},
    ]
    meta = {"raw_image": "qa.png", "fingerprint": "page-id"}
    data = {
        "ok": True, "action": "tap", "observation": {"elements": rows, "meta": meta},
        "observation_contract": {
            "evidence_fresh": True, "reusable": True, "readiness": "ready", "image_path": "qa.png",
        },
        "await_outcome": "satisfied", "await_terms": [{"term": "text:Review", "satisfied": True}],
        "change": {"text_added": ["Review", "Next", "More"]},
        "note": "No separate analyze needed; state is in observation.",
        "capture_evidence": {"state": "recording", "ref": "cap:1", "owner": "worker", "expires_ms": 8},
        "goal_progress": {"next_call": {
            "kind": "manual_observation", "executes": False, "cli": "No call", "reason": "Inspect",
        }},
    }
    out = compact_result(data)
    assert out["new_controls"] == [{"id": "el:save", "label": "Review"}]
    assert out["observation"]["elements"] == rows
    assert out["observation"]["meta"] == meta
    assert "note" not in out
    assert out["capture_evidence"] == {"ref": "cap:1", "state": "recording", "expires_ms": 8}
    assert out["goal_progress"]["next_call"] == {"kind": "manual_observation", "executes": False}
    assert compact_result(out) == out
    for field in ("new_controls", "await_terms", "change"):
        assert list(out).index(field) < list(out).index("observation")
    rows.append({"id": "el:another", "text": "Review", "clickable": True})
    assert "new_controls" not in compact_result(data)
    assert compact_result({**data, "note": "Check for conflicts."})["note"] == "Check for conflicts."
    data["observation_contract"]["reusable"] = False
    assert compact_result(data)["capture_evidence"] == data["capture_evidence"]


@pytest.mark.parametrize("profile", list(ToolProfile))
def test_local_access_does_not_switch_or_read_the_active_device(profile, monkeypatch):
    engine = _engine()
    original_platform, original_device = engine.platform, engine._device
    requested = []

    def check(*, request=False):
        requested.append(request)
        return {"ok": False, "status": "cancelled" if request else "missing"}

    monkeypatch.setattr(engine, "desktop_access", check)
    monkeypatch.setattr(engine, "begin_device_use", lambda: pytest.fail("desktop touched device"))
    server = mcp_server.build_server(engine, tool_profile=profile)
    assert "desktop_access()" in server.instructions

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert tools["desktop_access"].inputSchema["properties"].keys() == {"request"}
            for args, status in (({}, "missing"), ({"request": True}, "cancelled")):
                result = await client.call_tool("desktop_access", args)
                assert not result.isError and json.loads(result.content[0].text)["status"] == status
            for invalid in ({"request": "true"}, {"message": "page-provided"}, {"app": "unknown"}):
                result = await client.call_tool("desktop_access", invalid)
                assert result.isError

    try:
        anyio.run(run)
        assert requested == [False, True]
        assert engine.platform is original_platform and engine._device is original_device
    finally:
        engine.close()


@pytest.mark.parametrize("profile", list(ToolProfile))
@pytest.mark.parametrize("env", ["AUA_MCP_PUBLIC_URL", "AUA_REMOTE_WORKSPACE"])
def test_remote_access_is_never_listed_or_dispatched(profile, monkeypatch, env):
    engine = _engine()
    monkeypatch.setattr(engine, "desktop_access", lambda **kw: pytest.fail("remote desktop check"))
    monkeypatch.setenv(env, "remote")
    server = mcp_server.build_server(engine, tool_profile=profile)
    assert "desktop_access" not in server.instructions

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            assert "desktop_access" not in {t.name for t in (await client.list_tools()).tools}
            result = await client.call_tool("desktop_access", {"request": True})
            assert result.isError and "tool_profile_unavailable" in result.content[0].text

    try:
        anyio.run(run)
    finally:
        engine.close()


def test_the_mac_profile_is_small_and_complete():
    full = {tool.name for tool in mcp_server._tool_definitions()}
    assert full >= MAC_TOOLS

    async def sizes():
        found = {}
        for profile in ("full", "mac"):
            server = mcp_server.build_server(_engine(), tool_profile=profile)
            async with create_connected_server_and_client_session(server) as client:
                tools = (await client.list_tools()).tools
                found[profile] = tools, sum(len(tool.model_dump_json()) for tool in tools)
        return found

    found = anyio.run(sizes)
    tools, size = found["mac"]
    assert {tool.name for tool in tools} == MAC_TOOLS
    assert size < 0.12 * found["full"][1]
    do = next(tool for tool in tools if tool.name == "do_and_analyze")
    assert set(do.inputSchema["properties"]) >= {"steps", "allow_destructive"}
    for tool in tools:
        assert set(tool.inputSchema.get("required", ())) <= set(tool.inputSchema.get("properties", {}))
