"""MCP agents can resolve ambiguous controls from the same observation."""

import base64
import io
import json

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image

from android_ui_analyser import icon_sheet, mcp_server
from android_ui_analyser.mcp_profiles import ToolProfile
from conftest import FakeDevice, make_engine, make_png, make_screen_image


def _hierarchy(status, *, count=1):
    icons = "".join(
        f'<node class="android.widget.ImageButton" clickable="true" enabled="true" '
        f'bounds="[{64 * i + 4},4][{64 * i + 60},60]"/>'
        for i in range(count)
    )
    return (
        f'<hierarchy rotation="0">{icons}'
        '<node class="android.widget.Button" clickable="true" enabled="true" '
        f'text="{status}" bounds="[20,80][160,150]"/></hierarchy>'
    )


def _picture(*, count=1, after=False):
    lines = [
        ((64 * i + 11, y, 64 * i + 50, y + 3), (0, 0, 0))
        for i in range(count)
        for y in (16, 29, 42)
    ]
    for i in range(1, count):
        x = i * 64 + 9 + (i % 5) * 9
        lines.append(((x, 7, x + 5, 28 if i < 5 else 56), (0, 0, 0)))
    if after:
        lines = [((30, 13, 34, 50), (255, 0, 0)), ((13, 30, 50, 34), (255, 0, 0))]
    return make_png(720, 180, boxes=[*lines, ((22, 86, 145, 145), (0, 255, 0))])


@pytest.fixture
def icons():
    class Device(FakeDevice):
        def click(self, x, y):
            super().click(x, y)
            self._xml = _hierarchy("Saved")
            self._png = _picture(after=True)

    device = Device(
        hierarchy_xml=_hierarchy("Save"), width=720, height=180, screenshot_bytes=_picture()
    )
    engine = make_engine(device=device, icon_names={"enabled": False}, ocr={"enabled": False})
    try:
        yield engine, device
    finally:
        engine.close()


def _preview(response):
    assert not response.isError, response.content[0].text[:200]
    assert len(response.content) == 2
    data = json.loads(response.content[0].text)
    if "result" in data:
        data.update(data["result"])
    assert response.content[1].mimeType == "image/png"
    image = Image.open(io.BytesIO(base64.b64decode(response.content[1].data)))
    assert image.size == (92, 104)
    assert (0, 255, 0) not in set(image.getdata())
    obs = data.get("observation", data)
    handle = next(el["id"] for el in obs["elements"] if el.get("clickable") and not el.get("text"))
    assert handle.startswith("el:")
    assert data["icon_sheet"]["tiles"] == [{"tile": 1, "id": handle}]
    return data, image


# The Mac set answers in text with a name for each control, so it offers no icon pictures.
@pytest.mark.parametrize("profile", [p for p in ToolProfile if p is not ToolProfile.mac])
def test_uses_the_final_picture_without_an_extra_capture(icons, profile):
    engine, device = icons
    engine._mcp_agent_response = profile == ToolProfile.full
    server = mcp_server.build_server(engine, tool_profile=profile)

    async def run():
        async with create_connected_server_and_client_session(server) as client:
            cat = {t.name: t.inputSchema["properties"] for t in (await client.list_tools()).tools}
            for name in ("analyze_screen", "session_start", "tap_and_analyze"):
                assert cat[name]["with_icons"]["type"] == "boolean"
            args = {"source": "hierarchy", "with_ocr": False, "with_image": False}
            first = await client.call_tool("analyze_screen", {**args, "with_icons": True})
            state, before = _preview(first)
            assert device.screenshot_calls == 1
            rows = state.get("observation", state)["elements"]
            save = next(row["id"] for row in rows if row.get("text") == "Save")
            after = await client.call_tool(
                "tap_and_analyze",
                {
                    "id": save,
                    "until": "text:Saved",
                    "until_timeout": 1500,
                    "with_icons": True,
                },
            )
            state, current = _preview(after)
            assert state["observation_contract"]["readiness"] == "ready"
            assert before.getpixel((46, 44))[0] < 60
            assert current.getpixel((46, 44))[0] > 210 and current.getpixel((46, 44))[1] < 60
            assert len([op for op, _ in device.calls if op == "click"]) == 1
            plain = await client.call_tool("analyze_screen", args)
            assert len(plain.content) == 1 and '"icon_sheet"' not in plain.content[0].text

    anyio.run(run)


def test_tiles_follow_visible_ids_only_and_never_grant_a_numeric_target(icons):
    engine, device = icons
    device._xml = _hierarchy("Save", count=10)
    device._png = _picture(count=10)
    frame = engine.analyze(source="hierarchy", with_image=False)
    rows = frame.as_dict()["elements"][:10][::-1]
    rendered = icon_sheet.render_icon_sheet(
        frame,
        engine._last_analyze_image,
        {"elements": rows},
        fingerprint=frame.meta.fingerprint,
    )
    assert rendered
    png, tiles = rendered
    assert Image.open(io.BytesIO(png)).size == (368, 208)
    assert tiles == [{"tile": i + 1, "id": row["id"]} for i, row in enumerate(rows[:8])]


def test_no_sheet_when_evidence_is_mismatched_hidden_or_sensitive(icons):
    engine, _ = icons
    frame = engine.analyze(source="hierarchy", with_image=False)
    pixels = engine._last_analyze_image
    payload = frame.as_dict()
    fingerprint = frame.meta.fingerprint
    render = icon_sheet.render_icon_sheet
    assert render(frame, pixels, payload, fingerprint=fingerprint)
    assert not render(frame, pixels, payload, fingerprint="another")
    assert not render(frame, make_screen_image(3, 5), payload, fingerprint=fingerprint)
    other = type(pixels)(_picture(after=True), width=720, height=180)
    assert not render(frame, other, payload, fingerprint=fingerprint)
    for fields in (
        {"ok": False},
        {"elements": []},
        {"elements": [{"id": "el:elsewhere"}]},
        {"stale_risk": "moved"},
        {"observation_contract": {"evidence_fresh": False}},
        {"observation_contract": {"readiness": "unmet"}},
    ):
        assert not render(frame, pixels, {**payload, **fields}, fingerprint=fingerprint)
    protected = frame.elements[0].model_copy(update={"password": True, "clickable": False})
    frame.elements.append(protected)
    assert not render(frame, pixels, payload, fingerprint=fingerprint)


def test_broken_renderer_cannot_fail_a_successful_tool(icons, monkeypatch):
    engine, _ = icons
    frame = engine.analyze(source="hierarchy", with_image=False)
    payload = frame.as_dict()

    def broken(*args, **kwargs):
        raise OSError("the preview failed")

    monkeypatch.setattr(icon_sheet, "render_icon_sheet", broken)
    assert mcp_server._icon_block(engine, payload, frame.meta.fingerprint) is None
    assert "icon_sheet" not in payload
