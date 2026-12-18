"""MCP reaches the flow, mock and flag features the CLI has, so remote agents can use them."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from android_ui_analyser import mcp_http
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import UsageError
from android_ui_analyser.mcp_server import _dispatch, _tool_definitions
from conftest import FakeDevice, make_config

FLOW = """name: open_reports
app: com.example.app
steps:
  - launch_app: com.example.app
  - tap: "Reports"
"""


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    config = make_config(memory={"dir": str(tmp_path / "memory")})
    config.cache.dir = str(tmp_path / "cache")
    return Engine(config, device=FakeDevice())


def test_the_new_tools_are_in_the_catalogue() -> None:
    tools = {tool.name: tool.inputSchema for tool in _tool_definitions()}
    assert {"flow_show", "mock_list", "mock_clear"} <= set(tools)
    assert "yaml" in tools["flow_save"]["properties"]
    assert "flags" in tools["flags_apply_and_analyze"]["properties"]


def test_a_flow_saved_as_yaml_reads_back_and_saves_again_only_with_force(engine: Engine) -> None:
    saved = _dispatch(engine, "flow_save", {"name": "open_reports", "yaml": FLOW})
    shown = _dispatch(engine, "flow_show", {"name": "open_reports"})

    assert saved["saved"] is True and shown["path"] == saved["path"]
    assert "Reports" in shown["yaml"]
    with pytest.raises(UsageError, match="already exists"):
        _dispatch(engine, "flow_save", {"name": "open_reports", "yaml": FLOW})
    edited = shown["yaml"].replace("Reports", "Settings")
    _dispatch(engine, "flow_save", {"name": "open_reports", "yaml": edited, "force": True})
    assert "Settings" in _dispatch(engine, "flow_show", {"name": "open_reports"})["yaml"]


def test_mock_rules_are_listed_and_cleared_one_or_all(engine: Engine, monkeypatch: Any) -> None:
    calls: list[tuple[str, Any]] = []
    monkeypatch.setattr(engine, "mock_list", lambda: calls.append(("list", None)) or {"ok": True})
    monkeypatch.setattr(engine, "mock_rm", lambda rule_id: calls.append(("rm", rule_id)) or {})
    monkeypatch.setattr(engine, "mock_clear", lambda: calls.append(("clear", None)) or {})

    _dispatch(engine, "mock_list", {})
    _dispatch(engine, "mock_clear", {"rule_id": "r2"})
    _dispatch(engine, "mock_clear", {})

    assert calls == [("list", None), ("rm", "r2"), ("clear", None)]


def test_inline_flags_are_set_for_the_package(engine: Engine, monkeypatch: Any) -> None:
    seen: dict[str, Any] = {}

    def flags_set(package: str, assignments: dict[str, str], **kwargs: Any) -> dict[str, Any]:
        seen.update(package=package, assignments=assignments, restart=kwargs["restart"])
        return {"ok": True}

    monkeypatch.setattr(engine, "flags_set", flags_set)
    args = {"package": "com.example.app", "flags": {"new_home": True, "limit": 3}}

    _dispatch(engine, "flags_apply_and_analyze", args)

    assert seen == {
        "package": "com.example.app",
        "assignments": {"new_home": "true", "limit": "3"},
        "restart": True,
    }
    with pytest.raises(UsageError, match="package"):
        _dispatch(engine, "flags_apply_and_analyze", {"flags": {"new_home": True}})
    with pytest.raises(UsageError, match="path or inline flags"):
        _dispatch(engine, "flags_apply_and_analyze", {})


def test_over_http_a_recorded_cassette_is_copied_into_the_workspace(
    engine: Engine, tmp_path: Path, monkeypatch: Any
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv(mcp_http.WORKSPACE_ENV, str(workspace))
    cassette = tmp_path / "memory" / "cassettes" / "checkout.yaml"
    cassette.parent.mkdir(parents=True)
    cassette.write_text("name: checkout\n")
    stopped = {"ok": True, "action": "mock-record-stop", "name": "checkout", "path": str(cassette)}
    monkeypatch.setattr(engine, "mock_record", lambda action, name=None: dict(stopped))

    result = _dispatch(engine, "mock_record", {"action": "stop"})

    assert result["workspace_path"] == str(workspace / "cassettes" / "checkout.yaml")
    assert Path(result["workspace_path"]).read_text() == "name: checkout\n"
