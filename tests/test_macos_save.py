"""Saving on a Mac under one exact path: the folder is proven first, the file afterwards."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import (
    DeviceError,
    InterruptedInputError,
    UnsupportedPlatformCapabilityError,
    UsageError,
)
from android_ui_analyser.platforms import macos_panel, macos_save
from android_ui_analyser.platforms.macos_save import SavePanel, SaveQuestion
from android_ui_analyser.platforms.web import WebPlatform
from conftest import make_config
from test_macos_file_panel import APP, USER_APP, Node, Panel, tree  # noqa: F401
from test_macos_platform import _adapter, _config, mac  # noqa: F401


class SaveWindow(Panel):
    """A Save window over real folders. It writes the file when Save is pressed."""

    def __init__(self, start: Path, *, small: bool = False, lands: Path | None = None,
                 extension: str = "", asks: str | None = None, silent: bool = False, arrow: bool = False, **options: Any) -> None:
        self.small, self.lands, self.extension = small, lands, extension
        self.asks, self.silent = asks, silent
        self.field = Node("AXTextField", AXIdentifier="saveAsNameTextField", AXValue="Untitled")
        self.popup = Node("AXPopUpButton", AXIdentifier="where popup")
        self.sheet: Node | None = None
        super().__init__(start, identifier="save-panel", **options)
        self.panel.kids += [self.field, self.popup]
        self.arrow = Node("AXDisclosureTriangle", AXIdentifier="NS_OPEN_SAVE_DISCLOSURE_TRIANGLE",
                          AXValue=0)
        if arrow:
            self.panel.kids.append(self.arrow)

    def go(self, folder: Path) -> None:
        self.folder = self.lands if self.lands and folder != self.lands and self.box_used else folder
        self.popup.values["AXValue"] = f"\u2068{self.folder.name}\u2069 — iCloud"
        super().go(self.folder)
        if self.small:
            self.holder.kids = []

    box_used = False

    def key(self, pid: int, code: int, *, command_shift: bool = False) -> None:
        if code != macos_panel._RETURN:
            return super().key(pid, code, command_shift=command_shift)
        assert self.goto is not None and self.front_pid == APP
        path, self.goto, self.box_used = Path(self.goto.kids[0].values["AXValue"]), None, True
        self.go(path)

    def children(self, node: Node) -> list[Node]:
        return [*super().children(node), *([self.sheet] if node is self.panel and self.sheet else [])]

    def get(self, node: Node, name: str) -> Any:
        if node is self.ok and name == "AXEnabled":
            return bool(self.field.values["AXValue"])
        return super().get(node, name)

    def perform(self, node: Node, action: str) -> None:
        if node is self.arrow:
            self.small = not self.small
            node.values["AXValue"] = int(not self.small)
            return self.go(self.folder)
        title = node.values.get("AXTitle")
        self.log.append("Save" if node is self.ok else f"{action} {title}" if title else action)
        target = self.folder / (self.field.values["AXValue"] + self.extension)
        if node is self.ok:
            if self.asks or target.exists():
                titles = [self.asks] if self.asks else ["Ersetzen", "Abbrechen"]
                self.sheet = Node("AXSheet", *(Node("AXButton", AXTitle=title) for title in titles))
            else:
                self.write(target)
        elif title == "Ersetzen":
            self.write(target)
        elif title == "Abbrechen":
            self.sheet = None

    def write(self, target: Path) -> None:
        self.open, self.sheet = False, None
        if not self.silent:
            target.write_text("saved by the app " + str(len(self.log)))


@pytest.fixture(autouse=True)
def words(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(macos_save, "until", lambda check, seconds: check())
    monkeypatch.setattr(macos_save, "read_plist", lambda path: {
        "en": {"Replace": "Replace", "Cancel": "Cancel"},
        "de": {"Replace": "Ersetzen", "Cancel": "Abbrechen"},
    })


def _save(window: SaveWindow, path: Path, **options: Any) -> dict[str, Any]:
    return SavePanel(window, APP).save(str(path), **options)  # type: ignore[arg-type]


@pytest.mark.parametrize("view", ["ListView", "ColumnView", "IconView"])
def test_a_folder_already_on_show_needs_no_front(tree: Path, view: str) -> None:  # noqa: F811
    window, target = SaveWindow(tree / "Photos", view=view), tree / "Photos" / "new.txt"
    result = _save(window, target)
    assert result["saved"] and target.exists() and "checked on disk" in result["evidence"]
    assert window.log.count("Save") == 1 and not any("front" in entry for entry in window.log)


def test_the_sidebar_and_then_the_folder_box_lead_to_the_folder(tree: Path) -> None:  # noqa: F811
    window = SaveWindow(tree / "Desk", sidebar={"Photos": tree / "Photos"})
    assert "in front" not in _save(window, tree / "Photos/new.txt")["evidence"]
    window = SaveWindow(tree / "Desk")
    result = _save(window, tree / "Photos/trip/new.txt")
    assert "in front for" in result["evidence"] and (tree / "Photos/trip/new.txt").exists()
    assert window.front_pid == USER_APP


def test_an_existing_file_is_refused_before_anything_is_touched(tree: Path) -> None:  # noqa: F811
    window, target = SaveWindow(tree / "Photos"), tree / "Photos" / "a.png"
    old = target.read_text()
    with pytest.raises(UsageError) as caught:
        _save(window, target)
    assert caught.value.code == "destructive_step_refused"
    assert window.log == [] and target.read_text() == old
    assert _save(window, target, overwrite=True)["saved"]
    assert target.read_text() != old and window.log[-2:] == ["Save", "AXPress Ersetzen"]


def test_a_small_window_can_save_but_never_replace(tree: Path) -> None:  # noqa: F811
    window = SaveWindow(tree / "Desk", small=True)
    assert _save(window, tree / "Photos/new.txt")["saved"]
    window, target = SaveWindow(tree / "Photos", small=True), tree / "Photos/a.png"
    old = target.read_text()
    with pytest.raises(DeviceError) as caught:
        _save(window, target, overwrite=True)
    assert caught.value.code == "macos_save_unproven" and "Save" not in window.log
    assert target.read_text() == old


def test_a_small_window_is_unfolded_to_prove_the_folder_before_replacing(tree: Path) -> None:  # noqa: F811
    window, target = SaveWindow(tree / "Photos", small=True, arrow=True), tree / "Photos/a.png"
    assert _save(window, target, overwrite=True)["saved"]
    assert target.read_text().startswith("saved by the app") and window.small

    # Another folder of the same name on show is still no permission to replace.
    (tree / "Desk/Photos").mkdir()
    window = SaveWindow(tree / "Desk", small=True, arrow=True, lands=tree / "Desk/Photos")
    old = target.read_text()
    with pytest.raises(DeviceError) as caught:
        _save(window, target, overwrite=True)
    assert caught.value.code == "macos_save_unproven" and target.read_text() == old
    assert "Save" not in window.log


def test_a_window_that_ends_up_elsewhere_never_saves(tree: Path) -> None:  # noqa: F811
    window = SaveWindow(tree / "Desk", lands=tree)
    with pytest.raises(DeviceError) as caught:
        _save(window, tree / "Photos/trip/new.txt")
    assert caught.value.code == "macos_save_unproven" and "Save" not in window.log


def test_an_unexpected_file_of_that_name_is_never_replaced(tree: Path) -> None:  # noqa: F811
    # Two folders share a name, and the small window only shows the name.
    twin = tree / "Desk" / "trip"
    twin.mkdir()
    (twin / "new.txt").write_text("someone's work")
    window = SaveWindow(tree / "Desk", small=True, lands=twin)
    with pytest.raises(DeviceError) as caught:
        _save(window, tree / "Photos/trip/new.txt")
    assert caught.value.code == "macos_save_unproven" and "Nothing was replaced" in str(caught.value)
    assert (twin / "new.txt").read_text() == "someone's work"
    assert window.log[-1] == "AXPress Abbrechen"


def test_other_questions_and_other_names_are_reported_not_guessed(tree: Path) -> None:  # noqa: F811
    window = SaveWindow(tree / "Photos", asks="Use Both")
    with pytest.raises(SaveQuestion):
        _save(window, tree / "Photos/new.txt")
    assert window.log[-1] == "Save" and window.log.count("Save") == 1 and window.open
    result = _save(SaveWindow(tree / "Photos", extension=".rtf"), tree / "Photos/other.txt")
    assert result["saved"] is False and result["path"].endswith("other.txt.rtf")


def test_no_file_on_disk_is_uncertain_and_an_open_window_is_no_save_window(tree: Path) -> None:  # noqa: F811
    with pytest.raises(InterruptedInputError, match="no such file has appeared"):
        _save(SaveWindow(tree / "Photos", silent=True), tree / "Photos/new.txt")
    with pytest.raises(DeviceError) as caught:
        SavePanel(Panel(tree), APP)  # type: ignore[arg-type]
    assert caught.value.code == "macos_no_file_panel"


def test_the_engine_checks_the_path_first_and_passes_approval_on(tmp_path, mac, monkeypatch) -> None:  # noqa: F811
    from android_ui_analyser.platforms.macos_runtime import MacRuntime

    calls: list[tuple[str, bool]] = []

    def save_file(self: MacRuntime, path: str, *, overwrite: bool = False) -> dict[str, Any]:
        calls.append((path, overwrite))
        return {"saved": True, "path": path, "evidence": "Saved, checked on disk."}

    monkeypatch.setattr(MacRuntime, "save_file", save_file)
    engine = Engine(_config(tmp_path), platform=_adapter(tmp_path, mac))
    try:
        for bad in ("", "name.txt", str(tmp_path), str(tmp_path / "missing" / "a.txt"), f"{tmp_path}/a/"):
            with pytest.raises(UsageError):
                engine.save_as(bad)
        assert calls == []
        result = engine.save_as(str(tmp_path / "a.txt"), allow_destructive=True, observe=False)
        assert result.ok and result.action == "save-as" and "checked on disk" in result.detail
        assert calls == [(str(tmp_path / "a.txt"), True)]
    finally:
        engine.close()


def test_other_platforms_say_they_cannot_save(tmp_path) -> None:
    platform = WebPlatform(make_config())
    engine = Engine(platform.config, platform=platform)
    try:
        with pytest.raises(UnsupportedPlatformCapabilityError):
            engine.save_as(str(tmp_path / "a.txt"))
    finally:
        engine.close()
