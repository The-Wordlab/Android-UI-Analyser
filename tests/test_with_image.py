"""``--with-image`` — raw screenshot return on analyze, actions, and MCP.

The agent-facing contract: any perception or action call can also hand back the actual
pixels (path in ``meta.raw_image``), so vision-capable callers can *see* the screen they
just addressed. Over MCP only ``screenshot`` answers with the picture inline.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
from mcp.shared.memory import create_connected_server_and_client_session

from android_ui_analyser.engine import Engine
from android_ui_analyser.mcp_server import build_server
from conftest import FakeDevice, make_config

HIERARCHY_XML = """<?xml version="1.0" encoding="UTF-8"?>
<hierarchy rotation="0">
  <node index="0" class="android.widget.TextView" text="Hello" bounds="[0,0][1080,120]"/>
  <node index="1" class="android.widget.Button" text="Continue"
        resource-id="com.test.app:id/continue_btn" clickable="true" enabled="true"
        bounds="[40,200][1040,320]"/>
</hierarchy>"""

PNG_MAGIC = b"\x89PNG"


def _engine() -> Engine:
    return Engine(make_config(), device=FakeDevice(hierarchy_xml=HIERARCHY_XML))


def test_analyze_with_image_saves_raw_screenshot_and_sets_meta() -> None:
    result = _engine().analyze(source="hierarchy", with_image=True)

    assert result.meta.raw_image is not None
    saved = Path(result.meta.raw_image)
    assert saved.exists()
    assert saved.read_bytes()[:4] == PNG_MAGIC
    assert "screen" in saved.name


def test_analyze_with_image_honours_explicit_path(tmp_path: Path) -> None:
    out = tmp_path / "shot.png"

    result = _engine().analyze(source="hierarchy", with_image=str(out))

    assert result.meta.raw_image == str(out)
    assert out.exists()


def test_analyze_saves_a_frame_by_default() -> None:
    """The frame is free to keep: OCR and the visual stable keys already decoded it.

    It used to be discarded unless asked for, which left `meta.raw_image` null and took away
    the one escape hatch from the element view — an agent that could not explain what the tree
    was showing it had no picture to look at.
    """
    result = _engine().analyze(source="hierarchy")

    assert result.meta.raw_image is not None
    assert Path(result.meta.raw_image).exists()


def test_with_image_false_forces_the_frame_off() -> None:
    """`False` is the off switch, and it must beat the session default.

    Internal polling reads rely on this: a wait can analyze once per poll, so a screenshot it
    could not decline would land inside the loop.
    """
    result = _engine().analyze(source="hierarchy", with_image=False)

    assert result.meta.raw_image is None


def test_auto_named_frames_stay_bounded() -> None:
    """An always-on default cannot be allowed to grow the runs directory without a limit."""
    engine = _engine()
    engine.MAX_RUN_FRAMES = 3
    for _ in range(6):
        engine.analyze(source="hierarchy", no_cache=True)

    run_dir = Path(engine.config.cache.dir).expanduser() / "runs"
    frames = list(run_dir.glob("*_screen_*.png"))
    assert len(frames) <= 3, f"{len(frames)} frames kept, cap is 3"


def test_sequential_captures_never_clobber_each_other() -> None:
    engine = _engine()

    first = engine.analyze(source="hierarchy", with_image=True)
    second = engine.analyze(source="hierarchy", with_image=True)

    assert first.meta.raw_image != second.meta.raw_image
    assert Path(first.meta.raw_image).exists()
    assert Path(second.meta.raw_image).exists()


def test_tap_with_image_lands_in_observation() -> None:
    engine = _engine()
    analyzed = engine.analyze(source="hierarchy")
    button = next(e for e in analyzed.elements if e.text == "Continue")

    result = engine.tap(button.id, with_image=True)

    assert result.observation is not None
    raw = result.observation.meta.raw_image
    assert raw is not None
    assert Path(raw).exists()


def test_tap_can_decline_a_session_image_without_an_arrival_predicate() -> None:
    engine = _engine()
    engine._default_with_image = True
    first = engine.analyze(source="hierarchy", with_image=False)
    button = next(e for e in first.elements if e.text == "Continue")
    result = engine.tap(button.id, with_image=False)
    assert result.observation is not None
    assert result.observation.meta.raw_image is None


def test_mcp_analyze_names_the_frame_without_attaching_it() -> None:
    server = build_server(_engine())

    async def run():  # type: ignore[no-untyped-def]
        async with create_connected_server_and_client_session(server) as client:
            return await client.call_tool(
                "analyze_screen", {"source": "hierarchy", "with_image": True}
            )

    result = anyio.run(run)
    assert not result.isError, result
    assert [block.type for block in result.content] == ["text"]
    meta = json.loads(result.content[0].text)["meta"]
    assert Path(meta["raw_image"]).read_bytes().startswith(PNG_MAGIC)
    assert "raw_image_url" not in meta


def test_mcp_action_names_the_frame_without_attaching_it() -> None:
    engine = _engine()
    button = next(e for e in engine.analyze(source="hierarchy").elements if e.text == "Continue")
    server = build_server(engine)

    async def run():  # type: ignore[no-untyped-def]
        async with create_connected_server_and_client_session(server) as client:
            return await client.call_tool(
                "tap_and_analyze", {"id": str(button.id), "with_image": True}
            )

    result = anyio.run(run)
    assert not result.isError, result
    assert [block.type for block in result.content] == ["text"]
    meta = json.loads(result.content[0].text)["observation"]["meta"]
    assert Path(meta["raw_image"]).is_file()


def test_mcp_screenshot_returns_inline_image_block(tmp_path: Path) -> None:
    server = build_server(_engine())
    out = tmp_path / "mcp_shot.png"

    async def run():  # type: ignore[no-untyped-def]
        async with create_connected_server_and_client_session(server) as client:
            return await client.call_tool("screenshot", {"path": str(out)})

    result = anyio.run(run)
    assert not result.isError, result
    kinds = [getattr(block, "type", None) for block in result.content]
    assert "image" in kinds


def test_session_with_image_default(tmp_path: Path) -> None:
    """Config/session default attaches raw_image without a per-call flag."""
    cfg = make_config(output={"with_image": True}, cache={"dir": str(tmp_path)})
    device = FakeDevice(hierarchy_xml=HIERARCHY_XML)
    engine = Engine(cfg, device=device)
    assert engine._default_with_image is True
    result = engine.analyze(source="hierarchy")
    assert result.meta.raw_image
    assert Path(result.meta.raw_image).is_file()


def test_private_handle_validation_does_not_save_or_replace_a_named_screenshot(tmp_path):
    path = tmp_path / "agent.png"
    cfg = make_config(
        output={"with_image": str(path)}, cache={"dir": str(tmp_path)},
        ocr={"enabled": False}, capture={"enabled": False},
    )
    device = FakeDevice(hierarchy_xml=HIERARCHY_XML)
    engine = Engine(cfg, device=device)
    try:
        shown = engine.analyze(source="hierarchy", with_image=False)
        target = next(row for row in shown.elements if row.text == "Continue")
        assert target.handle
        before = device.screenshot_calls
        fresh = engine._resolve_action_key(target.handle)
        assert fresh.resource_id == target.resource_id
        assert device.screenshot_calls == before
        assert not path.exists()
        assert engine.analyze(source="hierarchy").meta.raw_image == str(path)
        assert path.read_bytes().startswith(PNG_MAGIC)
    finally:
        engine.close()
