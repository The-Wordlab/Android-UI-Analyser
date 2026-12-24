"""Picking files in a Mac Open window: exact selection first, Open only after that."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from android_ui_analyser.errors import DeviceError, InterruptedInputError, UsageError
from android_ui_analyser.platforms import macos_panel, macos_tree
from android_ui_analyser.platforms.macos_panel import FilePanel
from android_ui_analyser.platforms.macos_runtime import MacRuntime
from test_macos_platform import _adapter, mac  # noqa: F401

APP, SERVICE, USER_APP = 501, 502, 77


class Node:
    def __init__(self, role: str, *children: Node, **attributes: Any) -> None:
        self.values = {"AXRole": role, **attributes}
        self.kids = list(children)
        self.parent: Node | None = None


class Panel:
    """A file window over a real folder, with the behaviour seen on macOS 27."""

    def __init__(self, start: Path, *, view: str = "ListView", identifier: str = "open-panel",
                 sidebar: dict[str, Path] | None = None, multiple: bool = True,
                 accepts: str = "", reveals_wrong: bool = False) -> None:
        self.view, self.multiple, self.accepts = view, multiple, accepts
        self.reveals_wrong = reveals_wrong
        self.open = True
        self.goto: Node | None = None
        self.log: list[str] = []
        self.front_pid = USER_APP
        self.idle = 60.0
        self.stuck = False
        self.shortcuts = sidebar or {}
        self.rows = [
            Node("AXRow", Node("AXCell", Node("AXStaticText", AXValue=name))) for name in self.shortcuts
        ]
        self.outline = Node("AXOutline", *self.rows, AXRows=self.rows)
        self.holder = Node("AXList" if view != "ListView" else "AXOutline", AXIdentifier=view)
        self.ok = Node("AXButton", AXIdentifier="OKButton")
        self.panel = Node(
            "AXSheet", Node("AXScrollArea", self.outline), Node("AXScrollArea", self.holder), self.ok,
            AXIdentifier=identifier,
        )
        self.window = Node("AXWindow", self.panel)
        self.chosen: list[Node] = []
        self.go(start)

    # The screen behind the elements.
    def go(self, folder: Path) -> None:
        self.chosen = []
        self.holder.kids = [self.entry(path) for path in sorted(folder.iterdir())]

    def entry(self, path: Path) -> Node:
        name = Node("AXTextField", AXURL=str(path))
        unit = Node("AXRow", Node("AXCell", name)) if self.view == "ListView" else Node("AXGroup", name)
        unit.values["path"] = path
        return unit

    def choose(self, units: list[Node]) -> None:
        usable = [u for u in units if str(u.values["path"]).endswith(self.accepts)]
        self.chosen = usable if self.multiple else usable[:1]

    # PanelAccess.
    def application(self, pid: int) -> Node:
        assert pid == APP
        return Node("AXApplication", AXWindows=[self.window] if self.open else [Node("AXWindow")])

    def children(self, node: Node) -> list[Node]:
        kids = list(node.kids)
        return [*kids, self.goto] if node is self.panel and self.goto else kids

    def get(self, node: Node, name: str) -> Any:
        if name == "AXChildren":
            return self.children(node)
        if name == "AXSelected":
            return node in self.chosen or node.values.get(name)
        if name == "AXSelectedChildren":
            return [unit for unit in self.chosen if unit in node.kids]
        if name == "AXEnabled":
            return bool(self.chosen)
        if name == "AXParent":
            return next((n for n in self.every(self.window) if node in n.kids), None)
        return node.values.get(name)

    def every(self, node: Node) -> list[Node]:
        return [node, *(found for child in node.kids for found in self.every(child))]

    def attrs(self, node: Node, names: tuple[str, ...]) -> tuple[Any, ...]:
        return tuple(self.get(node, name) for name in names)

    def same(self, a: Any, b: Any) -> bool:
        return a is b

    def owner(self, node: Node) -> int:
        return SERVICE if node is self.ok else APP

    def set(self, node: Node, name: str, value: Any) -> None:
        self.log.append(name)
        if name == "AXDisclosing":
            at = self.holder.kids.index(node) + 1
            self.holder.kids[at:at] = [self.entry(p) for p in sorted(node.values["path"].iterdir())]
        elif name == "AXSelected":
            for row in self.rows:
                row.values["AXSelected"] = row is node
            self.go(list(self.shortcuts.values())[self.rows.index(node)])
        elif name in {"AXSelectedRows", "AXSelectedChildren"}:
            assert (name == "AXSelectedRows") is (self.view == "ListView")
            self.choose(value)
        elif name == "AXValue":
            node.values[name] = value

    def perform(self, node: Node, action: str) -> None:
        self.log.append(action if node is not self.ok else "Open")
        if node is self.ok and not self.stuck:
            self.open = False

    def path(self, url: Any) -> str | None:
        return url

    def canonical(self, file: str) -> str:
        return os.path.realpath(file)

    def display_name(self, path: str) -> str:
        return os.path.basename(path)

    def key(self, pid: int, code: int, *, command_shift: bool = False) -> None:
        assert pid == SERVICE and self.front_pid == APP, "keys only reach a front file window"
        if command_shift:
            self.goto = Node("AXSheet", Node("AXTextField", AXIdentifier="PathTextField"))
        else:
            assert self.goto is not None
            path = Path(self.goto.kids[0].values.get("AXValue", "/"))
            self.goto = None
            if code == macos_panel._RETURN:
                self.go(path.parent)
                units = self.holder.kids if self.reveals_wrong else [
                    unit for unit in self.holder.kids if unit.values["path"] == path
                ]
                self.choose(units[:1])

    def idle_seconds(self) -> float:
        return self.idle

    def front(self) -> int:
        return self.front_pid

    def activate(self, pid: int) -> None:
        self.log.append(f"front {pid}")
        self.front_pid = pid

    def box(self, node: Node) -> tuple[float, float, float, float] | None:
        return node.values.get("box")


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = Path(os.path.realpath(tmp_path)) / "home"
    (root / "Photos" / "trip" / "day one").mkdir(parents=True)
    (root / "Desk").mkdir()
    for name in ("a.png", "b.png", "c.mov"):
        (root / "Photos" / "trip" / "day one" / name).write_text(name)
    (root / "Photos" / "a.png").write_text("another file with the same name")
    (root / "Desk" / "note.txt").write_text("x")
    # Real waits give a slow app time. The fake answers at once.
    monkeypatch.setattr(macos_panel, "_until", lambda check, seconds: check())
    return root


def _names(panel: Panel) -> list[str]:
    return sorted(str(unit.values["path"]) for unit in panel.chosen)


@pytest.mark.parametrize("start", ["", "Photos/trip", "Desk"])
@pytest.mark.parametrize("names", [["a.png"], ["a.png", "b.png"]])
def test_background_selection_reaches_nested_files(tree: Path, start: str, names: list[str]) -> None:
    panel = Panel(tree / start, sidebar={"Photos": tree / "Photos", "Desk": tree / "Desk"})
    files = [str(tree / "Photos/trip/day one" / name) for name in names]
    result = FilePanel(panel, APP).choose(files)  # type: ignore[arg-type]
    assert result["received"] is True and "in front" not in result["evidence"]
    assert _names(panel) == files and not panel.open
    assert panel.log[-1] == "Open" and not any(entry.startswith("front") for entry in panel.log)


def test_column_view_selects_through_its_own_list(tree: Path) -> None:
    panel = Panel(tree / "Photos/trip/day one", view="ColumnView")
    file = str(tree / "Photos/trip/day one/b.png")
    FilePanel(panel, APP).choose([file])  # type: ignore[arg-type]
    assert _names(panel) == [file] and "AXSelectedChildren" in panel.log


@pytest.mark.parametrize("view,start", [("ListView", "Desk"), ("IconView", "Photos/trip/day one")])
def test_front_window_is_taken_briefly_announced_and_given_back(tree: Path, view: str, start: str) -> None:
    panel = Panel(tree / start, view=view)
    file = str(tree / "Photos/trip/day one/a.png")
    result = FilePanel(panel, APP).choose([file])  # type: ignore[arg-type]
    assert "The app was in front for" in result["evidence"]
    assert _names(panel) == [file]
    fronts = [entry for entry in panel.log if entry.startswith("front")]
    assert fronts == [f"front {APP}", f"front {USER_APP}"]
    assert panel.log.index(fronts[-1]) < panel.log.index("Open")


def test_an_app_the_user_opens_meanwhile_stays_in_front(tree: Path) -> None:
    panel = Panel(tree / "Desk")
    press = panel.key

    def key(pid: int, code: int, *, command_shift: bool = False) -> None:
        press(pid, code, command_shift=command_shift)
        if code == macos_panel._RETURN:
            panel.front_pid = 1234

    panel.key = key  # type: ignore[method-assign]
    FilePanel(panel, APP).choose([str(tree / "Photos/a.png")])  # type: ignore[arg-type]
    assert panel.front_pid == 1234


@pytest.mark.parametrize("times,picked", [(1, True), (2, False)])
def test_nothing_is_typed_after_another_app_takes_the_front(tree: Path, times: int, picked: bool) -> None:
    panel = Panel(tree / "Desk")
    change, left = panel.set, [times]

    def interrupted(node: Node, name: str, value: Any) -> None:
        change(node, name, value)
        if name == "AXValue" and left[0]:
            left[0] -= 1
            panel.front_pid = 1234

    panel.set = interrupted  # type: ignore[method-assign]
    panel.key = _front_only(panel)  # type: ignore[method-assign]
    chooser, file = FilePanel(panel, APP), str(tree / "Photos/a.png")  # type: ignore[arg-type]
    if picked:
        chooser.choose([file])
        assert _names(panel) == [file]
    else:
        with pytest.raises(DeviceError) as caught:
            chooser.choose([file])
        assert caught.value.code == "macos_file_not_selected" and "Open" not in panel.log


def _front_only(panel: Panel) -> Any:
    press = panel.key

    def key(pid: int, code: int, *, command_shift: bool = False) -> None:
        # Escape may be sent to a window that no longer listens. Return must not be.
        if panel.front_pid == APP or code != macos_panel._ESCAPE:
            press(pid, code, command_shift=command_shift)

    return key


def test_a_file_listed_twice_is_selected_once(tree: Path) -> None:
    panel = Panel(tree / "Photos/trip/day one")
    panel.holder.kids.append(panel.entry(tree / "Photos/trip/day one/a.png"))
    FilePanel(panel, APP).choose([str(tree / "Photos/trip/day one/a.png")])  # type: ignore[arg-type]
    assert len(panel.chosen) == 1 and not panel.open


def test_a_busy_user_keeps_the_front_window(tree: Path) -> None:
    panel = Panel(tree / "Desk")
    panel.idle = 0.1
    with pytest.raises(DeviceError) as caught:
        FilePanel(panel, APP).choose([str(tree / "Photos/a.png")])  # type: ignore[arg-type]
    assert caught.value.code == "macos_user_busy"
    assert not any(entry.startswith("front") for entry in panel.log) and panel.open


@pytest.mark.parametrize("options,names,code", [
    ({"multiple": False}, ["a.png", "b.png"], "macos_file_refused"),
    ({"accepts": ".png"}, ["c.mov"], "macos_file_refused"),
    ({"view": "IconView"}, ["a.png", "b.png"], "macos_file_not_selected"),
])
def test_open_is_never_pressed_for_another_selection(
    tree: Path, options: dict[str, Any], names: list[str], code: str,
) -> None:
    folder = tree / "Photos/trip/day one"
    panel = Panel(folder, **options)
    with pytest.raises(DeviceError) as caught:
        FilePanel(panel, APP).choose([str(folder / name) for name in names])  # type: ignore[arg-type]
    assert caught.value.code == code
    assert "Open" not in panel.log and panel.open
    # The files are on show, so taking the user's front window could not help.
    assert not any(entry.startswith("front") for entry in panel.log)


def test_a_same_named_file_elsewhere_is_not_accepted(tree: Path) -> None:
    panel = Panel(tree / "Desk", reveals_wrong=True, view="IconView")
    with pytest.raises(DeviceError) as caught:
        FilePanel(panel, APP).choose([str(tree / "Photos/trip/day one/b.png")])  # type: ignore[arg-type]
    assert caught.value.code == "macos_file_not_selected" and "Open" not in panel.log
    assert panel.front_pid == USER_APP


def test_files_from_two_folders_and_missing_or_save_windows_are_refused(tree: Path) -> None:
    panel = Panel(tree / "Photos")
    with pytest.raises(UsageError, match="one folder"):
        FilePanel(panel, APP).choose(  # type: ignore[arg-type]
            [str(tree / "Photos/a.png"), str(tree / "Desk/note.txt")]
        )
    panel.open = False
    for other in (panel, Panel(tree, identifier="save-panel")):
        with pytest.raises(DeviceError) as caught:
            FilePanel(other, APP)  # type: ignore[arg-type]
        assert caught.value.code == "macos_no_file_panel"


def test_a_window_that_stays_open_is_reported_as_uncertain(tree: Path) -> None:
    panel = Panel(tree / "Photos")
    panel.stuck = True
    with pytest.raises(InterruptedInputError) as caught:
        FilePanel(panel, APP).choose([str(tree / "Photos/a.png")])  # type: ignore[arg-type]
    assert caught.value.retry_safe is False and panel.log.count("Open") == 1


def test_a_tapped_row_is_selected_instead_of_clicked(
    tree: Path, tmp_path: Path, mac: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    panel = Panel(tree / "Desk", sidebar={"Photos": tree / "Photos"})
    everywhere = (100.0, 50.0, 400.0, 300.0)
    for node in panel.every(panel.window):
        node.values["box"] = everywhere
    panel.rows[0].values["box"] = (100.0, 60.0, 80.0, 20.0)
    monkeypatch.setattr(MacRuntime, "_panel_access", lambda self: panel)
    mac.frame_overrides = {"ui_elements": [
        {"id": "s", "ax_role": "AXSheet", "identifier": "open-panel", "label": "open",
         "bounds": {"x": 100, "y": 50, "width": 400, "height": 300}},
        {"id": "r", "ax_role": "AXRow", "label": "outline row", "role_description": "outline row",
         "bounds": {"x": 100, "y": 60, "width": 80, "height": 20}},
        {"id": "t", "ax_role": "AXStaticText", "label": "Photos", "value": "Photos",
         "bounds": {"x": 110, "y": 62, "width": 40, "height": 16}},
    ]}
    monkeypatch.setattr(MacRuntime, "_sheet_window", lambda *a: None)
    adapter = _adapter(tmp_path, mac)
    runtime = adapter.connect("mac")
    elements = adapter.normalize_tree(
        runtime.dump_hierarchy(), runtime.window_size(), geometry=runtime.display_geometry(),
    ).elements
    row = next(el for el in elements if el.type == "Row")
    assert row.text == "Photos" and row.clickable
    assert not next(el for el in elements if el.type == "StaticText").clickable
    runtime.click_element(row, *row.center)
    assert panel.rows[0].values["AXSelected"] is True
    runtime.click(*row.center)
    assert mac.argv_of("peekaboo", "click") == []


def test_only_file_windows_publish_rows_by_name() -> None:
    row = {"ax_role": "AXRow", "label": "outline row", "bounds": {"x": 0, "y": 0, "width": 50, "height": 20}}
    text = {"ax_role": "AXStaticText", "value": "Inbox", "bounds": {"x": 5, "y": 2, "width": 20, "height": 16}}
    assert macos_tree.name_panel_rows([row, text]) == [row, text]
    panel = {"ax_role": "AXSheet", "identifier": "open-panel"}
    assert macos_tree.name_panel_rows([panel, row, text])[1]["label"] == "Inbox"
    header = dict(text, identifier="xSidebarHeader")
    assert macos_tree.name_panel_rows([panel, row, header])[1] == row


def test_the_runtime_takes_files_only_for_the_named_app(tmp_path: Path, mac: Any, tree: Path,  # noqa: F811
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    panel = Panel(tree / "Photos")
    monkeypatch.setattr(MacRuntime, "_panel_access", lambda self: panel)
    monkeypatch.setattr(MacRuntime, "_app_id", lambda self, app: app)
    runtime = _adapter(tmp_path, mac).connect("mac")
    monkeypatch.setattr(runtime, "_tools", SimpleNamespace(process=lambda app: {"pid": APP}))
    file = str(tree / "Photos/a.png")
    for wrong in ({"point": (1, 2)}, {"name": "field"}):
        with pytest.raises(UsageError, match="file window takes the files"):
            runtime.set_files([file], **wrong)  # type: ignore[arg-type]
    with pytest.raises(UsageError, match="nothing to clear"):
        runtime.set_files([])
    assert runtime.set_files([file])["received"] is True
