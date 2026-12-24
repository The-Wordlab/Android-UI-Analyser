"""A folded panel that a Mac app leaves in its tree is not on the screen.

Measured on 2026-12-24: a chat app kept its call bar in the tree at the place of the chat header.
AuA listed an "End call" button with no call running and named the screen after it.
"""

from __future__ import annotations

import io
import threading
import time

import pytest
from PIL import Image, ImageDraw

from android_ui_analyser.memory import title_of
from android_ui_analyser.platforms import macos_runtime, macos_tree
from android_ui_analyser.platforms.geometry import DisplayGeometry
from android_ui_analyser.platforms.macos_visibility import BoundedReader, drawn_nodes
from fake_chat_mac import BODY, CALL, WINDOW, ChatMac, engine, node


@pytest.fixture(autouse=True)
def a_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("shutil.which", lambda name: f"/fake/bin/{name}")
    monkeypatch.setattr(macos_runtime.time, "sleep", lambda _s: None)


GEOMETRY = DisplayGeometry.scaled(
    native_size=WINDOW[2:], canonical_size=WINDOW[2:], offset=(0, -WINDOW[1])
)


def left(mac: ChatMac, read=None) -> set[str]:
    return {item["id"] for item in drawn_nodes(mac.nodes(), mac.picture(), GEOMETRY, read)}


def test_the_folded_panel_is_gone_and_the_header_stays(tmp_path) -> None:
    mac = ChatMac()
    observed = engine(tmp_path, mac).analyze()
    texts = {el.text for el in observed.elements}
    assert "End call" not in texts
    assert not any((el.resource_id or "").startswith(CALL) for el in observed.elements)
    assert {"Find", "Chat menu", "Send", "Messages"} <= texts
    assert title_of(observed.elements, observed.screen.height) != "End call"


def test_a_running_call_keeps_its_controls(tmp_path) -> None:
    mac = ChatMac()
    mac.call_running = True
    seen = left(mac, lambda _picture: "End call")
    assert {"elem_20", "elem_21", "elem_22", "elem_10", "elem_11"} <= seen
    # Pixels that could be the caption, and nothing that can read them: no claim is made.
    assert {"elem_20", "elem_22"} <= left(mac, lambda _picture: "")
    assert {"elem_20", "elem_22"} <= left(mac, None)


def test_other_words_in_the_captions_place_are_not_the_caption() -> None:
    mac = ChatMac()
    mac.call_running = True  # some text is drawn there
    assert "elem_22" not in left(mac, lambda _picture: "Garden club")


def test_a_hidden_control_cannot_be_pressed_by_name(tmp_path) -> None:
    from android_ui_analyser.errors import AuaError

    mac = ChatMac()
    with pytest.raises(AuaError):
        engine(tmp_path, mac).tap(selector={"text": "End call"}, observe=False)
    assert not mac.sent("click")


def test_nested_and_separate_controls_are_never_questioned() -> None:
    asked = []
    nodes = [
        node("elem_1", "AXButton", (0, 30, 400, 60), "Row", is_actionable=True),
        node("elem_2", "AXButton", (340, 40, 40, 40), "Row menu", is_actionable=True),
        node("elem_3", "AXStaticText", (10, 50, 80, 16), "Row"),
        node("elem_4", "AXButton", (390, 30, 60, 60), "Next to it", is_actionable=True),
    ]
    blank = ChatMac().picture()
    assert drawn_nodes(nodes, blank, GEOMETRY, lambda p: asked.append(p) or "") == nodes
    assert asked == []


def test_rows_that_repeat_a_panels_path_are_kept() -> None:
    mac = ChatMac()
    mac.extra = [
        node("elem_80", "AXButton", (400, 300, 90, 30), "Hang up", title="Hang up",
             identifier=f"{CALL}.HangUpButton", is_actionable=True)
    ]
    assert "elem_80" in left(mac) and "elem_22" not in left(mac)


def test_a_stalled_text_recogniser_cannot_hold_up_the_window() -> None:
    calls = []

    def stall(_picture) -> str:
        calls.append(1)
        threading.Event().wait(2)
        return "late"

    reader = BoundedReader(stall, timeout_s=0.05)
    picture = Image.new("RGB", (40, 20), "white")
    started = time.monotonic()
    assert reader(picture) is None and reader(picture) is None
    assert time.monotonic() - started < 1 and len(calls) == 1


def test_a_caption_is_read_once_for_the_same_pixels() -> None:
    calls = []
    reader = BoundedReader(lambda _p: calls.append(1) or "End call")
    one, other = Image.new("RGB", (40, 20), "white"), Image.new("RGB", (40, 20), "black")
    assert [reader(one), reader(one), reader(other)] == ["End call"] * 3
    assert len(calls) == 2
    assert BoundedReader(lambda _p: 1 / 0)(one) is None  # type: ignore[arg-type]


# -- text Peekaboo reads by itself --------------------------------------------------------------


def reading(ident: str, frame, text: str) -> dict:
    found = node(ident, "AXStaticText", frame, text, description="ocr", confidence=0.3)
    found["ax_role"] = None
    return found


def test_the_helpers_own_ocr_is_not_the_apps_text() -> None:
    junk = reading("ocr_1", (230, 40, 90, 18), ")IgJk¢ (")
    more = reading("ocr_2", (330, 40, 40, 18), "Xq")
    borrowed = node("elem_9", "AXButton", (220, 30, 200, 40), ")IgJk¢ ( Xq",
                    identifier=f"{BODY}.Header.Title", is_actionable=True)
    own = node("elem_8", "AXButton", (220, 30, 200, 40), "Xq", title="Xq", is_actionable=True)
    kept = macos_tree.app_nodes([junk, more, borrowed, own])
    assert [(item["id"], item["label"]) for item in kept] == [("elem_9", None), ("elem_8", "Xq")]


def test_a_class_path_is_not_a_label(tmp_path) -> None:
    mac = ChatMac()
    path = f"{BODY}.Composer.AttachButton"
    mac.extra = [
        node("elem_90", "AXButton", (205, 590, 30, 30), path.capitalize(), title="",
             identifier=path, role_description="button", is_actionable=True),
        node("elem_91", "AXButton", (600, 590, 30, 30), "Voice", identifier="voice",
             is_actionable=True),
    ]
    elements = {el.resource_id: el for el in engine(tmp_path, mac).analyze().elements}
    assert elements[path].text is None and elements[path].content_desc == "button"
    assert elements["voice"].text == "Voice"


def test_faint_text_still_counts_as_drawn() -> None:
    mac = ChatMac()
    image = Image.open(io.BytesIO(mac.picture())).convert("RGB")
    draw = ImageDraw.Draw(image)
    draw.rectangle((WINDOW[2] - 110, 0, WINDOW[2], 40), fill=(245, 245, 245))
    draw.text((WINDOW[2] - 80, 14), "End call", fill=(205, 205, 205), font_size=15)
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    kept = {item["id"] for item in drawn_nodes(mac.nodes(), buffer.getvalue(), GEOMETRY, None)}
    assert "elem_22" in kept
