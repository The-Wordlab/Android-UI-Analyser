"""The Mac read and driven in process: exact controls, menus, windows, and a borrowed front."""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from android_ui_analyser import flows
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import DeviceError, InterruptedInputError, UsageError
from android_ui_analyser.mcp_server import build_server
from android_ui_analyser.platforms import macos_apps, macos_host, macos_menu
from android_ui_analyser.platforms.macos_apps import App, Apps
from android_ui_analyser.platforms.macos_ax import MacAccessError
from android_ui_analyser.platforms.macos_host import MacHost, ScreenWindow, matches
from android_ui_analyser.platforms.macos_menu import COMMANDS, MenuBar, consequential, shortcut
from android_ui_analyser.platforms.macos_runtime import MacRuntime
from android_ui_analyser.platforms.macos_typing import Typist
from test_macos_platform import APP_ID, PID, FakeMac, _adapter, _config, mac  # noqa: F401

real_run = subprocess.run
macos_host_until = macos_host.until  # The real wait, before a fixture replaces it.
USER_APP, FINDER_PID, TERMINAL_PID = 77, 60, 33
CANNOT_COMPLETE = -25204


class Node:
    def __init__(self, role: str, *children: Node, box: Any = None, actions: Any = (), **values: Any):
        self.values = {"AXRole": role, **values}
        self.kids = list(children)
        self.box = box
        self.actions = actions
        self.presses = 0
        self.error = 0
        self.needs_front = False
        self.then: Any = None


def _item(title: str, *children: Node, key: str = "", mods: int = 0, front: bool = False,
          selector: str = "") -> Node:
    node = Node("AXMenuItem", *([Node("AXMenu", *children)] if children else []), AXTitle=title,
                AXEnabled=True, AXIdentifier=selector, AXMenuItemCmdChar=key.upper() or None,
                AXMenuItemCmdModifiers=mods)
    node.needs_front = front
    return node


class FakeHost(MacHost):
    """A pretend Mac with one app under test, Finder and a terminal."""

    def __init__(self) -> None:
        button = {"actions": ("AXPress",), "AXEnabled": True}
        self.go = Node("AXButton", box=(20, 20, 80, 30), AXTitle="Continue", AXIdentifier="continue", **button)
        self.off = Node("AXButton", box=(20, 60, 80, 30), AXTitle="Send", **{**button, "AXEnabled": False})
        self.email = Node("AXTextField", box=(20, 100, 200, 24), AXDescription="Email", AXValue="a@b.test",
                          AXEnabled=True)
        self.secret = Node("AXTextField", box=(20, 130, 200, 24), AXSubrole="AXSecureTextField",
                           AXValue="hunter2", AXEnabled=True)
        self.row = Node("AXRow", Node("AXCell", Node("AXStaticText", box=(30, 172, 60, 16), AXValue="Inbox")),
                        box=(20, 170, 200, 20), AXSelected=False)
        table = Node("AXOutline", self.row, box=(20, 170, 200, 100))
        self.window = Node("AXWindow", self.go, self.off, self.email, self.secret, table,
                           box=(0, 0, 400, 300), AXTitle="Budget – Notes", AXSubrole="AXStandardWindow")
        self.other = Node("AXWindow", Node("AXStaticText", box=(5, 5, 50, 20), AXValue="Second"),
                          box=(0, 0, 300, 200), AXTitle="Ideas", AXSubrole="AXStandardWindow")
        self.new = _item("New Note", key="n", selector="newDocument:")
        self.save = _item("Save", key="s", front=True, selector="saveDocument:")
        self.quit = _item("Quit Notes", key="q", selector="terminate:")
        self.fonts = _item("Show Fonts", key="t")
        self.export = _item("Export…", _item("PDF…"), _item("Plain Text…"))
        self.bar = Node(
            "AXMenuBar", _item("Apple", _item("Shut Down…"), _item("System Settings…")),
            _item("Notes", self.quit),
            _item("File", self.new, self.save, self.export, _item("Export As…")),
            _item("Edit", _item("Select All", key="a", front=True), _item("Delete Note")),
            _item("Format", _item("Font", self.fonts)),
        )
        self.finder_bar = Node("AXMenuBar", _item("Apple"), _item("Edit", _item("Undo Move of 2 Items", key="z")))
        self.finder_window = Node(
            "AXWindow", Node("AXGroup", box=(0, 0, 5, 5)), box=(0, 0, 300, 200), AXTitle="Projects"
        )
        self.windows = {PID: [self.window, self.other], FINDER_PID: [self.finder_window], TERMINAL_PID: []}
        self.main = {PID: self.window, FINDER_PID: self.finder_window}
        self.bundles = {PID: APP_ID, FINDER_PID: "com.apple.finder", TERMINAL_PID: "com.apple.Terminal"}
        self.names: dict[int, str] = {}
        self.front_pid, self.idle, self.log = USER_APP, 60.0, []
        self.pages: dict[int, tuple[float, float]] = {}
        self.late: list[Any] = []  # changes a covered page has made and not reported yet
        self.pool = contextlib.nullcontext
        self.prompts: list[ScreenWindow] = []
        self.screen_locked = False

    def locked(self) -> bool:
        return self.screen_locked

    # Accessibility.
    def application(self, pid: int) -> Node:
        return Node("AXApplication", AXWindows=self.windows[pid], AXMainWindow=self.main.get(pid),
                    AXFocusedWindow=self.main.get(pid),
                    AXMenuBar=self.finder_bar if pid == FINDER_PID else self.bar)

    def children(self, node: Node) -> list[Node]:
        return list(node.kids)

    def settable(self, node: Node, name: str) -> bool:
        return name not in node.values.get("fixed", ())

    def get(self, node: Node, name: str) -> Any:
        if name == "AXChildren":
            return node.kids
        if name == "AXEnabled" and node.needs_front:
            return self.front_pid == PID and node.values["AXEnabled"]
        return node.values.get(name)

    def attrs(self, node: Node, names: tuple[str, ...]) -> tuple[Any, ...]:
        if node.values.get("gone"):
            raise MacAccessError
        return tuple(
            node.box if name == "AXPosition" and node.box else self.get(node, name) for name in names
        )

    def rect(self, position: Any, size: Any) -> Any:
        return None if position is None else tuple(map(float, position))

    def box(self, node: Node) -> Any:
        return None if node.box is None else tuple(map(float, node.box))

    def same(self, a: Any, b: Any) -> bool:
        return a is b

    def actions(self, node: Node) -> tuple[str, ...]:
        return tuple(node.actions)

    def owner(self, node: Node) -> int:
        return next((pid for pid, found in self.windows.items() if node in found), PID)

    def set(self, node: Node, name: str, value: Any) -> None:
        node.values[name] = value
        if name == "AXMain":
            self.main[self.owner(node)] = node

    def touch(self, pid: int, point: tuple[float, float]) -> None:
        for report in self.late:
            report()
        self.late.clear()

    on_top: Any = None

    def at(self, pid: int, point: tuple[float, float]) -> Any:
        return self.on_top

    def perform(self, node: Node, action: str) -> int:
        if action == "AXPress":
            node.presses += 1
            self.log.append(f"press {node.values.get('AXTitle')} front={self.front_pid}")
            if node.then:
                node.then()
        return node.error

    def window_id(self, window: Node) -> int:
        known = [w for found in self.windows.values() for w in found]
        return 90 + known.index(window) if window in known else 99

    # The screen.
    def bundle_id(self, pid: int) -> str:
        return self.bundles.get(pid, "")

    def app_name(self, pid: int) -> str:
        return self.names.get(pid, "")

    def screen_windows(self) -> list[ScreenWindow]:
        return self.prompts

    def front(self) -> int:
        return self.front_pid

    def activate(self, pid: int) -> None:
        self.log.append(f"front {pid}")
        self.front_pid = pid

    def idle_seconds(self) -> float:
        return self.idle

    def switched(self, seconds: float = 1.5) -> bool:
        return self.clicked < seconds

    clicked = 60.0

    def display_name(self, path: str) -> str:
        return Path(path).name


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> FakeHost:
    fake = FakeHost()
    monkeypatch.setattr(MacRuntime, "_host", lambda self: fake)
    monkeypatch.setattr(MacRuntime, "_maybe_host", lambda self: fake)
    names = {PID: "Notes", FINDER_PID: "Finder", TERMINAL_PID: "Terminal"}
    monkeypatch.setattr(Apps, "running", lambda self: [
        App(names[pid], bundle, f"/Applications/{names[pid]}.app", (pid,))
        for pid, bundle in fake.bundles.items()
    ])
    monkeypatch.setattr(Apps, "installed", lambda self: [
        App("Visual Studio Code", "com.example.code", "/Applications/Visual Studio Code.app"),
        App("Photos", "com.example.photos", "/Applications/Photos.app"),
    ])
    monkeypatch.setattr(macos_menu, "until", lambda check, seconds: check())
    monkeypatch.setattr(macos_host, "until", lambda check, seconds: check())
    return fake


@pytest.fixture
def runtime(host: FakeHost, mac: FakeMac, tmp_path: Path) -> MacRuntime:  # noqa: F811
    found = _adapter(tmp_path, mac).connect("mac")
    assert isinstance(found, MacRuntime)
    return found


def _elements(runtime: MacRuntime, tmp_path: Path, mac: FakeMac) -> list[Any]:  # noqa: F811
    adapter = _adapter(tmp_path, mac)
    return adapter.normalize_tree(
        runtime.dump_hierarchy(), runtime.window_size(), geometry=runtime.display_geometry(),
    ).elements


# -- reading and pressing ------------------------------------------------------------------


def test_a_read_starts_no_helper_and_takes_no_picture(runtime, tmp_path, mac) -> None:  # noqa: F811
    elements = _elements(runtime, tmp_path, mac)
    assert mac.calls == []
    by_text = {el.text: el for el in elements if el.text}
    assert by_text["Continue"].resource_id == "continue" and by_text["Continue"].clickable
    assert not by_text["Send"].enabled
    assert next(el for el in elements if el.type == "Row").text == "Inbox"
    secret = next(el for el in elements if el.password)
    assert not secret.clickable and "hunter2" not in runtime.dump_hierarchy()


def test_a_tap_presses_the_observed_element_itself(runtime, host, tmp_path, mac) -> None:  # noqa: F811
    button = next(el for el in _elements(runtime, tmp_path, mac) if el.text == "Continue")
    runtime.click_element(button, *button.center)
    assert host.go.presses == 1 and mac.calls == [] and host.front_pid == USER_APP
    row = next(el for el in _elements(runtime, tmp_path, mac) if el.type == "Row")
    runtime.click_element(row, *row.center)
    assert host.row.values["AXSelected"] is True


@pytest.mark.parametrize("change", [
    lambda host: setattr(host.go, "box", (20, 25, 80, 30)),
    lambda host: host.go.values.update(AXEnabled=False),
    lambda host: host.go.values.update(AXRole="AXCheckBox"),
])
def test_a_control_that_changed_since_the_read_is_not_pressed(runtime, host, tmp_path, mac, change) -> None:  # noqa: F811
    button = next(el for el in _elements(runtime, tmp_path, mac) if el.text == "Continue")
    change(host)
    with pytest.raises(UsageError) as caught:
        runtime.click_element(button, *button.center)
    assert caught.value.code == "unsafe_action_target" and host.go.presses == 0


@pytest.mark.parametrize("opens", [True, False])
def test_an_unanswered_press_is_uncertain_unless_something_opened(runtime, host, tmp_path, mac, opens) -> None:  # noqa: F811
    button = next(el for el in _elements(runtime, tmp_path, mac) if el.text == "Continue")
    host.go.error = CANNOT_COMPLETE
    host.go.then = (lambda: host.window.kids.append(Node("AXSheet", box=(0, 0, 9, 9)))) if opens else None
    if opens:
        runtime.click_element(button, *button.center)
    else:
        with pytest.raises(InterruptedInputError):
            runtime.click_element(button, *button.center)
    assert host.go.presses == 1


@pytest.mark.parametrize("goes_to,sure", [("field", True), ("window", False), ("button", False), ("nowhere", False)])
def test_an_unanswered_press_counts_when_the_cursor_goes_to_a_new_field(
    runtime, host, tmp_path, mac, monkeypatch, goes_to, sure  # noqa: F811
) -> None:
    from android_ui_analyser.platforms import macos_runtime

    monkeypatch.setattr(macos_runtime, "until", lambda check, seconds: check())
    button = next(el for el in _elements(runtime, tmp_path, mac) if el.text == "Continue")
    app, old = host.application(PID), Node("AXTextArea", AXWindow=host.other if goes_to == "window" else host.window)
    search = Node("AXTextField", AXWindow=host.window)
    app.values["AXFocusedUIElement"] = old
    monkeypatch.setattr(host, "application", lambda pid: app)
    place = {"field": search, "window": search, "button": host.go, "nowhere": old}[goes_to]
    host.go.error, host.go.then = -25200, lambda: app.values.update(AXFocusedUIElement=place)
    if sure:
        runtime.click_element(button, *button.center)
    else:
        with pytest.raises(InterruptedInputError):
            runtime.click_element(button, *button.center)
    assert host.go.presses == 1


def test_typing_is_pinned_to_the_window_that_was_read(runtime, host, tmp_path, mac, monkeypatch) -> None:  # noqa: F811
    _elements(runtime, tmp_path, mac)
    monkeypatch.setattr(Typist, "type", lambda self, *args, **kw: False)  # as where a field hides its text
    monkeypatch.setattr(Typist, "field", lambda self, *args: host.email)
    runtime.send_text("hello", clear=False)
    see = mac.argv_of("peekaboo", "see")[0]
    assert see[2:4] == ("--window-id", str(host.window_id(host.window)))
    assert mac.argv_of("peekaboo", "type")


def test_a_macos_prompt_still_goes_through_the_guarded_reader(runtime, host, mac) -> None:  # noqa: F811
    host.bundles[900] = "com.apple.UserNotificationCenter"
    host.prompts = [ScreenWindow(1, 900, "UserNotificationCenter", "", 8, (0, 0, 260, 200))]
    runtime.dump_hierarchy()
    assert mac.argv_of("peekaboo", "dialog", "list")


# -- menus and shortcuts -------------------------------------------------------------------


def test_menu_paths_are_loose_but_never_guess(host) -> None:
    bar = MenuBar(host, PID)
    assert bar.find("file > new").name == "File > New Note"
    assert bar.find("Format>Font>show fonts").name == "Format > Font > Show Fonts"
    assert bar.find("plain text").name == "File > Export… > Plain Text…"
    with pytest.raises(UsageError, match="submenu"):
        bar.find("File > Export")
    with pytest.raises(UsageError) as caught:
        bar.find("File > Exp")
    assert caught.value.code == "selector_ambiguous"
    # The Apple menu can shut the Mac down. It is not searched at all.
    assert not bar.search("shut down")
    with pytest.raises(UsageError):
        bar.find("Apple > Shut Down")


def test_an_available_command_runs_without_the_front(runtime, host) -> None:
    assert runtime.run_menu("File > New Note") == "File > New Note (cmd+n)"
    assert host.log == [f"press New Note front={USER_APP}"]


def test_a_switched_off_command_borrows_the_front_and_gives_it_back(runtime, host) -> None:
    note = runtime.press("save")
    assert "The app was in front for" in note
    assert host.log == [f"front {PID}", f"press Save front={PID}", f"front {USER_APP}"]


def test_nothing_is_pressed_when_the_command_stays_off_or_the_user_is_busy(runtime, host) -> None:
    host.save.values["AXEnabled"] = False
    with pytest.raises(DeviceError) as caught:
        runtime.press("save")
    assert caught.value.code == "macos_menu_disabled" and host.front_pid == USER_APP
    host.save.values["AXEnabled"], host.idle = True, 0.1
    with pytest.raises(DeviceError) as caught:
        runtime.press("save")
    assert caught.value.code == "macos_user_busy"
    assert host.save.presses == 0


def test_the_front_goes_back_when_the_user_starts_to_type(runtime, host, monkeypatch) -> None:
    came_forward = host.activate

    def activate(pid: int) -> None:
        came_forward(pid)
        if pid == PID:
            host.idle = 0.0  # A real key press, right after the app came to the front.

    monkeypatch.setattr(host, "activate", activate)
    with pytest.raises(DeviceError) as caught:
        runtime.press("save")
    assert caught.value.code == "macos_user_busy" and "gave the front back" in caught.value.message
    assert host.save.presses == 0 and host.front_pid == USER_APP


def test_a_short_pause_between_words_is_not_a_free_mac(runtime, host) -> None:
    host.idle = 2.0
    with pytest.raises(DeviceError) as caught:
        runtime.press("save")
    assert caught.value.code == "macos_user_busy" and host.log == []


def test_shortcuts_follow_meaning_not_a_fixed_key(host, monkeypatch) -> None:
    bar = MenuBar(host, PID)
    # cmd+t opens fonts here, so it must never stand in for a new tab.
    with pytest.raises(UsageError) as caught:
        bar.command("new-tab")
    assert caught.value.code == "macos_menu_missing"
    assert bar.command("new-window").name == "File > New Note"
    monkeypatch.setattr(macos_menu, "_translations", lambda: {"new tab": frozenset({"neuer tab"})})
    host.bar.kids[2].kids[0].kids.append(_item("Neuer Tab", key="t"))
    assert bar.command("new-tab").name == "File > Neuer Tab"


def test_ending_deleting_and_finder_undo_need_explicit_permission(runtime, host) -> None:
    for attempt in (
        lambda: runtime.run_menu("Notes > Quit"), lambda: runtime.press("cmd+q"),
        lambda: runtime.run_menu("Edit > Delete Note"),
    ):
        with pytest.raises(UsageError) as caught:
            attempt()
        assert caught.value.code == "destructive_step_refused"
    assert host.log == []
    runtime.run_menu("Notes > Quit Notes", allow_destructive=True)
    assert host.quit.presses == 1
    runtime.attach_app("com.apple.finder")
    with pytest.raises(UsageError) as caught:
        runtime.press("undo")  # In Finder this moves or deletes files again.
    assert caught.value.code == "destructive_step_refused"


def test_a_key_for_a_file_window_never_reaches_the_page_behind_it(runtime, host) -> None:
    host.window.kids.append(Node(
        "AXSheet", Node("AXButton", box=(5, 5, 20, 10), AXIdentifier="OKButton", AXTitle="Open"),
        box=(10, 10, 300, 200), AXIdentifier="open-panel",
    ))
    with pytest.raises(UsageError, match="page behind it"):
        runtime.press("cmd+n")
    assert host.log == []


def test_keys_are_read_as_the_app_states_them() -> None:
    assert shortcut("N", 1, None) == "cmd+shift+n"
    assert shortcut("\t", 12, 48) == "ctrl+tab"
    assert shortcut(None, 0, None) is None
    assert shortcut("", 2, 123) == "cmd+opt+left"
    assert consequential(MenuBar.__new__(MenuBar) and macos_menu.MenuItem(
        ("Finder", "Empty Trash…"), None, True, None, "", False, False))


# -- apps, windows and places --------------------------------------------------------------


@pytest.mark.parametrize("query,found", [
    ("notes", True), ("note", True), ("nts", False), ("com.example.notes", True), ("", False),
])
def test_loose_names(query: str, found: bool) -> None:
    assert bool(matches(query, ["Notes", "com.example.notes"])) is found


@pytest.mark.parametrize("query,name", [
    ("vs code", "Visual Studio Code"), ("vscode", "Visual Studio Code"), ("photo", "Photos"),
    ("find", "Finder"),
])
def test_apps_are_found_the_way_people_say_them(host, query, name) -> None:
    assert Apps(host).find(query).name == name


def test_going_to_an_app_works_in_the_background(runtime, host, mac) -> None:  # noqa: F811
    opened = runtime.open_link("find")
    assert opened.detail == "Finder was already open" and opened.settled
    assert runtime.current_app().app_id == "com.apple.finder"
    assert mac.calls == [] and host.log == []
    for denied in ("terminal", "System Settings"):
        with pytest.raises((DeviceError, UsageError)):
            runtime.open_link(denied)


def test_places_open_without_taking_the_front(runtime, host, mac, tmp_path, monkeypatch) -> None:  # noqa: F811
    folder = tmp_path / "Projects"
    folder.mkdir()
    (folder / "plan.txt").write_text("x")
    assert runtime.open_link(str(folder)).detail == "Projects in Finder"
    assert runtime._window is host.finder_window
    shown = runtime.open_link(str(folder / "plan.txt")).detail
    assert shown.startswith("Projects in Finder, at plan.txt. The file is shown, not opened.")
    monkeypatch.setattr(macos_apps, "_panes", lambda: {"displays": "x-apple.systempreferences:d"})
    settings = runtime.open_link("settings:displays")
    assert settings.user_only and settings.observe is False and "neither reads nor changes" in settings.detail
    opens = mac.argv_of("open")
    assert len(opens) == 3 and all("-g" in call for call in opens)
    assert "-R" in opens[1]
    with pytest.raises(UsageError, match="does not exist"):
        runtime.open_link(str(folder / "missing"))


def test_a_web_address_goes_to_one_browser_and_says_what_auaa_sees(runtime, host, mac, monkeypatch) -> None:  # noqa: F811
    browser = App("Notes", APP_ID, "/Applications/Notes.app", (PID,))
    monkeypatch.setattr(Apps, "openers", lambda self, url: [browser])
    opened = runtime.open_link("example.com/a")
    assert opened.detail.startswith("https://example.com/a in Notes") and "--platform chrome" in opened.detail
    assert mac.argv_of("open")[0][1:] == ("-g", "-a", "/Applications/Notes.app", "https://example.com/a")
    monkeypatch.setattr(Apps, "running", lambda self: [App("Notes", APP_ID, browser.path, (PID, 900))])
    with pytest.raises(DeviceError) as caught:
        runtime.open_link("https://example.com")
    assert caught.value.code == "macos_app_ambiguous"


def test_an_app_that_comes_forward_by_itself_gives_the_front_back(runtime, host, mac, monkeypatch) -> None:  # noqa: F811
    host.windows[FINDER_PID], host.main[FINDER_PID] = [], None

    def opens(*arguments: str) -> None:
        host.windows[FINDER_PID] = [host.finder_window]
        host.main[FINDER_PID], host.front_pid = host.finder_window, FINDER_PID

    monkeypatch.setattr(runtime, "_open", opens)
    runtime.open_link("finder")
    assert host.front_pid == USER_APP


def test_windows_are_chosen_by_title_and_new_ones_are_followed(runtime, host) -> None:
    assert runtime.select_window("ideas") == "Ideas in Notes"
    assert "Second" in runtime.dump_hierarchy()
    with pytest.raises(UsageError) as caught:
        runtime.select_window("nothing like it")
    assert caught.value.code == "macos_no_window"
    fresh = Node("AXWindow", Node("AXStaticText", box=(1, 1, 9, 9), AXValue="Fresh"), box=(0, 0, 90, 90),
                 AXTitle="New Note")

    def opened() -> None:
        host.windows[PID].append(fresh)
        host.main[PID] = fresh

    host.new.then = opened
    runtime.press("new-window")
    assert "Fresh" in runtime.dump_hierarchy()
    # A window the user brings up later does not pull AuA away from its own.
    runtime.select_window("ideas")
    runtime.dump_hierarchy()
    host.main[PID] = fresh
    assert "Second" in runtime.dump_hierarchy()
    assert runtime.select_window("projects") == "Projects in Finder"


def test_app_lists_mark_what_agents_may_not_drive(runtime) -> None:
    rows = {row["name"]: row for row in runtime.list_apps()["apps"]}
    assert rows["Notes"]["windows"] == ["Budget – Notes", "Ideas"]
    assert rows["Terminal"] == {
        "name": "Terminal", "app": "com.apple.Terminal", "running": True, "allowed": False,
    }


# -- through the engine --------------------------------------------------------------------


@pytest.fixture
def engine(host, mac, tmp_path, monkeypatch):  # noqa: F811
    config = _config(tmp_path, app=APP_ID)
    adapter = _adapter(tmp_path, mac)
    monkeypatch.setattr(adapter, "_reads_directly", True)
    engine = Engine(config, platform=adapter)
    yield engine
    engine.close()


def test_a_menu_command_returns_the_settled_screen_without_a_picture(engine, host, mac) -> None:  # noqa: F811
    host.new.then = lambda: host.go.values.update(AXTitle="Changed")
    result = engine.menu("File > New Note")
    assert result.ok and result.detail == "File > New Note (cmd+n)"
    assert any(el.text == "Changed" for el in result.observation.elements)
    assert result.observation.meta.raw_image is None
    assert not mac.argv_of("screencapture") and not mac.argv_of("peekaboo", "see")
    assert host.new.presses == 1


def test_a_command_that_closes_its_window_says_so(engine, host) -> None:  # noqa: F811
    engine.flow_run(yaml="name: demo\nsteps:\n  - open_link: notes\n  - window: ideas")

    def close() -> None:
        host.windows[PID].remove(host.other)
        host.other.values["AXRole"] = None

    host.new.then = close
    result = engine.menu("File > New Note")
    assert result.ok and result.observation is None and result.observation_error == "macos_no_window"
    assert "has closed. Do not repeat the action." in result.note and "app window TITLE" in result.note
    assert "may have run" not in result.note
    assert host.new.presses == 1


def test_steps_run_in_one_call_and_stop_where_one_fails(engine, host) -> None:
    steps = "\n".join([
        "name: demo", "steps:", "  - open_link: notes", "  - menu: File > New Note",
        "  - key: save", "  - window: ideas", "  - assert_visible: Second",
        "  - menu: Notes > Quit Notes", "  - key: undo",
    ])
    result = engine.flow_run(yaml=steps)
    assert result["ok"] is False and result["step_index"] == 5
    assert result["code"] == "destructive_step"
    assert [step["index"] for step in result["steps_run"]] == [0, 1, 2, 3, 4]
    assert host.quit.presses == 0


def test_flow_keys_name_every_shared_command() -> None:
    assert set(COMMANDS) - {"quit"} == flows._DESKTOP_FLOW_KEY_NAMES


def test_a_slow_menu_is_awaited_and_a_truly_off_item_is_not(host, monkeypatch) -> None:
    monkeypatch.setattr(macos_menu, "until", macos_host_until)
    monkeypatch.setattr(macos_host, "until", macos_host_until)
    menu = host.bar.kids[2].kids[0]
    for item in menu.kids:
        item.values["AXParent"] = menu
    reads = {"left": 5}
    plain = FakeHost.get

    def slow(self: FakeHost, node: Node, name: str) -> Any:
        # Finder reports the old state for a while after it comes to the front.
        if node is host.save and name == "AXEnabled" and self.front_pid == PID and reads["left"]:
            reads["left"] -= 1
            return False
        return plain(self, node, name)

    monkeypatch.setattr(FakeHost, "get", slow)
    bar = MenuBar(host, PID)
    bar.press(bar.find("File > Save"), host.window)
    assert host.save.presses == 1 and reads["left"] == 0


def test_mcp_reaches_the_same_commands(engine, host, monkeypatch) -> None:
    def only_ps(argv: list[str], **options: Any) -> Any:
        assert argv[0] == "ps", argv  # The server asks who is calling, and nothing else runs.
        return real_run(argv, **options)

    monkeypatch.setattr(subprocess, "run", only_ps)
    calls = [
        ("app_list", {}), ("menu_find", {"words": "new"}),
        ("menu_and_analyze", {"path": "File > New Note"}), ("key_and_analyze", {"name": "new-window"}),
        ("app_window_and_analyze", {"title": "ideas"}), ("menu_and_analyze", {"path": "Notes > Quit Notes"}),
    ]

    async def run() -> list[dict[str, Any]]:
        async with create_connected_server_and_client_session(build_server(engine)) as client:
            replies = [await client.call_tool(name, arguments) for name, arguments in calls]
        return [
            json.loads(next(item.text for item in reply.content if item.type == "text"))
            for reply in replies
        ]

    apps, found, menu, key, window, refused = asyncio.run(run())
    assert [app["name"] for app in apps["apps"]] == ["Notes", "Finder", "Terminal"]
    assert found["items"][0] == {"path": "File > New Note", "enabled": True, "key": "cmd+n"}
    assert menu["detail"] == "File > New Note (cmd+n)" and key["ok"] is True
    assert window["detail"] == "Ideas in Notes"
    assert refused["error"]["code"] == "destructive_step_refused"
    assert host.new.presses == 2 and host.quit.presses == 0


# -- scrolling and hidden controls in a direct read ----------------------------------------


def _scrolling_table(host: FakeHost, *, bar: bool = True, pages: bool = False) -> tuple[Node, Node]:
    """A 40-row table in a 100-point view, moved by its bar or by page actions."""
    rows = [
        Node("AXRow", Node("AXTextField", box=(30, 100 + 20 * i, 200, 20), AXValue=f"Item {i}",
                           AXEnabled=True), box=(20, 100 + 20 * i, 240, 20))
        for i in range(40)
    ]
    table = Node("AXTable", *rows, box=(20, 100, 240, 800), AXDescription="Items")
    scroller = Node("AXScrollBar", box=(262, 100, 14, 100), AXValue=0.0, AXEnabled=True)
    area = Node("AXScrollArea", table, box=(20, 100, 260, 100), AXContents=[table])
    if bar:
        area.values["AXVerticalScrollBar"] = scroller
    if pages:
        area.actions = ("AXScrollDownByPage", "AXScrollUpByPage")
    host.window.kids = [area]

    def show(value: float) -> None:
        top = 100 - round(value * 700)
        table.box = (20, top, 240, 800)
        for i, row in enumerate(rows):
            row.box = (20, top + 20 * i, 240, 20)
            row.kids[0].box = (30, top + 20 * i, 200, 20)
        table.values["AXVisibleRows"] = [r for r in rows if 80 < r.box[1] < 200]

    show(0.0)
    host.show = show  # type: ignore[attr-defined]
    return area, scroller


def _table_box(runtime: MacRuntime, tmp_path: Path, mac: FakeMac) -> Any:  # noqa: F811
    found = _elements(runtime, tmp_path, mac)
    return next(el for el in found if el.type == "Table").bounds


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    from android_ui_analyser.platforms import macos_runtime

    monkeypatch.setattr(macos_runtime.time, "sleep", lambda seconds: None)


def test_a_direct_scroll_sets_the_bar_and_skips_no_row(
    runtime, host, tmp_path, mac, quick, monkeypatch  # noqa: F811
) -> None:
    _, bar = _scrolling_table(host)
    real = host.set

    def set_value(node: Node, name: str, value: Any) -> None:
        real(node, name, value)
        if node is bar and name == "AXValue":
            host.show(value)

    monkeypatch.setattr(host, "set", set_value)
    step = runtime.scroll_container(_table_box(runtime, tmp_path, mac), "up", percent=70)
    assert step.moved and step.distance == 70 and step.via == "scroll-bar"
    assert mac.calls == [] and host.front_pid == USER_APP

    bar.values["AXValue"] = 1.0
    host.show(1.0)
    runtime._acted()
    end = runtime.scroll_container(_table_box(runtime, tmp_path, mac), "up")
    assert not end.moved and end.evidence == "scroll-edge"


def test_a_page_action_that_reports_an_error_is_judged_by_what_moved(
    runtime, host, tmp_path, mac, quick, monkeypatch  # noqa: F811
) -> None:
    _scrolling_table(host, bar=False, pages=True)
    sent: list[str] = []

    def perform(node: Node, action: str) -> int:
        sent.append(action)
        host.show(0.1)
        return -25205

    monkeypatch.setattr(host, "perform", perform)
    step = runtime.scroll_container(_table_box(runtime, tmp_path, mac), "up")
    assert step.moved and step.distance == 70 and step.via == "accessibility"
    assert sent == ["AXScrollDownByPage"]


def test_a_list_is_read_whole_though_the_window_read_keeps_to_what_shows(
    runtime, host, tmp_path, mac  # noqa: F811
) -> None:
    _scrolling_table(host)
    elements = _elements(runtime, tmp_path, mac)
    assert sum(el.type == "Row" for el in elements) < 10
    box = next(el for el in elements if el.type == "Table").bounds
    assert [row.text for row in runtime.list_rows(box)] == [f"Item {i}" for i in range(40)]
    assert runtime.read_was_cut is False


def test_no_gesture_while_a_password_field_has_the_focus(runtime, host, tmp_path, mac) -> None:  # noqa: F811
    _scrolling_table(host)
    host.window.kids.append(Node("AXTextField", box=(20, 220, 200, 24), AXEnabled=True,
                                 AXSubrole="AXSecureTextField", AXFocused=True))
    with pytest.raises(DeviceError) as refused:
        runtime.scroll_container(_table_box(runtime, tmp_path, mac), "up")
    assert refused.value.code == "os_password_refused"


def test_only_overlapping_controls_cost_a_picture(
    runtime, host, tmp_path, mac, monkeypatch  # noqa: F811
) -> None:
    pictures: list[int] = []
    monkeypatch.setattr(runtime, "_picture", lambda observed: pictures.append(1) or b"")
    runtime.dump_hierarchy()
    assert pictures == []
    host.window.kids.append(Node("AXButton", box=(50, 22, 80, 30), actions=("AXPress",),
                                 AXTitle="End call", AXEnabled=True))
    runtime._acted()
    # Without a picture nothing is certain, so both stay.
    assert {"Continue", "End call"} <= {el.text for el in _elements(runtime, tmp_path, mac)}
    assert pictures


def test_a_named_process_without_a_bundle_id_is_an_app(runtime, host) -> None:
    host.bundles[4242], host.names[4242] = "", "Sample"
    assert runtime._app_id("PID:4242") == "Sample"
    host.names[4242] = "Terminal"
    with pytest.raises(DeviceError) as refused:
        runtime._app_id("PID:4242")
    assert refused.value.code == "app_not_allowed"


# -- the page in a browser, and an app that comes forward late --------------------------------


def _browser(host: FakeHost, *, on: bool = False) -> dict[str, Any]:
    """A browser that puts its page into the tree once it is asked."""
    state = {"on": on}
    page = Node("AXWebArea", Node("AXLink", box=(20, 200, 90, 20), AXTitle="Second page", AXEnabled=True),
                box=(0, 100, 400, 200), AXTitle="Paper boats")
    host.bundles[PID] = "com.google.Chrome.for.testing"
    plain, change = host.get, host.set

    def get(node: Node, name: str) -> Any:
        if name == "AXEnhancedUserInterface":
            return state["on"]
        if name == "AXChildren" and node is host.window:
            return [*node.kids, *([page] if state["on"] else [])]
        return plain(node, name)

    def set_value(node: Node, name: str, value: Any) -> None:
        if name == "AXEnhancedUserInterface":
            state["on"] = value
        else:
            change(node, name, value)

    host.get, host.set = get, set_value  # type: ignore[method-assign]
    return state


@pytest.fixture
def browsing(engine, host, monkeypatch) -> Any:
    engine.config.platforms["macos"]["app"] = f"PID:{PID}"
    engine.device._bind(f"PID:{PID}")
    return engine


def test_a_browser_page_is_read_and_the_way_back_is_recorded_first(browsing, host, monkeypatch) -> None:
    state = _browser(host)
    recorded: list[dict[str, Any]] = []

    def record(self: Engine, **change: Any) -> None:
        assert state["on"] is False, "the undo is written before the browser is asked"
        recorded.append(change)

    monkeypatch.setattr(Engine, "record_device_change", record)
    seen = browsing.analyze()
    assert "Second page" in {el.text for el in seen.elements}
    assert [(change["op"], change["args"]["process"]) for change in recorded] == [("close_page_access", PID)]
    browsing.analyze()
    assert len(recorded) == 1

    assert browsing.device.close_page_access(recorded[0]["args"]) and state["on"] is False
    host.bundles[PID] = "com.example.other"
    assert browsing.device.close_page_access(recorded[0]["args"]) is False


def test_a_page_a_screen_reader_opened_stays_open(browsing, host, monkeypatch) -> None:
    _browser(host, on=True)
    monkeypatch.setattr(Engine, "record_device_change", lambda self, **change: pytest.fail("not AuA's"))
    assert "Second page" in {el.text for el in browsing.analyze().elements}


def test_other_apps_are_never_asked_for_a_page(runtime, host) -> None:
    assert runtime.page_access_needed() is None


@pytest.mark.parametrize("clicked,front", [(60.0, USER_APP), (0.1, PID)])
def test_an_app_that_comes_forward_late_gives_the_front_back(host, monkeypatch, clicked, front) -> None:
    from android_ui_analyser.platforms import macos_runtime

    monkeypatch.setattr(macos_runtime, "until", macos_host_until)
    host.front_pid, host.clicked = PID, clicked
    macos_runtime._keep_front(host, USER_APP, PID, 0.1)
    assert host.front_pid == front


def test_a_field_under_a_button_is_not_pressed_through_it(engine, host, mac) -> None:  # noqa: F811
    join = Node("AXButton", box=(80, 105, 80, 14), AXTitle="Join", actions=("AXPress",), AXEnabled=True)
    host.window.kids.append(join)
    with pytest.raises(UsageError) as refused:
        engine.input_text(text="hello", selector={"text": "Email"})
    assert "lies under another" in str(refused.value)
    with pytest.raises(UsageError, match="lies under another"):
        engine.clear(selector={"text": "Email"})
    assert join.presses == 0 and not mac.argv_of("peekaboo", "click") and host.email.values["AXValue"] == "a@b.test"


def test_what_lies_under_a_seen_word_is_not_pressed(runtime, host, monkeypatch) -> None:
    clicks = []
    monkeypatch.setattr(runtime._tools, "mouse_click", lambda **sent: clicks.append(sent["screen"]))
    host.on_top = Node("AXGroup", box=(10, 10, 300, 200))  # a box that keeps its own button to itself
    runtime.click(60, 35)
    assert host.go.presses == 0 and clicks == [(60, 35)]
    runtime.click(40, 112)  # inside the Email field, but not its middle: a drawn button may lie there
    assert clicks.pop() == (40, 112) and not host.email.values.get("AXFocused")
    host.on_top = host.go
    runtime.click(60, 35)
    assert host.go.presses == 1 and len(clicks) == 1


@pytest.mark.parametrize("answers", [True, False])
def test_a_field_that_takes_no_cursor_when_asked_is_clicked(runtime, host, tmp_path, mac, monkeypatch, answers) -> None:  # noqa: F811
    change, clicks = host.set, []
    monkeypatch.setattr(host, "set", lambda node, name, value: (
        None if node is host.email and name == "AXFocused" else change(node, name, value)
    ))

    def click(**how: Any) -> None:
        clicks.append(how["screen"])
        if answers:
            host.email.values["AXFocused"] = True

    monkeypatch.setattr(runtime._tools, "mouse_click", click)
    email = next(el for el in _elements(runtime, tmp_path, mac) if el.bounds == (20, 100, 220, 124))
    if answers:
        runtime.click_element(email, *email.center)
    else:
        with pytest.raises(InterruptedInputError):
            runtime.click_element(email, *email.center)
    assert clicks == [(120, 112)] and mac.argv_of("peekaboo", "click") == []  # one click, never a second


def test_a_step_waits_for_what_lies_over_its_field_to_close(engine, host, monkeypatch) -> None:
    from android_ui_analyser import engine_quick

    join = Node("AXButton", box=(80, 105, 80, 14), AXTitle="Join", actions=("AXPress",), AXEnabled=True)
    host.window.kids.append(join)
    waits = []

    def pause(seconds: float) -> None:
        waits.append(seconds)
        if join in host.window.kids:
            host.window.kids.remove(join)

    monkeypatch.setattr(engine_quick.time, "sleep", pause)
    engine.do_steps(["clear Email"], observe=False)
    assert waits and join.presses == 0


def test_another_apps_last_screen_is_not_what_changed(engine, host) -> None:
    before = engine.analyze()
    before.screen.package = "com.example.before"
    before.elements[0].text = "Only in the other app"
    engine._write_cache(before)
    result = engine.menu("File > New Note")
    assert "Only in the other app" not in str(result.change)


def test_the_first_command_in_an_app_says_when_nothing_changed(engine, host) -> None:
    result = engine.menu("File > New Note")
    assert result.ok and "nothing to read in the window changed" in (result.hint or "")
    host.go.values["AXTitle"] = "Continue"
    host.new.then = lambda: host.go.values.update(AXTitle="Changed")
    engine._invalidate_cache()
    assert engine.menu("File > New Note").hint is None


def test_a_word_from_the_picture_is_not_reported_as_gone(engine, host, monkeypatch) -> None:
    from android_ui_analyser.schema import Element, Source

    seen = Element(id=0, type="Text", text="Join", bounds=(300, 200, 340, 220), center=(320, 210), source=Source.ocr)
    monkeypatch.setattr(engine, "_run_vision", lambda *_a, **_k: ([seen], ["ocr"], None))
    monkeypatch.setattr(engine.device._tools, "mouse_click", lambda **_sent: None)
    result = engine.tap(selector={"text": "Join"})
    diff = result.observation.meta.element_diff
    assert result.ok and not diff["added"] and not diff["removed"], diff


def test_a_shortcut_in_no_menu_gets_the_front_for_a_moment(runtime, host, mac) -> None:  # noqa: F811
    said = runtime.press("cmd+f")
    assert host.log == [f"front {PID}", f"front {USER_APP}"] and len(mac.argv_of("peekaboo", "press")) == 1
    assert "gave the front back" in said


def test_a_shortcut_waits_until_the_app_in_front_says_where_its_cursor_is(
    runtime, host, mac, monkeypatch  # noqa: F811
) -> None:
    real, asked = host.get, []

    def late(element: Any, name: str) -> Any:
        if name == "AXFocusedUIElement" and host.front_pid == PID:
            asked.append(len(mac.argv_of("peekaboo", "press")))
            return None if len(asked) < 3 else real(element, name) or host.window
        return real(element, name)

    monkeypatch.setattr(host, "get", late)
    runtime.press("cmd+f")
    assert asked[:3] == [0, 0, 0] and len(mac.argv_of("peekaboo", "press")) == 1


def test_a_menu_command_gives_the_front_back(runtime, host, monkeypatch) -> None:
    from android_ui_analyser.platforms import macos_runtime

    watched: list[tuple[int, int]] = []
    monkeypatch.setattr(macos_runtime, "_keep_front", lambda _host, front, pid, *_: watched.append((front, pid)))
    host.front_pid = USER_APP
    runtime.run_menu("File > New Note")
    assert macos_host_until(lambda: watched == [(USER_APP, PID)], 2)


def test_mcp_answers_in_plain_text_and_does_several_steps(engine, host) -> None:
    async def talk() -> list[str]:
        async with create_connected_server_and_client_session(build_server(engine)) as client:
            await client.call_tool("configure", {"text": True})
            seen = await client.call_tool("analyze_screen", {})
            done = await client.call_tool("do_and_analyze", {"steps": ["tap Continue", "see Continue"]})
            await client.call_tool("configure", {"text": False})
            plain = await client.call_tool("analyze_screen", {})
            return [result.content[0].text for result in (seen, done, plain)]

    seen, done, plain = asyncio.run(talk())
    assert seen.startswith("# ") and "[button] Continue el:" in seen and "[button: disabled] Send" in seen
    assert "hunter2" not in seen
    assert done.startswith("ok do 2 of 2 steps done") and host.go.presses == 1
    assert json.loads(plain)["elements"]


def _chrome(host: FakeHost, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Two windows of one browser under two profiles; New Window and Profiles open a third."""
    from android_ui_analyser.platforms import macos_browser

    monkeypatch.setattr(macos_browser, "until", lambda check, seconds: check())
    host.bundles[PID] = "com.google.Chrome"
    host.window.values["AXTitle"] = "Mail - Browser - Work"
    host.other.values["AXTitle"] = "News - Browser - Home"
    bar = Node("AXTextField", box=(100, 10, 200, 20), AXDescription="Address and search bar", AXEnabled=True)
    typed = Node("AXTextField", box=(100, 80, 200, 20), AXDescription="Address of the sender", AXEnabled=True)
    page = Node("AXWebArea", typed, box=(0, 40, 400, 260), AXTitle="New Tab")
    fresh = Node("AXWindow", bar, page, box=(0, 0, 400, 300), AXSubrole="AXStandardWindow")
    state: dict[str, Any] = {"bar": bar, "typed": typed, "fresh": fresh, "keys": [], "from": None, "focus": True}

    def appear(profile: str) -> Any:
        def act() -> None:
            state["from"] = profile
            fresh.values["AXTitle"] = f"New Tab - Browser - {profile}"
            host.windows[PID].append(fresh)
        return act

    window_item = _item("New Window", key="n")
    window_item.then = lambda: appear(host.main[PID].values["AXTitle"].rsplit(" - ", 1)[-1])()
    club = _item("Rowing Club")
    club.then = appear("Rowing Club")
    host.bar = Node("AXMenuBar", _item("Apple"), _item("Browser"), _item("File", window_item),
                    _item("Profiles", _item("Work"), _item("Home"), club, _item("Add Profile…")))
    plain = host.application

    def application(pid: int) -> Node:
        node = plain(pid)
        if state["focus"]:
            node.values["AXFocusedUIElement"] = bar
        node.values["AXFocusedWindow"] = fresh if fresh in host.windows[pid] else host.main[pid]
        return node

    def key(pid: int, code: int, **more: Any) -> None:
        state["keys"].append((pid, code))
        fresh.values["AXTitle"] = "Boats - Browser - x"

    monkeypatch.setattr(host, "application", application)
    monkeypatch.setattr(host, "key", key)
    return state


def test_an_address_opens_in_a_new_window_of_the_named_profile(browsing, host, monkeypatch) -> None:
    state = _chrome(host, monkeypatch)
    opened = browsing.device.open_link_in("example.com/boats", "home")
    assert state["from"] == "Home" and opened.detail == "https://example.com/boats in a new window of Home"
    assert state["bar"].values["AXValue"] == "https://example.com/boats"
    assert "AXValue" not in state["typed"].values and state["keys"] == [(PID, 36)]
    assert browsing.device._window is state["fresh"] and host.front_pid == USER_APP


def test_a_profile_without_a_window_is_opened_from_the_browsers_own_menu(browsing, host, monkeypatch) -> None:
    state = _chrome(host, monkeypatch)
    browsing.device.open_link_in("https://example.com", "rowing")
    assert state["from"] == "Rowing Club"
    with pytest.raises(UsageError) as caught:
        browsing.device.open_link_in("https://example.com", "nobody")
    assert caught.value.code == "macos_profile_missing" and "Rowing Club" in str(caught.value.hint)


def test_an_address_is_never_sent_to_another_field_or_a_browser_in_use(browsing, host, monkeypatch) -> None:
    state = _chrome(host, monkeypatch)
    state["focus"] = False
    with pytest.raises(DeviceError) as caught:
        browsing.device.open_link_in("example.com", "Home")
    assert caught.value.code == "open_link_failed" and state["keys"] == []
    host.front_pid, host.idle = PID, 0.5
    with pytest.raises(DeviceError) as caught:
        browsing.device.open_link_in("example.com", "Home")
    assert caught.value.code == "macos_user_busy"
    for address in ("javascript:alert(1)", "file:///etc/hosts", "two words"):
        with pytest.raises(UsageError):
            browsing.device.open_link_in(address, "Home")


def test_a_picture_of_a_sheet_leaves_out_the_window_behind_it() -> None:
    from PIL import Image

    from android_ui_analyser.platforms.macos_reader import WindowRead
    from android_ui_analyser.platforms.macos_runtime import _sheet_part

    read = WindowRead(PID, None, None, 5, (150.0, 100.0, 100.0, 40.0), "", True)
    window = (100.0, 50.0, 400.0, 300.0)
    whole = Image.new("RGB", (800, 600), "white")
    whole.paste("red", (100, 100, 300, 180))
    part = _sheet_part(whole, read, window)
    assert part.size == (200, 80) and part.getcolors() == [(16000, (255, 0, 0))]
    alone = Image.new("RGB", (200, 80), "red")
    assert _sheet_part(alone, read, window) is alone
    assert _sheet_part(Image.new("RGB", (300, 300)), read, window) is None


def test_a_slider_takes_a_number_within_its_range_and_nothing_else_does(runtime, host, tmp_path, mac) -> None:  # noqa: F811
    slider = Node("AXSlider", box=(20, 220, 200, 24), AXDescription="Level", AXValue=3.0, AXEnabled=True,
                  AXMinValue=0.0, AXMaxValue=10.0)
    host.window.kids.append(slider)
    found = {el.text: el for el in _elements(runtime, tmp_path, mac)}
    assert found["Level"].content_desc == "3"
    runtime.adjust(found["Level"], 7)
    assert slider.values["AXValue"] == 7 and mac.calls == []
    found = {el.text: el for el in _elements(runtime, tmp_path, mac)}
    with pytest.raises(UsageError) as caught:
        runtime.adjust(found["Level"], 11)
    assert "from 0 to 10" in caught.value.message and slider.values["AXValue"] == 7
    with pytest.raises(UsageError):
        runtime.adjust(found["Continue"], 1)


def test_an_id_outlives_a_change_of_words_elsewhere(runtime, host, tmp_path, mac) -> None:  # noqa: F811
    from android_ui_analyser.element_handles import descriptors

    note = Node("AXStaticText", box=(20, 250, 200, 20), AXValue="Ready")
    host.window.kids.append(note)

    def identity() -> str:
        elements = _elements(runtime, tmp_path, mac)
        return next(key for el, key in zip(elements, descriptors(elements), strict=True) if el.text == "Continue")

    before = identity()
    note.values["AXValue"] = "Hello"
    runtime._acted()
    assert identity() == before


def test_a_picture_is_read_only_where_the_tree_leaves_a_hole() -> None:
    from android_ui_analyser.engine_analyze import _tree_explains_screen
    from android_ui_analyser.schema import Element

    def named(text: str | None, *box: int) -> Element:
        return Element(id=1, type="Button", text=text, bounds=box, center=(0, 0))

    rows = [named(f"Row {i}", 0, 40 * i, 400, 40 * i + 30) for i in range(8)]
    assert _tree_explains_screen(rows, 400, 300)
    toolbar = [named("Pen", 0, 0, 60, 20), named("Rubber", 60, 0, 120, 20)]
    assert not _tree_explains_screen(toolbar, 400, 300)
    # A canvas with a name is still a hole. A page of text is not.
    assert not _tree_explains_screen([*toolbar, named("Canvas", 0, 20, 400, 300)], 400, 300)
    assert _tree_explains_screen([named("A long letter to a friend about the boats " * 3, 0, 20, 400, 300)], 400, 300)
    assert not _tree_explains_screen([named(None, 0, 0, 400, 300)], 400, 300)


def test_a_list_of_thousands_of_rows_is_read_near_the_window_only(runtime, host, tmp_path, mac) -> None:  # noqa: F811
    rows = [Node("AXStaticText", box=(20, -50_000 + 20 * i, 300, 20), AXValue=f"Line {i}") for i in range(6000)]
    chat = Node("AXList", *rows, box=(20, -50_000, 300, 120_000), AXDescription="Lines")
    host.window.kids = [chat, Node("AXButton", box=(20, 270, 80, 20), AXTitle="After", AXEnabled=True, actions=())]
    asked: list[int] = []
    plain = host.box
    host.box = lambda node: asked.append(1) or plain(node)  # type: ignore[method-assign]
    seen = {el.text for el in _elements(runtime, tmp_path, mac)}
    assert {"Line 2500", "Line 2514", "After"} <= seen and "Line 0" not in seen
    assert runtime.read_was_cut is False and len(asked) < 60
    rows.reverse()  # newest first, bottom to top: leave nothing out
    chat.kids = rows[:200]
    runtime._acted()
    assert sum(1 for node in runtime._observe().direct.nodes if node["ax_role"] == "AXStaticText") == 200


def test_the_menu_of_an_item_is_asked_from_the_item_itself(runtime, host, tmp_path, mac, monkeypatch) -> None:  # noqa: F811
    asked: list[str] = []
    note = Node("AXStaticText", box=(20, 220, 200, 20), AXValue="A note", actions=("AXShowMenu",))
    host.window.kids.append(note)
    monkeypatch.setattr(host, "perform", lambda node, action: asked.append(action) or CANNOT_COMPLETE)
    found = {el.text: el for el in _elements(runtime, tmp_path, mac)}
    runtime.show_item_menu(found["A note"])  # Busy with its menu, so it cannot answer.
    assert asked == ["AXShowMenu"] and mac.calls == []
    with pytest.raises(UsageError):
        runtime.show_item_menu({el.text: el for el in _elements(runtime, tmp_path, mac)}["Continue"])


def test_a_point_without_a_control_and_a_double_click_use_auas_own_mouse(runtime, host, mac, monkeypatch) -> None:  # noqa: F811
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(runtime._tools, "mouse_click", lambda **how: sent.append(how))
    runtime.click(300, 290)
    runtime.double_click(60, 180)
    assert [(s["screen"], s["clicks"], s["window_id"]) for s in sent] == [((300, 290), 1, 90), ((60, 180), 2, 90)]
    assert mac.calls == [] and host.front_pid == USER_APP
    runtime.click(60, 35)
    assert host.go.presses == 1 and len(sent) == 2  # a control is pressed, not clicked
    monkeypatch.setattr(runtime._tools, "mouse_click", lambda **how: "the window changed")
    with pytest.raises(DeviceError) as caught:
        runtime.double_click(60, 180)
    assert caught.value.code == "input_not_sent"


# -- found in review: other windows, doubled presses, small sliders ---------------------------


def test_a_window_the_user_clicked_is_never_taken_for_the_result_of_an_action(runtime, host, tmp_path, mac) -> None:  # noqa: F811
    runtime.select_window("ideas")
    host.other.kids.append(Node("AXButton", box=(5, 40, 60, 20), AXTitle="Next", AXEnabled=True, actions=("AXPress",)))
    host.other.kids[-1].then = lambda: host.main.update({PID: host.window})  # the user clicks theirs meanwhile
    button = next(el for el in _elements(runtime, tmp_path, mac) if el.text == "Next")
    runtime.click_element(button, *button.center)
    assert "Second" in {el.text for el in _elements(runtime, tmp_path, mac)}

    fresh = Node("AXWindow", Node("AXStaticText", box=(5, 5, 50, 20), AXValue="Brand new"),
                 box=(0, 0, 300, 200), AXTitle="New", AXSubrole="AXStandardWindow")

    def open_one() -> None:
        host.windows[PID].append(fresh)
        host.main[PID] = fresh

    host.other.kids[-1].then = open_one
    button = next(el for el in _elements(runtime, tmp_path, mac) if el.text == "Next")
    runtime.click_element(button, *button.center)
    assert "Brand new" in {el.text for el in _elements(runtime, tmp_path, mac)}


def test_a_closed_window_is_not_replaced_by_another_one(runtime, host, tmp_path, mac) -> None:  # noqa: F811
    runtime.select_window("ideas")
    host.windows[PID].remove(host.other)
    host.other.values["AXRole"] = None
    runtime._acted()
    with pytest.raises(DeviceError) as caught:
        runtime._observe()
    assert caught.value.code == "macos_no_window" and "has closed" in caught.value.message


@pytest.mark.parametrize("error,peekaboo", [(-25206, True), (-25200, False)])
def test_a_press_that_reports_an_error_is_not_sent_again(runtime, host, tmp_path, mac, monkeypatch, error, peekaboo) -> None:  # noqa: F811
    from android_ui_analyser.platforms import macos_runtime

    monkeypatch.setattr(macos_runtime, "until", lambda check, seconds: check())
    button = next(el for el in _elements(runtime, tmp_path, mac) if el.text == "Continue")
    host.go.error = error
    if peekaboo:
        now = runtime._current()
        node = next(node for node in now.elements if node["label"] == "Continue")
        assert runtime._press_direct(now, node) is False  # nothing was pressed, so a click may follow
    else:
        with pytest.raises(InterruptedInputError):
            runtime.click_element(button, *button.center)
        assert mac.argv_of("peekaboo", "click") == []


def test_a_small_slider_must_really_move(runtime, host, tmp_path, mac, monkeypatch) -> None:  # noqa: F811
    from android_ui_analyser.platforms import macos_runtime

    monkeypatch.setattr(macos_runtime, "until", lambda check, seconds: check())
    slider = Node("AXSlider", box=(20, 220, 200, 24), AXDescription="Volume", AXValue=0.0, AXEnabled=True,
                  AXMinValue=0.0, AXMaxValue=1.0)
    host.window.kids.append(slider)
    monkeypatch.setattr(host, "set", lambda node, name, value: None)
    volume = next(el for el in _elements(runtime, tmp_path, mac) if el.text == "Volume")
    with pytest.raises(DeviceError) as caught:
        runtime.adjust(volume, 0.5)
    assert caught.value.code == "no_change"


@pytest.mark.parametrize("path,selector,asks", [
    (("Message", "Move to", "Trash"), "", True),
    (("Mailbox", "Erase Deleted Items", "In All Accounts…"), "", True),
    (("Datei", "Löschen"), "", True),
    (("Ablage", "In den Papierkorb legen"), "", True),
    (("Item", "Weg damit"), "delete:", True),
    (("File", "New Window"), "", False),
    (("Edit", "Copy"), "copy:", False),
    (("View", "Posts"), "", False),
])
def test_every_part_of_a_menu_path_counts_in_any_language(path, selector, asks) -> None:
    item = macos_menu.MenuItem(path, None, True, None, selector, False, False)
    assert consequential(item) is asks


def test_a_key_by_another_name_is_the_same_key(host, runtime) -> None:
    trash = _item("Move to Trash", key="\x08")
    host.bar.kids[2].kids[0].kids.append(trash)
    bar = MenuBar(host, PID)
    for name in ("cmd+delete", "cmd+backspace", "command+del"):
        assert bar.by_key(name).name == "File > Move to Trash"
        with pytest.raises(UsageError):
            runtime.press(name)
    assert trash.presses == 0
    host.bar.kids[2].kids[0].kids.remove(trash)
    with pytest.raises(UsageError) as caught:
        runtime.press("cmd+backspace")  # no such menu item, so nobody knows what it does
    assert caught.value.code == "destructive_step_refused"


def test_the_closest_profile_wins_and_a_tie_is_not_guessed(browsing, host, monkeypatch) -> None:
    state = _chrome(host, monkeypatch)
    host.window.values["AXTitle"] = "Mail - Browser - Workshop"
    browsing.device.open_link_in("https://example.com", "Rowing Club")
    assert state["from"] == "Rowing Club"
    items = host.bar.kids[-1].kids[0].kids
    items[:] = [_item("Mira (Home)"), _item("Mira (Work)"), _item("Edit…")]
    with pytest.raises(UsageError) as caught:
        browsing.device.open_link_in("https://example.com", "Mira")
    assert caught.value.code == "selector_ambiguous" and "Edit" not in str(caught.value.hint)


def test_a_read_that_was_cut_says_so(engine, host, monkeypatch) -> None:
    from android_ui_analyser.platforms import macos_reader
    from android_ui_analyser.screen_text import render_text

    monkeypatch.setattr(macos_reader, "_MAX_NODES", 5)
    monkeypatch.setattr(engine.device, "_picture", lambda observed: b"")
    seen = engine.analyze(with_ocr=False)
    assert seen.meta.read_was_cut is True
    assert "some of it is missing" in (render_text(json.loads(seen.model_dump_json())) or "")


def test_scroll_to_goes_past_the_end_and_back(engine, host, quick, monkeypatch) -> None:
    area, bar = _scrolling_table(host)
    table = area.kids[0]
    real, show = host.set, host.show

    def set_value(node: Node, name: str, value: Any) -> None:
        real(node, name, value)
        if node is bar and name == "AXValue":
            show(value)
            # At its end the table no longer reaches the bottom of the window.
            table.box = (*table.box[:3], 800 if value < 1 else 795)

    monkeypatch.setattr(host, "set", set_value)
    monkeypatch.setattr(engine.device, "_picture", lambda observed: b"")
    assert engine.scroll_to("Item 39", max_swipes=40, observe=False).ok
    missing = engine.scroll_to("Item 99", max_swipes=40, observe=False)
    assert not missing.ok and "container-unverified" not in str(missing.detail)
    assert engine.scroll_to("Item 1", direction="down", max_swipes=40, observe=False).ok


def test_a_missed_name_does_not_leave_a_picture_in_place_of_the_controls(engine, host, monkeypatch) -> None:
    from android_ui_analyser.schema import ScreenSource

    before = engine.analyze(with_ocr=False)
    seen_only = before.model_copy(update={
        "elements": [], "screen": before.screen.model_copy(update={"source": ScreenSource.vision}),
    })
    engine._last_analyze_result = seen_only  # what a look at the picture alone leaves behind
    after = engine.analyze(source="hierarchy", with_ocr=False, record=False)
    assert "Continue" in {el.text for el in after.elements}


def test_do_stays_in_its_window_when_the_user_opens_another_one(engine, host, tmp_path, mac) -> None:  # noqa: F811
    host.other.kids.append(Node("AXButton", box=(5, 40, 60, 20), AXTitle="Greet", AXEnabled=True, actions=("AXPress",)))
    greet = Node("AXButton", box=(300, 20, 80, 30), AXTitle="Greet", AXEnabled=True, actions=("AXPress",))
    host.window.kids.append(greet)
    host.go.then = lambda: host.main.update({PID: host.other})  # the user clicks their other window
    done = engine.do_steps(["tap Continue", "tap Greet"])
    assert done.ok and greet.presses == 1 and host.other.kids[-1].presses == 0
    assert engine.device._window is None, "only for this call"


def test_do_goes_on_when_its_own_dialog_window_closes(engine, host) -> None:
    dialog = Node("AXWindow", Node("AXButton", box=(5, 40, 60, 20), AXTitle="Fine", AXEnabled=True, actions=("AXPress",)),
                  box=(0, 0, 200, 90), AXTitle="Note", AXSubrole="AXDialog")

    def show() -> None:
        host.windows[PID].append(dialog)
        host.main[PID] = dialog

    def close() -> None:
        host.windows[PID].remove(dialog)
        dialog.values["AXRole"] = None
        host.main[PID] = host.window

    host.go.then, dialog.kids[0].then = show, close
    done = engine.do_steps(["tap Continue", "tap Fine", "see Continue"])
    assert done.ok, done.detail


def test_the_mac_profile_answers_in_text_without_being_asked(engine, host) -> None:
    async def talk() -> list[str]:
        async with create_connected_server_and_client_session(build_server(engine, tool_profile="mac")) as client:
            seen = await client.call_tool("analyze_screen", {})
            done = await client.call_tool("open_link_and_analyze", {"uri": "notes", "package": "x"})
            return [result.content[0].text for result in (seen, done)]

    seen, _ = asyncio.run(talk())
    assert seen.startswith("# ") and "[button] Continue" in seen


def test_a_browser_is_asked_for_its_page_before_the_window_opens(browsing, host, monkeypatch) -> None:
    state = _chrome(host, monkeypatch)
    order: list[str] = []
    access = {"on": False}
    plain, change = host.get, host.set

    def get(node: Node, name: str) -> Any:
        return access["on"] if name == "AXEnhancedUserInterface" else plain(node, name)

    def put(node: Node, name: str, value: Any) -> None:
        if name == "AXEnhancedUserInterface":
            access["on"] = value
            order.append("asked")
            assert state["fresh"] not in host.windows[PID]
        else:
            change(node, name, value)

    monkeypatch.setattr(host, "get", get)
    monkeypatch.setattr(host, "set", put)
    monkeypatch.setattr(Engine, "record_device_change", lambda self, **change: order.append(change["kind"]))
    browsing.open_link("example.com", profile="Home", observe=False)
    assert order == ["page_access", "asked"] and state["fresh"] in host.windows[PID]


def test_a_page_that_is_kept_back_is_said_to_be_missing(browsing, host, monkeypatch) -> None:
    from android_ui_analyser.screen_text import render_text

    _browser(host, on=True)["on"] = True
    assert browsing.analyze(with_ocr=False).meta.lossy_hint is None
    host.window.kids = list(host.window.kids)
    monkeypatch.setattr(host, "children", lambda node: node.kids)
    plain = host.get
    monkeypatch.setattr(host, "get", lambda node, name: node.kids if name == "AXChildren" else plain(node, name))
    browsing.device._acted()
    seen = browsing.analyze(with_ocr=False, no_cache=True)
    assert "keep a page back" in str(seen.meta.lossy_hint)
    assert "! This browser window shows no page" in (render_text(json.loads(seen.model_dump_json())) or "")


def test_a_browser_with_one_profile_opens_a_window_though_no_title_names_it(browsing, host, monkeypatch) -> None:
    state = _chrome(host, monkeypatch)
    host.windows[PID] = [host.window]
    host.window.values["AXTitle"] = "Mail - Browser"
    host.bar.kids[-1].kids[0].kids[:] = [_item("My Browser"), _item("Edit…"), _item("Add Profile…")]
    browsing.device.open_link_in("https://example.com", "my browser")
    assert state["fresh"] in host.windows[PID] and state["keys"] == [(PID, 36)]


def test_a_profile_that_only_comes_forward_still_gets_its_own_window(browsing, host, monkeypatch) -> None:
    state = _chrome(host, monkeypatch)
    for window in (host.window, host.other):
        window.values["AXTitle"] = "Mail - Browser"
    items = host.bar.kids[-1].kids[0].kids
    items[0].then = lambda: host.main.update({PID: host.other})
    browsing.device.open_link_in("https://example.com", "Work")
    assert items[0].presses == 1 and state["fresh"] in host.windows[PID]


def test_an_address_never_opens_under_another_profile(browsing, host, monkeypatch) -> None:
    state = _chrome(host, monkeypatch)
    items = host.bar.kids[-1].kids[0].kids
    items[2].then = None  # the profile takes its time, and the Work window stays in front
    with pytest.raises(DeviceError) as caught:
        browsing.device.open_link_in("https://example.com", "Rowing Club")
    assert caught.value.code == "macos_profile_missing" and "'Work'" in caught.value.message
    assert state["fresh"] not in host.windows[PID] and state["keys"] == []


def test_do_follows_a_window_that_opens_a_little_late(engine, host, monkeypatch) -> None:
    late = Node("AXWindow", Node("AXButton", box=(5, 40, 60, 20), AXTitle="Finish", AXEnabled=True, actions=("AXPress",)),
                box=(0, 0, 200, 90), AXTitle="Late", AXSubrole="AXStandardWindow")
    reads = {"left": 0}
    plain = host.application

    def application(pid: int) -> Node:
        if reads["left"]:
            reads["left"] -= 1
            if not reads["left"]:
                host.windows[PID].append(late)
                host.main[PID] = late
        return plain(pid)

    monkeypatch.setattr(host, "application", application)
    monkeypatch.setattr(engine.device, "_picture", lambda observed: b"")
    host.go.then = lambda: reads.update(left=25)
    done = engine.do_steps(["tap Continue", "tap Finish"])
    assert done.ok and late.kids[0].presses == 1, done.detail


def test_an_app_that_stops_answering_has_not_confirmed_a_press(runtime, host, tmp_path, mac, monkeypatch) -> None:  # noqa: F811
    from android_ui_analyser.platforms import macos_runtime

    monkeypatch.setattr(macos_runtime, "until", lambda check, seconds: check())
    button = next(el for el in _elements(runtime, tmp_path, mac) if el.text == "Continue")
    app = host.application(PID)
    monkeypatch.setattr(host, "application", lambda pid: app)
    host.go.error, host.go.then = -25200, lambda: app.values.update(AXWindows=None)
    with pytest.raises(InterruptedInputError):
        runtime.click_element(button, *button.center)


def test_a_busy_mac_that_cannot_name_a_running_app_is_asked_again(runtime, host, monkeypatch) -> None:
    from android_ui_analyser.platforms import macos_runtime

    monkeypatch.setattr(macos_runtime, "until", lambda check, seconds: check() or check())
    answers = iter(["", "", APP_ID])
    monkeypatch.setattr(host, "app_name", lambda pid: "")
    monkeypatch.setattr(host, "bundle_id", lambda pid: next(answers))
    monkeypatch.setattr(macos_runtime, "_exists", lambda pid: True)
    assert runtime._pid(f"PID:{PID}") == PID
    monkeypatch.setattr(host, "bundle_id", lambda pid: "")
    monkeypatch.setattr(macos_runtime, "_exists", lambda pid: False)
    with pytest.raises(DeviceError):
        runtime._pid(f"PID:{PID}")


def test_a_command_that_changed_nothing_says_so_and_keeps_its_name(engine, host) -> None:
    # The first one too: AuA took a quick look by itself before it sent the key.
    for quiet in (engine.key("cmd+n"), engine.key("cmd+n"), engine.menu("File > New Note")):
        assert quiet.ok and quiet.detail == "File > New Note (cmd+n)"
        assert "nothing to read in the window changed" in quiet.hint and "--find" in quiet.hint
    last = engine.do_steps(["key cmd+n"])
    assert last.ok and last.detail.endswith("nothing to read changed after the last key") and last.hint
    assert host.new.presses == 4  # each call sent it once


def test_a_shortcut_that_did_nothing_names_a_field_to_tap_first(engine, host) -> None:
    email = next(el for el in engine.analyze().elements if "Email" in (el.text, el.content_desc))
    assert not email.focused
    for quiet in (engine.key("cmd+n"), engine.do_steps(["key cmd+n"])):
        assert f"`tap-and-analyze {email.published_id}`" in quiet.hint
    assert "No text field has the cursor" not in engine.menu("File > New Note").hint
    host.email.values["AXFocused"] = True
    engine.analyze()
    assert "No text field has the cursor" not in engine.key("cmd+n").hint
    host.email.values.update(AXFocused=False, AXEnabled=False)
    engine.analyze()
    assert "No text field has the cursor" not in engine.key("cmd+n").hint


def test_a_tap_that_puts_the_cursor_in_a_field_is_not_called_ignored(engine, host) -> None:
    def email() -> Any:
        return next(el for el in engine.analyze().elements if "Email" in (el.text, el.content_desc))

    tapped = engine.tap(email().published_id)
    assert email().focused
    assert tapped.detail == "the cursor is in this field" and tapped.hint is None
    for name in ("Email", email().published_id):
        engine.analyze()
        again = engine.do_steps([f"tap {name}"])
        assert again.ok and again.hint is None and again.detail == "1 of 1 steps done"
    host.go.then = None
    engine.analyze()
    assert "nothing to read changed" in engine.do_steps(["tap Continue"]).detail  # a cursor elsewhere proves nothing


@pytest.mark.parametrize("change", ["adds", "removes", "moves the cursor"])
def test_a_command_that_changed_something_has_nothing_to_explain(engine, host, change) -> None:
    def then() -> None:
        if change == "adds":
            host.window.kids.append(Node("AXTextField", box=(20, 270, 80, 20), AXDescription="Search", AXEnabled=True))
        elif change == "removes":
            host.window.kids.remove(host.go)
        else:
            host.email.values["AXFocused"] = True

    engine.analyze()
    host.new.then = then
    assert engine.key("cmd+n").hint is None


def test_copy_and_save_have_nothing_to_show(engine) -> None:
    hint = engine.platform.unanswered_command_hint
    assert not any(map(hint, ("copy", "cmd+C", "save", "Edit > Copy", "File > Save")))
    assert hint("cmd+f") and hint("File > Save As…")


def test_the_text_starts_with_the_title_of_the_window(engine, host) -> None:
    from android_ui_analyser.memory import propose_name
    from android_ui_analyser.screen_text import render_text

    def first() -> str:
        return str(render_text(engine.analyze().model_dump(mode="json"))).splitlines()[0]

    assert first().startswith("# Budget – Notes · ")
    host.window.values["AXTitle"] = "Harbour box"  # only the title is new
    assert first().startswith("# Harbour box · ")
    assert propose_name(title="full screen button") != "full_screen_button"


def test_a_command_with_nothing_to_compare_against_is_not_called_ignored(engine, host) -> None:
    def another() -> None:
        host.window.kids.append(Node("AXTextField", box=(20, 200 + 20 * host.new.presses, 80, 18),
                                     AXDescription=f"Note {host.new.presses}", AXEnabled=True))

    engine.analyze()
    host.new.then = another
    done = engine.do_steps(["key cmd+n", "key cmd+n"])
    assert done.ok and done.hint is None and done.detail == "2 of 2 steps done"
    engine.key("cmd+n", observe=False)
    assert engine.key("cmd+n").hint is None and host.new.presses == 4


def test_a_new_window_title_is_a_change(engine, host) -> None:
    engine.analyze()
    host.new.then = lambda: host.window.values.update(AXTitle="Draft 2")
    result = engine.key("cmd+n")
    assert result.hint is None and result.change["changed"] and result.change["window_title"] == "Draft 2"


def test_keys_that_only_move_the_cursor_have_nothing_to_show(engine) -> None:
    hint = engine.platform.unanswered_command_hint
    assert not any(map(hint, ("cmd+a", "select-all", "Edit > Select All", "left", "shift+alt+right", "home")))
    assert hint("escape") and hint("return")


def test_a_locked_mac_is_named_and_the_window_is_kept(runtime, host, tmp_path, mac) -> None:  # noqa: F811
    runtime.select_window("ideas")
    windows, main = host.windows[PID], host.main[PID]
    host.windows[PID], host.main[PID], host.screen_locked = [], None, True
    host.other.values["AXRole"] = None
    runtime._acted()
    with pytest.raises(DeviceError) as caught:
        runtime.dump_hierarchy()
    assert caught.value.code == "macos_locked"
    with pytest.raises(DeviceError) as caught, host.in_front(PID, host.window):
        pass
    assert caught.value.code == "macos_locked" and host.front() != PID
    host.windows[PID], host.main[PID], host.screen_locked = windows, main, False
    host.other.values["AXRole"] = "AXWindow"
    assert "Second" in runtime.dump_hierarchy()


def test_keys_that_aua_sends_are_not_taken_for_the_user() -> None:
    """macOS sets the clock for any input, and the one of kind 0, back for sent keys as well."""
    clocks = {0: 0.2, 10: 40.0, 5: 90.0}
    alone = object.__new__(FakeHost)
    alone._quartz = SimpleNamespace(
        kCGEventSourceStateHIDSystemState=1,
        CGEventSourceSecondsSinceLastEventType=lambda state, kind: clocks.get(kind, 0.2 if kind > 31 else 500.0),
    )
    assert MacHost.idle_seconds(alone) == 40.0
    clocks[5] = 1.0  # a real move of the mouse
    assert MacHost.idle_seconds(alone) == 1.0


def test_the_first_command_looks_before_it_acts(engine, host) -> None:
    # Nobody analyzed yet. The change must still be seen, not called "no confirmed change".
    host.new.then = lambda: host.go.values.update(AXTitle="Changed")
    done = engine.key("cmd+n")
    assert done.ok and host.new.presses == 1
    assert not done.stale_risk


def test_steps_do_not_look_again_before_each_one(engine, host, monkeypatch) -> None:
    from android_ui_analyser import engine_observation

    looks = []
    first_look = engine_observation._first_look
    monkeypatch.setattr(type(engine), "_first_look", lambda self: looks.append(1) or first_look(self))
    engine.analyze()
    assert engine.do_steps(["key cmd+n", "key cmd+n", "key cmd+n"]).ok
    assert len(looks) <= 1


def test_a_file_opens_in_the_app_the_caller_names(engine, host, mac, monkeypatch, tmp_path) -> None:  # noqa: F811
    plan = tmp_path / "my plan.txt"
    plan.write_text("x")
    fresh = Node("AXWindow", Node("AXStaticText", box=(1, 1, 9, 9), AXValue="Row out"), box=(0, 0, 90, 90),
                 AXTitle="other", AXDocument=plan.as_uri())

    def opens(*arguments: str) -> None:
        assert arguments == ("-g", "-a", "/Applications/Notes.app", str(plan))
        host.windows[PID].append(fresh)  # behind the document that was already there
        host.front_pid = PID

    monkeypatch.setattr(type(engine.device), "_open", lambda self, *arguments: opens(*arguments))
    done = engine.do_steps([f"open {plan} in notes"])
    assert done.ok, done.detail
    assert any(el.text == "Row out" for el in done.observation.elements)
    assert host.front_pid == USER_APP


def test_a_file_that_does_not_show_up_is_said_and_not_opened_twice(runtime, host, mac, tmp_path, monkeypatch) -> None:  # noqa: F811
    from android_ui_analyser.platforms import macos_runtime

    monkeypatch.setattr(macos_runtime, "_DOCUMENT_S", 0.01)
    plan = tmp_path / "plan.txt"
    plan.write_text("x")
    with pytest.raises(DeviceError, match="no window of it names that file") as caught:
        runtime.open_link_in(str(plan), "notes")
    assert "Do not open it again" in caught.value.hint and len(mac.argv_of("open")) == 1


@pytest.mark.parametrize("app", ["terminal", "Python Launcher"])
def test_a_file_is_never_run(runtime, host, mac, tmp_path, monkeypatch, app: str) -> None:  # noqa: F811
    script = tmp_path / "a.py"
    script.write_text("x")
    monkeypatch.setattr(Apps, "installed", lambda self: [
        App("Python Launcher", "org.python.PythonLauncher", "/Applications/Python Launcher.app"),
    ])
    with pytest.raises((DeviceError, UsageError)) as caught:
        runtime.open_link_in(str(script), app)
    assert caught.value.code == "app_not_allowed" and not mac.argv_of("open")


def test_a_step_that_only_looked_does_not_cast_doubt_on_the_screen(engine, host) -> None:
    engine.analyze()
    for step in ("see Nonsense", "wait gone Continue"):
        done = engine.do_steps([step])
        assert not done.ok and not done.stale_risk


def test_a_file_name_may_have_spaces_and_the_word_in(tmp_path) -> None:
    from android_ui_analyser.engine_quick import parse_quick_step

    made = tmp_path / "made in spain.txt"
    made.write_text("x")
    whole = parse_quick_step(f"open {made}")
    assert (whole.what, whole.into) == (str(made), "")
    named = parse_quick_step(f"open {made} in textedit")
    assert (named.what, named.into) == (str(made), "textedit")


# -- found in review: what lies over a field, and who has the front ---------------------------


@pytest.fixture
def shy(runtime, host, monkeypatch) -> Any:
    """A field that takes no cursor when asked, and the clicks that AuA's own mouse makes."""
    change, clicks = host.set, []
    monkeypatch.setattr(host, "set", lambda node, name, value: (
        None if node is host.email and name == "AXFocused" else change(node, name, value)
    ))

    def click(**how: Any) -> None:
        clicks.append(how["screen"])
        host.email.values["AXFocused"] = True

    monkeypatch.setattr(runtime._tools, "mouse_click", click)
    return clicks


def _email(runtime, tmp_path, mac) -> Any:  # noqa: F811
    return next(el for el in _elements(runtime, tmp_path, mac) if el.bounds == (20, 100, 220, 124))


@pytest.mark.parametrize("listed", [True, False])
def test_a_field_under_something_bigger_is_not_clicked(runtime, host, shy, tmp_path, mac, listed) -> None:  # noqa: F811
    pay = Node("AXButton", box=(0, 90, 300, 60), AXTitle="Pay", actions=("AXPress",), AXEnabled=True)
    if listed:
        host.window.kids.append(pay)
    else:
        host.on_top = pay
    email = _email(runtime, tmp_path, mac)
    with pytest.raises(UsageError) as refused:
        runtime.click_element(email, *email.center)
    assert refused.value.code == "control_covered" and shy == [] and pay.presses == 0


def test_a_field_with_a_link_in_its_middle_is_clicked_beside_it(runtime, host, shy, tmp_path, mac) -> None:  # noqa: F811
    link = Node("AXLink", box=(90, 102, 60, 20), AXTitle="Harbour", actions=("AXPress",), AXEnabled=True,
                AXParent=host.email)
    host.email.kids.append(link)
    email = _email(runtime, tmp_path, mac)
    runtime.click_element(email, *email.center)
    assert len(shy) == 1 and not 90 <= shy[0][0] <= 150 and link.presses == 0


def test_a_click_is_a_way_out_of_a_password_field(runtime, host, shy, tmp_path, mac) -> None:  # noqa: F811
    host.secret.values["AXFocused"] = True
    email = _email(runtime, tmp_path, mac)
    runtime.click_element(email, *email.center)
    runtime.click(40, 112)
    assert len(shy) == 2


def test_clear_never_presses_what_lies_over_two_nested_fields(runtime, host) -> None:
    inner = Node("AXTextField", box=(30, 102, 180, 20), AXDescription="Email", AXEnabled=True, AXParent=host.email)
    host.email.kids.append(inner)
    join = Node("AXButton", box=(80, 105, 80, 14), AXTitle="Join", actions=("AXPress",), AXEnabled=True)
    host.window.kids.append(join)
    with pytest.raises(UsageError) as refused:
        runtime.click_field(120, 112)
    assert refused.value.code == "control_covered" and join.presses == 0


def test_another_window_of_the_app_hides_nothing(runtime, host, shy) -> None:
    host.on_top = Node("AXButton", box=(0, 0, 90, 90), AXWindow=host.other)
    runtime.click(60, 35)
    assert host.go.presses == 1 and shy == []


@pytest.mark.parametrize("chord", ["command+f", "control+f"])
def test_long_names_of_shortcut_keys_get_the_front_too(runtime, host, mac, chord) -> None:  # noqa: F811
    runtime.press(chord)
    assert host.log == [f"front {PID}", f"front {USER_APP}"]


def test_the_front_goes_back_to_where_the_user_is_now(host, monkeypatch) -> None:
    from android_ui_analyser.platforms import macos_runtime

    seen = iter([USER_APP, FINDER_PID, PID])
    monkeypatch.setattr(host, "front", lambda: next(seen))
    macos_runtime._keep_front(host, USER_APP, PID, 5)
    assert host.log == [f"front {FINDER_PID}"]


def test_one_front_watch_at_a_time_and_none_for_what_needs_the_front(runtime, host, mac, monkeypatch) -> None:  # noqa: F811
    from android_ui_analyser.platforms import macos_runtime

    ends: list[Any] = []
    monkeypatch.setattr(macos_runtime, "_keep_front", lambda _host, front, pid, seconds, over: ends.append(over))
    runtime.run_menu("File > New Note")
    runtime.run_menu("File > New Note")
    assert macos_host_until(lambda: len(ends) == 2, 2) and sorted(over() for over in ends) == [False, True]
    runtime.long_click(60, 35)
    assert all(over() for over in ends)


def test_a_menu_command_that_was_not_confirmed_is_watched_too(runtime, host, monkeypatch) -> None:
    watched: list[Any] = []
    monkeypatch.setattr(runtime, "_watch_front", lambda front, seconds: watched.append(front))
    monkeypatch.setattr(macos_menu.MenuBar, "press", lambda *_: (_ for _ in ()).throw(InterruptedInputError("?")))
    with pytest.raises(InterruptedInputError):
        runtime.run_menu("File > New Note")
    assert watched == [USER_APP]


@pytest.mark.parametrize("late", ["many", "long"])
def test_a_change_far_down_or_late_in_a_text_is_not_called_nothing(engine, host, late) -> None:
    if late == "many":
        rows = [Node("AXStaticText", box=(1, 1 + n, 50, 9), AXValue=f"Line {n}") for n in range(90)]
        host.window.kids += rows
        host.new.then = lambda: rows[-1].values.update(AXValue="Other")
    else:
        host.email.values["AXValue"] = "a" * 60
        host.new.then = lambda: host.email.values.update(AXValue="a" * 60 + " more")
    result = engine.menu("File > New Note")
    assert "nothing to read in the window changed" not in (result.hint or "")


def test_an_older_change_is_not_the_effect_of_a_later_tap(engine, host) -> None:
    from android_ui_analyser.schema import ScreenSource

    tree = engine.analyze()
    seen = tree.model_copy(deep=True)
    seen.screen.source = ScreenSource.vision
    engine._write_cache(seen)
    old = seen.model_copy(deep=True)
    old.elements[0].text = "Before the window changed"
    engine._tree_behind_picture = (tree, old)
    with engine._acting("tap"):
        kept = engine._pre_action_state
    engine._write_cache(seen)
    engine._tree_behind_picture = (tree, seen)
    with engine._acting("tap"):
        used = engine._pre_action_state
    assert kept["source_frame"].screen.source is ScreenSource.vision
    assert used["source_frame"].screen.source is not ScreenSource.vision


@pytest.mark.parametrize("owner,size,stays", [
    ("Spotlight", (680.0, 60.0), True),
    ("Alfred", (30.0, 24.0), False),  # only its icon in the menu bar
    ("Notes", (680.0, 60.0), False),
])
def test_an_app_the_user_opened_from_a_launcher_stays_in_front(monkeypatch, owner, size, stays) -> None:
    from android_ui_analyser.platforms import macos_runtime

    real = MacHost.__new__(MacHost)
    real._launcher_seen, real.borrowing = float("-inf"), False
    real._quartz = SimpleNamespace(  # no click and no Command for a minute
        CGEventSourceSecondsSinceLastEventType=lambda *_: 60.0, kCGEventSourceStateHIDSystemState=1,
        kCGEventLeftMouseDown=1, kCGEventFlagsChanged=12,
    )
    theirs = ScreenWindow(1, USER_APP, "Editor", "", 0, (0.0, 0.0, 800.0, 600.0))
    launcher = ScreenWindow(2, 9, owner, "", 23, (100.0, 100.0, *size))
    opened = ScreenWindow(3, PID, "Boats", "", 0, (0.0, 0.0, 800.0, 600.0))
    shown = iter([[launcher, theirs], [theirs], [opened, theirs]])
    monkeypatch.setattr(real, "screen_windows", lambda: next(shown))
    sent: list[int] = []
    monkeypatch.setattr(real, "activate", sent.append)
    macos_runtime._keep_front(real, USER_APP, PID, 5)
    assert sent == ([] if stays else [USER_APP])
