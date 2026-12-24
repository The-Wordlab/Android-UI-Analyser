"""An id printed by one `aua` command addresses the same Mac element in the next one.

Every command is its own process. The Mac named no boot, so each process took the last one's ids
for another machine's: `--from el:<id>` failed straight after `session start` printed that id.
"""

from __future__ import annotations

from typing import Any

import pytest

from android_ui_analyser.errors import ElementNotFoundError
from android_ui_analyser.platforms import macos_runtime
from fake_chat_mac import HEADER, LIST_ID, ChatMac, engine, node, runtime


@pytest.fixture(autouse=True)
def a_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("shutil.which", lambda name: f"/fake/bin/{name}")
    monkeypatch.setattr(macos_runtime.time, "sleep", lambda _s: None)


def named(eng: Any, text: str) -> Any:
    return next(el for el in eng.analyze().elements if el.text == text)


def test_a_list_id_resolves_in_another_process_after_the_list_moved(tmp_path) -> None:
    mac = ChatMac()
    messages = named(engine(tmp_path, mac), "Messages")
    mac.move(-1500)
    mac.load_earlier(10)  # new content, a new frame and other rows on screen

    result = engine(tmp_path, mac).scroll("page-up", from_id=messages.handle, observe=False)

    assert result.ok and result.detail.startswith("moved ")
    assert named(engine(tmp_path, mac), "Messages").handle == messages.handle


def test_a_restarted_mac_expires_every_id(tmp_path) -> None:
    mac = ChatMac()
    send = named(engine(tmp_path, mac), "Send")
    messages = named(engine(tmp_path, mac), "Messages")
    mac.boot = "00000000-0000-4000-8000-000000000002"
    for old in (send, messages):
        with pytest.raises(ElementNotFoundError):
            engine(tmp_path, mac).tap(old.handle, observe=False)
    assert not mac.sent("click")


@pytest.mark.parametrize("boot", ["", "not a boot id", "sysctl: unknown oid"])
def test_without_a_boot_id_ids_stay_within_their_process(tmp_path, boot: str) -> None:
    mac = ChatMac()
    mac.boot = boot
    assert runtime(tmp_path, mac).instance_token() is None
    messages = named(engine(tmp_path, mac), "Messages")
    with pytest.raises(ElementNotFoundError):
        engine(tmp_path, mac).scroll("page-up", from_id=messages.handle, observe=False)


def test_the_boot_is_asked_for_once(tmp_path) -> None:
    mac = ChatMac()
    connected = runtime(tmp_path, mac)
    assert connected.instance_token() == connected.instance_token() == mac.boot
    assert sum(call[0] == "sysctl" for call in mac.calls) == 1


def test_two_lists_with_one_name_are_never_told_apart_by_guessing(tmp_path) -> None:
    mac = ChatMac(top=1000)
    nodes = mac.nodes

    def split() -> list[dict[str, Any]]:
        top = 30 + HEADER
        halves = [
            node(ident, "AXList", (x, top, 90, 550), "Chats", identifier="Window.Body.ChatIndex")
            for ident, x in (("elem_2", 0), ("elem_70", 100))
        ]
        return [item for item in nodes() if item["id"] not in {"elem_2", "elem_3"}] + halves

    mac.nodes = split  # type: ignore[method-assign]
    twins = [el for el in engine(tmp_path, mac).analyze().elements if el.text == "Chats"]
    assert len(twins) == 2 and all(el.id_reusable is False for el in twins)
    assert [el.runtime_binding for el in twins] == [None, None]
    with pytest.raises(ElementNotFoundError):
        engine(tmp_path, mac).scroll("page-up", from_id=twins[0].handle, observe=False)
    assert not mac.wheels and not mac.keys


def test_a_renamed_list_is_another_list(tmp_path) -> None:
    mac = ChatMac(top=1000)
    messages = named(engine(tmp_path, mac), "Messages")
    nodes = mac.nodes

    def renamed() -> list[dict[str, Any]]:
        return [
            dict(item, identifier="Window.Body.Archive.List")
            if item["ax_role"] == "AXList" and item["identifier"] == LIST_ID
            else item
            for item in nodes()
        ]

    mac.nodes = renamed  # type: ignore[method-assign]
    with pytest.raises(ElementNotFoundError):
        engine(tmp_path, mac).scroll("page-up", from_id=messages.handle, observe=False)
    assert not mac.wheels and not mac.keys


def test_a_list_is_published_where_it_can_be_seen(tmp_path) -> None:
    mac = ChatMac(top=2000)
    messages = named(engine(tmp_path, mac), "Messages")
    assert messages.bounds == (200, 0, 800, 600) and messages.clipped
    assert messages.runtime_binding is not None
    assert "runtime_binding" not in messages.model_dump()
