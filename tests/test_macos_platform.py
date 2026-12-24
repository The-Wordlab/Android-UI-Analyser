"""The macOS adapter drives Peekaboo through one seam and never presses what it must not."""

from __future__ import annotations

import io
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from android_ui_analyser.config import Config
from android_ui_analyser.engine import Engine
from android_ui_analyser.errors import ConfigError, DeviceError, InterruptedInputError, UsageError
from android_ui_analyser.platforms import (
    AttachedTargetCase,
    PlatformFactory,
    macos_tree,
    registry,
    run_attached_target_conformance,
)
from android_ui_analyser.platforms.geometry import DisplayGeometry
from android_ui_analyser.platforms.ios_tools import CommandResult
from android_ui_analyser.platforms.macos import MacPlatform
from android_ui_analyser.platforms.macos_runtime import MacRuntime
from android_ui_analyser.platforms.macos_tools import MacTools, macos_fallback_hint

APP_ID = "com.example.Notes"
PID = 501
WINDOW_ID = 77
WINDOW = (100, 50, 400, 300)  # global points: x, y, width, height
SCALE = 2


def _png(width: int, height: int, shade: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (shade, shade, shade)).save(buffer, format="PNG")
    return buffer.getvalue()


def _element(
    elem_id: str,
    ax_role: str,
    bounds: tuple[float, float, float, float],
    *,
    label: str | None = None,
    role_description: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    x, y, width, height = bounds
    node: dict[str, Any] = {
        "id": elem_id,
        "ax_role": ax_role,
        "role": ax_role.removeprefix("AX").lower(),
        "label": label,
        "role_description": role_description,
        "bounds": {"x": x, "y": y, "width": width, "height": height},
    }
    node.update(extra)
    return node


class FakeMac:
    """A scripted Mac: answers Peekaboo, sw_vers, open and the pasteboard from memory."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.inputs: dict[int, bytes] = {}
        self.frontmost = APP_ID
        self.scroll_offset = 0.0
        self.field_value = ""
        self.clipboard = ""
        self.snapshots = 0
        self.prompt: dict[str, Any] | None = None
        self.sheet = False
        self.failures: dict[str, dict[str, Any]] = {}
        self.permissions = {"Screen Recording": True, "Accessibility": True}
        self.apps: list[dict[str, Any]] = []
        self.commands: dict[int, str] = {}
        self.frame_overrides: dict[str, Any] = {}
        self.choice = "cancel"
        self.boot = "00000000-0000-4000-8000-000000000001"

    # -- the seam --------------------------------------------------------------------------

    def run(
        self, argv: Sequence[str], *, timeout_s: float, input_bytes: bytes | None = None
    ) -> CommandResult:
        argv = tuple(argv)
        self.calls.append(argv)
        if input_bytes is not None:
            self.inputs[len(self.calls) - 1] = input_bytes
        tool = Path(argv[0]).name
        if tool == "peekaboo":
            return self._peekaboo(argv, argv[1:])
        if tool == "sw_vers":
            return self._ok(argv, b"27.2.1\n")
        if tool == "ps":
            lines = [f"{pid} {command}" for pid, command in self.commands.items()]
            return self._ok(argv, "\n".join(lines).encode())
        if tool == "sysctl":
            assert argv[1:] == ("-n", "kern.bootsessionuuid")
            return self._ok(argv, self.boot.encode() + b"\n")
        if tool == "open":
            return self._ok(argv)
        if tool == "osascript":
            return self._ok(argv, (self.choice + "\n").encode())
        if tool == "pbcopy":
            self.clipboard = (input_bytes or b"").decode()
            return self._ok(argv)
        if tool == "pbpaste":
            return self._ok(argv, self.clipboard.encode())
        raise AssertionError(f"unexpected host tool {argv!r}")

    @staticmethod
    def _ok(argv: tuple[str, ...], stdout: bytes = b"") -> CommandResult:
        return CommandResult(argv=argv, returncode=0, stdout=stdout, stderr=b"")

    def _reply(self, argv: tuple[str, ...], data: dict[str, Any]) -> CommandResult:
        # Peekaboo puts the receipt beside the data.
        data = dict(data)
        receipt = {key: data.pop(key) for key in ("target_receipt",) if key in data}
        return self._ok(argv, json.dumps({"success": True, "data": data, **receipt}).encode())

    def _error(self, argv: tuple[str, ...], error: dict[str, Any]) -> CommandResult:
        return CommandResult(
            argv=argv,
            returncode=1,
            stdout=json.dumps({"success": False, "error": error}).encode(),
            stderr=b"",
        )

    def _peekaboo(self, argv: tuple[str, ...], args: tuple[str, ...]) -> CommandResult:
        if args == ("--version",):
            return self._ok(argv, b"Peekaboo 4.9.10\n")
        assert args[-2:] == ("--no-remote", "--json"), args
        command = " ".join(args[:2])
        if command in self.failures:
            return self._error(argv, self.failures[command])
        if args[0] == "see":
            return self._see(argv, args)
        if command == "dialog list":
            if self.prompt is None:
                return self._error(argv, {"code": "UNKNOWN_ERROR", "message": "No active dialog"})
            return self._reply(argv, {"discovery": {"dialogs": [self.prompt]}})
        if command == "window list":
            sheet = {"window_id": 91, "bounds": {"x": 200, "y": 80, "width": 200, "height": 120}}
            main = {"window_id": WINDOW_ID, "bounds": dict(zip("xy", WINDOW[:2], strict=True))}
            return self._reply(argv, {"windows": [main, sheet]})
        if command == "app list":
            return self._reply(
                argv, {"apps": self.apps or [{"bundle_id": self.frontmost, "is_active": True}]}
            )
        if command in {"app launch", "app quit"}:
            return self._reply(argv, {})
        if args[0] == "permissions":
            entries = [
                {"name": name, "isGranted": granted} for name, granted in self.permissions.items()
            ]
            return self._reply(argv, {"permissions": entries})
        if args[0] == "type":
            self.field_value = args[1]
            return self._reply(argv, {})
        if args[0] == "scroll":
            ticks = int(args[args.index("--amount") + 1])
            direction = args[args.index("--direction") + 1]
            self.scroll_offset += ticks * 20 * (1 if direction == "down" else -1)
            return self._reply(argv, {})
        if args[0] in {"click", "press"}:
            return self._reply(argv, {})
        raise AssertionError(f"unexpected peekaboo call {args!r}")

    def _app_elements(self) -> list[dict[str, Any]]:
        elements = [
            _element("elem_0", "AXWindow", WINDOW, label="Notes"),
            _element(
                "elem_1",
                "AXButton",
                (120, 100, 60, 30),
                label="Continue",
                identifier="continue",
                is_actionable=True,
            ),
            _element(
                "elem_2",
                "AXTextField",
                (120, 150, 200, 24),
                label="Email",
                value=self.field_value or None,
                is_actionable=True,
            ),
            _element(
                "elem_3",
                "AXScrollArea",
                (100, 200, 400, 150),
                label="scroll area",
                role_description="scroll area",
                identifier="_NS:12",
            ),
            _element(
                "elem_4", "AXGroup", (100, 200, 400, 40), label="group", role_description="group"
            ),
            _element(
                "elem_5", "AXStaticText", (110, 220 - self.scroll_offset, 100, 20), label="Row 1"
            ),
            _element(
                "elem_6",
                "AXCheckBox",
                (300, 100, 20, 20),
                label="Bold",
                value="1",
                is_actionable=True,
            ),
            _element("elem_7", "AXRulerMarker", (300, 130, 4, 4), label="12.5"),
        ]
        if self.sheet:
            elements.append(_element("elem_8", "AXSheet", (200, 80, 200, 120), label="save"))
        return elements

    def _see(self, argv: tuple[str, ...], args: tuple[str, ...]) -> CommandResult:
        self.snapshots += 1
        path = Path(args[args.index("--path") + 1])
        if "--window-id" in args and args[args.index("--window-id") + 1] != str(WINDOW_ID):
            window = (200, 80, 200, 120)
            elements = [
                _element(
                    "elem_1", "AXButton", (220, 160, 60, 24), label="Delete", is_actionable=True
                )
            ]
            if self.prompt is not None:
                window = (300, 200, 260, 223)
                elements = [
                    _element(
                        "elem_1",
                        "AXStaticText",
                        (320, 300, 200, 20),
                        label=self.prompt["elements"]["staticTexts"][0],
                    ),
                    _element(
                        "elem_2",
                        "AXButton",
                        (315, 378, 112, 30),
                        label="Don’t Allow",
                        is_actionable=True,
                    ),
                    _element(
                        "elem_3", "AXButton", (433, 378, 112, 30), label="Allow", is_actionable=True
                    ),
                ]
        else:
            window = WINDOW
            elements = self._app_elements()
        x, y, width, height = window
        window_id = int(args[args.index("--window-id") + 1]) if "--window-id" in args else WINDOW_ID
        path.write_bytes(_png(width * SCALE, height * SCALE, 200 + int(self.scroll_offset) % 50))
        return self._reply(
            argv,
            {
                "snapshot_id": f"ps1_{self.snapshots}",
                "coordinate_context": {
                    "logical_bounds": [[x, y], [width, height]],
                    "window": {"window_id": window_id},
                },
                "target_receipt": {"pid": PID, "window_id": window_id},
                "ui_elements": elements,
                **self.frame_overrides,
            },
        )

    def argv_of(self, *prefix: str) -> list[tuple[str, ...]]:
        named = [(Path(call[0]).name, *call[1:]) for call in self.calls]
        return [call for call in named if call[: len(prefix)] == prefix]


def _prompt(text: str, owner: str = "com.apple.UserNotificationCenter") -> dict[str, Any]:
    return {
        "owner": {"bundleIdentifier": owner, "processIdentifier": 900},
        "elements": {
            "buttons": [{"title": "Don’t Allow"}, {"title": "Allow"}],
            "staticTexts": [text],
            "resolvedTarget": {"target": {"identity": {"windowID": 4229}}},
        },
    }


def _config(tmp_path: Path, **platform_options: Any) -> Config:
    return Config.model_validate(
        {
            "device": {"platform": "macos"},
            "platforms": {"macos": platform_options},
            "cache": {"dir": str(tmp_path / "cache")},
            "memory": {"enabled": False},
            "lease": {"enabled": False, "registry_dir": str(tmp_path / "leases")},
            "teardown": {"enabled": False},
            "ocr": {"enabled": False},
            "perf": {"prefetch": False, "predictive_prefetch": False, "auto_daemon": False},
        }
    )


@pytest.fixture
def mac(monkeypatch: pytest.MonkeyPatch) -> FakeMac:
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: pytest.fail(f"real process invoked: {a!r}")
    )
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("shutil.which", lambda name: f"/fake/bin/{name}")
    return FakeMac()


def _adapter(tmp_path: Path, mac: FakeMac, **options: Any) -> MacPlatform:
    platform = MacPlatform(_config(tmp_path), runner=mac)
    platform.options = platform.validate_options({"app": APP_ID, **options})
    platform.validate_declared_capabilities()
    return platform


def _runtime(tmp_path: Path, mac: FakeMac, **options: Any) -> MacRuntime:
    runtime = _adapter(tmp_path, mac, **options).connect("mac")
    assert isinstance(runtime, MacRuntime)
    return runtime


def _center(runtime: MacRuntime, text: str) -> tuple[int, int]:
    bounds = runtime.find_text(text, match="exact")
    assert bounds is not None, text
    return (bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2


def test_macos_is_a_built_in_platform(tmp_path: Path, mac: FakeMac) -> None:
    assert "macos" in registry.available_platforms()
    assert isinstance(PlatformFactory(_config(tmp_path)).create(), MacPlatform)


def test_macos_options_are_closed_and_typed(tmp_path: Path) -> None:
    platform = MacPlatform(_config(tmp_path))

    assert dict(platform.validate_options({"app": " TextEdit ", "allow_os_prompts": True})) == {
        "app": "TextEdit",
        "allow_os_prompts": True,
    }
    with pytest.raises(ConfigError, match="does not accept options: url"):
        platform.validate_options({"url": "x"})
    with pytest.raises(ConfigError, match="allow_os_prompts"):
        platform.validate_options({"allow_os_prompts": "yes"})


def _copies(mac: FakeMac) -> None:
    mac.apps = [
        {"name": "Example", "bundle_id": APP_ID, "pid": PID},
        {"name": "Example", "bundle_id": APP_ID, "pid": 900},
        {"name": "Terminal", "bundle_id": "com.apple.Terminal", "pid": 33},
    ]
    mac.commands = {PID: "/Applications/Example", 900: "/tmp/Example --headless=new --profile=/private/x"}


def test_two_copies_of_an_app_are_named_with_the_way_to_pin_one(tmp_path: Path, mac: FakeMac) -> None:
    _copies(mac)
    mac.failures["see --app"] = {"code": "AMBIGUOUS_APP_IDENTIFIER", "message": "Multiple apps match"}
    with pytest.raises(DeviceError) as caught:
        _runtime(tmp_path, mac).dump_hierarchy()
    error = caught.value
    assert error.code == "macos_app_ambiguous"
    assert f"PID:{PID} (Example)" in str(error)
    assert "PID:900 (Example, started by an automation tool)" in str(error)
    # The way out names the copy a person started. Command lines can hold private paths.
    assert f"PID:{PID}" in error.hint and "PID:900" not in error.hint
    assert "/private/x" not in str(error)


def test_a_process_id_pins_one_copy(tmp_path: Path, mac: FakeMac) -> None:
    _copies(mac)
    runtime = _runtime(tmp_path, mac, app=f"pid:{PID}")
    runtime.dump_hierarchy()
    assert mac.argv_of("peekaboo", "see")[0][2:4] == ("--app", f"PID:{PID}")
    # Once the process is gone, its number may belong to an unrelated app.
    mac.frame_overrides["target_receipt"] = {
        "pid": PID, "window_id": WINDOW_ID, "bundle_id": "com.example.other",
    }
    with pytest.raises(DeviceError, match="changed"):
        runtime.dump_hierarchy()
    mac.apps = []
    with pytest.raises(DeviceError) as caught:
        runtime.dump_hierarchy()
    assert caught.value.code == "no_target"


def test_a_process_id_never_reaches_a_terminal(tmp_path: Path, mac: FakeMac) -> None:
    _copies(mac)
    runtime = _runtime(tmp_path, mac)
    for use in (lambda: runtime.attach_app("PID:33"), lambda: runtime.stop_app("PID:33")):
        with pytest.raises(DeviceError) as caught:
            use()
        assert caught.value.code == "app_not_allowed"
    assert not mac.argv_of("peekaboo", "see") and not mac.argv_of("peekaboo", "app", "quit")
    with pytest.raises(ConfigError, match="PID:1234"):
        _adapter(tmp_path, mac, app="PID:abc")


def test_the_attached_target_profile_passes_through_the_engine(
    tmp_path: Path, mac: FakeMac
) -> None:
    report = run_attached_target_conformance(
        _adapter(tmp_path, mac),
        AttachedTargetCase(
            target_id="mac",
            element_text="Continue",
            expected_bounds=(40, 100, 160, 160),
            expected_app_id=APP_ID,
            require_non_identity_geometry=True,
            input_element_text="Email",
            key_name="enter",
            expected_scrollable_bounds=(0, 300, 800, 600),
            unsupported_capability="device.logs",
        ),
    )

    assert report.screenshot_size == (800, 600)
    assert "engine-verified-swipe" in report.checks
    # A tap on a named control presses that element in the background, not a point.
    assert mac.argv_of("peekaboo", "click", "--on", "elem_1")
    assert mac.argv_of("peekaboo", "press")[0][:3] == ("peekaboo", "press", "return")
    typed = mac.argv_of("peekaboo", "type")[0]
    assert typed[:3] == ("peekaboo", "type", "aua conformance")
    assert typed[typed.index("--snapshot") + 1].startswith("ps1_")


def test_the_tree_keeps_named_and_actionable_elements_only(tmp_path: Path, mac: FakeMac) -> None:
    runtime = _runtime(tmp_path, mac)
    tree = macos_tree.normalize(
        runtime.dump_hierarchy(), runtime.window_size(), geometry=runtime.display_geometry()
    )

    texts = [element.text for element in tree.elements]
    assert "Notes" not in texts  # the window itself
    assert "group" not in texts and "12.5" not in texts  # role-name fallbacks and rulers
    scroll = next(element for element in tree.elements if element.type == "ScrollArea")
    assert scroll.text is None and scroll.resource_id is None and scroll.scrollable
    bold = next(element for element in tree.elements if element.text == "Bold")
    assert bold.checkable and bold.checked


def test_a_swipe_up_scrolls_the_content_down(tmp_path: Path, mac: FakeMac) -> None:
    runtime = _runtime(tmp_path, mac)
    runtime.dump_hierarchy()

    runtime.swipe(400, 560, 400, 360)

    scroll = mac.argv_of("peekaboo", "scroll")[0]
    assert scroll[scroll.index("--direction") + 1] == "down"
    assert scroll[scroll.index("--amount") + 1] == "1"
    assert scroll[scroll.index("--on") + 1] == "elem_3"


@pytest.mark.parametrize("with_until", [False, True])
def test_verified_action_uses_the_named_item_and_returns_the_sheet_once(
    tmp_path: Path,
    mac: FakeMac,
    monkeypatch: pytest.MonkeyPatch,
    with_until: bool,
) -> None:
    from android_ui_analyser.mcp_server import _dispatch, _fold_action_until

    monkeypatch.setattr("android_ui_analyser.leases.resolve_owner", lambda *_: "mac-test")
    original = mac._app_elements
    inner = _element(
        "elem_77",
        "AXButton",
        (140, 104, 20, 20),
        label="Other",
        is_actionable=True,
    )
    monkeypatch.setattr(mac, "_app_elements", lambda: [*original(), inner])
    dispatch = mac._peekaboo

    def show_sheet(argv: tuple[str, ...], args: tuple[str, ...]) -> CommandResult:
        if args[0] == "click":
            mac.sheet = not mac.sheet
        return dispatch(argv, args)

    monkeypatch.setattr(mac, "_peekaboo", show_sheet)
    engine = Engine(_config(tmp_path, app=APP_ID), platform=_adapter(tmp_path, mac))
    try:
        first = engine.analyze(source="hierarchy", with_image=False)
        assert mac.snapshots == 1
        button = next(item for item in first.elements if item.text == "Continue")
        for label, size in (("Delete", (400, 240)), ("Continue", (800, 600))):
            mac.calls.clear()
            name = "tap_and_analyze"
            args = {"id": button.handle, "with_image": False}
            if with_until:
                args["until"] = f"text:{label}"
            result = _fold_action_until(engine, name, args, _dispatch(engine, name, args))
            assert result["ok"]
            if with_until:
                assert result["await_outcome"] == "satisfied"
            observation = result["observation"]
            assert tuple(observation["screen"][k] for k in ("width", "height")) == size
            assert any(row.get("text") == label for row in observation["elements"])
            (click,) = mac.argv_of("peekaboo", "click")
            assert click[2:4] == ("--on", "elem_1")
            assert "--snapshot" in click
            # One live resolution and the arrival reads. No speculative frame polling.
            assert len(mac.argv_of("peekaboo", "see")) <= 5
            assert len(mac.calls) <= 11
            assert engine._last_analyze_result is not None
            button = next(el for el in engine._last_analyze_result.elements if el.text == label)
            assert button.window == ("sheet" if label == "Delete" else "app")
    finally:
        engine.close()


@pytest.mark.parametrize(
    "problem", ["disabled", "renamed", "moved", "gone", "duplicate", "missing-id"]
)
def test_named_taps_never_fall_back_to_coordinates(
    tmp_path: Path,
    mac: FakeMac,
    problem: str,
) -> None:
    runtime = _runtime(tmp_path, mac)
    raw = runtime.dump_hierarchy()
    tree = macos_tree.normalize(raw, runtime.window_size(), geometry=runtime.display_geometry())
    button = next(item for item in tree.elements if item.text == "Continue")
    current = runtime._current()
    node = next(n for n in current.elements if n.get("id") == "elem_1")
    if problem == "disabled":
        node["is_enabled"] = False
    elif problem == "renamed":
        node["label"] = "Discard"
    elif problem == "moved":
        node["bounds"]["x"] += 1
    elif problem == "gone":
        current.elements.remove(node)
    elif problem == "duplicate":
        current.elements.append(dict(node, id="elem_78"))
    else:
        node.pop("id")
    with pytest.raises(UsageError) as failure:
        runtime.click_element(button, *button.center)
    assert failure.value.code == "unsafe_action_target"
    assert not mac.argv_of("peekaboo", "click")


def test_external_sheet_replaces_the_whole_frame_without_a_second_capture(
    tmp_path: Path,
    mac: FakeMac,
) -> None:
    engine = Engine(_config(tmp_path, app=APP_ID), platform=_adapter(tmp_path, mac))
    try:
        for showing, expected, reads in [
            (False, (800, 600), 1),
            (True, (400, 240), 2),
            (False, (800, 600), 1),
        ]:
            mac.sheet = showing
            before = mac.snapshots
            frame = engine.analyze(source="hierarchy", with_image=False, no_cache=True)
            assert (frame.screen.width, frame.screen.height) == expected
            assert ("Delete" in [el.text for el in frame.elements]) is showing
            assert mac.snapshots - before == reads
    finally:
        engine.close()


@pytest.mark.parametrize("app", [None, "frontmost", "menubar", "--unsafe"])
def test_unbound_mac_never_follows_the_frontmost_app(
    tmp_path: Path,
    mac: FakeMac,
    app: str | None,
) -> None:
    runtime = _runtime(tmp_path, mac, app=app)
    with pytest.raises(DeviceError) as error:
        runtime.dump_hierarchy()
    assert error.value.code == "no_target"
    assert not mac.calls


@pytest.mark.parametrize("leasing", [False, True])
def test_session_start_pins_existing_app_without_activating_it(
    tmp_path: Path,
    mac: FakeMac,
    monkeypatch: pytest.MonkeyPatch,
    leasing: bool,
) -> None:
    from android_ui_analyser import host

    monkeypatch.setattr(host, "measure", lambda: host.HostSnapshot(16, 8, "/", 120, 45))
    monkeypatch.setattr("android_ui_analyser.leases._proc_started", lambda pid: "test-start")
    monkeypatch.setattr("android_ui_analyser.leases.resolve_owner", lambda *_: "mac-test")
    config = _config(tmp_path)
    config.lease.enabled = leasing
    engine = Engine(config, platform=_adapter(tmp_path, mac, app=None))
    try:
        result = engine.session_start(
            goal="Find Continue",
            package=APP_ID,
            launch_app=False,
            provision_target=False,
        )
        assert result["attached"] is True and not result.get("launch_deferred")
        assert result["package"] == APP_ID
        assert mac.argv_of("peekaboo", "see", "--app", APP_ID)
        assert not mac.argv_of("peekaboo", "app")
    finally:
        engine.close()


@pytest.mark.parametrize("number", [0, 2])
def test_missing_or_ambiguous_sheet_never_exposes_parent_controls(
    tmp_path: Path,
    mac: FakeMac,
    monkeypatch: pytest.MonkeyPatch,
    number: int,
) -> None:
    mac.sheet = True
    dispatch = mac._peekaboo

    def windows(argv: tuple[str, ...], args: tuple[str, ...]) -> CommandResult:
        if args[:2] == ("window", "list"):
            bounds = {"x": 200, "y": 80, "width": 200, "height": 120}
            return mac._reply(
                argv, {"windows": [{"window_id": 91 + i, "bounds": bounds} for i in range(number)]}
            )
        return dispatch(argv, args)

    monkeypatch.setattr(mac, "_peekaboo", windows)
    runtime = _runtime(tmp_path, mac)
    with pytest.raises(DeviceError) as error:
        runtime.click(90, 120)
    assert error.value.code == "macos_frame_changed"
    assert not mac.argv_of("peekaboo", "click")


def test_confirmation_reuse_is_one_shot_and_never_escapes_its_call(
    tmp_path: Path,
    mac: FakeMac,
) -> None:
    runtime = _runtime(tmp_path, mac)
    runtime.dump_hierarchy()
    with runtime.confirmed_observation():
        runtime.begin_observation()
        runtime.dump_hierarchy()
        assert mac.snapshots == 1
        mac.sheet = True
        assert runtime.begin_observation() == (400, 240)
        assert "Delete" in runtime.dump_hierarchy()
    with runtime.confirmed_observation():
        pass
    mac.sheet = False
    assert runtime.begin_observation() == (800, 600)
    assert "Continue" in runtime.dump_hierarchy()
    assert mac.snapshots == 4


def test_agent_hosts_and_terminals_are_never_driven(tmp_path: Path, mac: FakeMac) -> None:
    mac.frontmost = "com.cmuxterm.app"
    runtime = _adapter(tmp_path, mac).connect("mac")
    runtime._app = mac.frontmost  # type: ignore[attr-defined]

    with pytest.raises(DeviceError) as observed:
        runtime.dump_hierarchy()
    assert observed.value.code == "app_not_allowed"
    with pytest.raises(DeviceError):
        runtime.launch_app("com.anthropic.claudefordesktop")
    assert not mac.argv_of("peekaboo", "app", "launch")


def test_a_permission_prompt_is_observed_instead_of_the_app(tmp_path: Path, mac: FakeMac) -> None:
    mac.prompt = _prompt("“Notes” would like to access your contacts.")
    runtime = _runtime(tmp_path, mac)

    envelope = json.loads(runtime.dump_hierarchy())

    assert envelope["system"] is True
    assert envelope["app_id"] == "com.apple.UserNotificationCenter"
    assert mac.argv_of("peekaboo", "see", "--window-id", "4229")


def test_declining_a_prompt_needs_no_opt_in_but_allowing_does(tmp_path: Path, mac: FakeMac) -> None:
    mac.prompt = _prompt("“Notes” would like to access your contacts.")
    runtime = _runtime(tmp_path, mac)
    runtime.dump_hierarchy()

    with pytest.raises(DeviceError) as refused:
        runtime.click(*_center(runtime, "Allow"))
    assert refused.value.code == "os_prompt_needs_user"

    runtime.click(*_center(runtime, "Don’t Allow"))
    assert len(mac.argv_of("peekaboo", "click")) == 1


def test_allow_os_prompts_lets_agents_press_allow(tmp_path: Path, mac: FakeMac) -> None:
    mac.prompt = _prompt("“Notes” would like to access your contacts.")
    runtime = _runtime(tmp_path, mac, allow_os_prompts=True)
    runtime.dump_hierarchy()

    runtime.click(*_center(runtime, "Allow"))

    assert mac.argv_of("peekaboo", "click", "--on", "elem_3")


def test_a_prompt_about_a_terminal_or_agent_app_is_left_to_the_user(
    tmp_path: Path, mac: FakeMac
) -> None:
    mac.prompt = _prompt("“Terminal” wants access to control “System Events”.")
    runtime = _runtime(tmp_path, mac, allow_os_prompts=True)
    runtime.dump_hierarchy()

    with pytest.raises(DeviceError) as refused:
        runtime.click(*_center(runtime, "Allow"))
    assert refused.value.code == "os_prompt_needs_user"
    assert not mac.argv_of("peekaboo", "click")


def test_agents_never_type_into_a_password_prompt(tmp_path: Path, mac: FakeMac) -> None:
    mac.prompt = _prompt("Notes wants to make changes.", owner="com.apple.SecurityAgent")
    runtime = _runtime(tmp_path, mac, allow_os_prompts=True)
    runtime.dump_hierarchy()

    with pytest.raises(DeviceError) as refused:
        runtime.send_text("hunter2")
    assert refused.value.code == "os_password_refused"
    assert not mac.argv_of("peekaboo", "type")
    assert runtime.screenshot().pil().getbbox() is None
    with pytest.raises(DeviceError) as refused:
        runtime.click(*_center(runtime, "Allow"))
    assert refused.value.code == "os_password_refused"
    assert not mac.argv_of("peekaboo", "click")


@pytest.mark.parametrize("focus_only", [False, True])
def test_secure_fields_are_masked_in_pixels_tree_and_input(
    tmp_path: Path, mac: FakeMac, focus_only: bool
) -> None:
    node = _element(
        "sensitive-id",
        "AXTextField",
        (140, 104, 20, 20),
        label="private-label",
        value="private-value",
        description="private-description",
        is_actionable=True,
        is_focused=True,
    )
    if focus_only:
        mac.frame_overrides["focused_element"] = {"id": node["id"], "subrole": "AXSecureTextField"}
    else:
        node["ax_subrole"] = "AXSecureTextField"
    mac.frame_overrides["ui_elements"] = [node]
    runtime = _runtime(tmp_path, mac)
    tree = runtime.dump_hierarchy()
    assert "private-" not in tree and "sensitive-id" not in tree
    assert "Secure field" in tree
    pixels = runtime.screenshot().pil()
    assert pixels.getpixel((90, 120)) == (0, 0, 0)
    assert pixels.getpixel((50, 50)) != (0, 0, 0)
    with pytest.raises(UsageError):
        runtime.click(90, 120)
    for action in (
        lambda: runtime.send_text("private-input"),
        runtime.paste,
        lambda: runtime.press("enter"),
    ):
        with pytest.raises(DeviceError) as refused:
            action()
        assert refused.value.code == "os_password_refused"
    assert not any(mac.argv_of("peekaboo", op) for op in ("type", "press", "click"))


def test_unlocated_secure_field_hides_the_entire_image(tmp_path: Path, mac: FakeMac) -> None:
    mac.frame_overrides["ui_elements"] = [{"is_password": True, "value": "private-value"}]
    runtime = _runtime(tmp_path, mac)
    assert "private-value" not in runtime.dump_hierarchy()
    assert runtime.screenshot().pil().getbbox() is None


@pytest.mark.parametrize(
    "override",
    [
        {"snapshot_id": ""},
        {"mutation_targeting_available": False},
        {"snapshot_reusable": False},
        {"semantic_scope": "application_partial"},
    ],
)
def test_partial_or_unbound_observation_is_read_only(
    tmp_path: Path, mac: FakeMac, override: dict[str, Any]
) -> None:
    mac.frame_overrides = override
    runtime = _runtime(tmp_path, mac)
    assert "Continue" in runtime.dump_hierarchy()
    with pytest.raises(DeviceError) as exc:
        runtime.click(50, 110)
    assert exc.value.code == "unsafe_action_target"
    assert not mac.argv_of("peekaboo", "click")


@pytest.mark.parametrize(
    ("receipt", "code"),
    [
        ({"window_id": 45}, "macos_frame_changed"),
        ({"bundle_id": "com.apple.Terminal"}, "app_not_allowed"),
        ({"bundle_identifier": "com.example.Other"}, "macos_frame_changed"),
    ],
)
def test_wrong_window_receipts_invalidate_previous_frame(
    tmp_path: Path, mac: FakeMac, receipt: dict[str, Any], code: str
) -> None:
    runtime = _runtime(tmp_path, mac)
    runtime.dump_hierarchy()
    mac.frame_overrides["target_receipt"] = receipt
    with pytest.raises(DeviceError) as exc:
        runtime.dump_hierarchy()
    assert exc.value.code == code
    with pytest.raises(DeviceError):
        runtime.click(50, 110)
    assert not mac.argv_of("peekaboo", "click")


@pytest.mark.parametrize(
    ("failure", "count", "code"),
    [
        ("WINDOW_CHANGED", 2, "macos_frame_changed"),
        ("PERMISSION_DENIED", 1, "macos_access_required"),
        ("OTHER_ERROR", 1, "peekaboo_failed"),
    ],
)
def test_only_a_changing_frame_is_retried(
    tmp_path: Path, mac: FakeMac, failure: str, count: int, code: str
) -> None:
    mac.failures["see --app"] = {"code": failure}
    runtime = _runtime(tmp_path, mac)
    with pytest.raises(DeviceError) as exc:
        runtime.dump_hierarchy()
    assert exc.value.code == code
    assert len(mac.argv_of("peekaboo", "see")) == count
    assert not mac.argv_of("open")


@pytest.mark.parametrize("reply", [b"", b"{}", b'{"success":true}', b'{"error":{}}', None])
def test_lost_input_receipt_consumes_snapshot_without_replay(
    tmp_path: Path, mac: FakeMac, monkeypatch: pytest.MonkeyPatch, reply: bytes | None
) -> None:
    send = mac._peekaboo

    def interrupt(argv: tuple[str, ...], args: tuple[str, ...]) -> CommandResult:
        if args[0] == "click":
            if reply is None:
                raise DeviceError("timed out", code="ios_tool_timeout")
            return mac._ok(argv, reply)
        return send(argv, args)

    monkeypatch.setattr(mac, "_peekaboo", interrupt)
    runtime = _runtime(tmp_path, mac)
    runtime.dump_hierarchy()
    with pytest.raises(InterruptedInputError) as exc:
        runtime.click(*_center(runtime, "Continue"))
    assert exc.value.retry_safe is False
    previous = mac.snapshots
    runtime.screenshot()
    assert mac.snapshots == previous + 1
    assert len(mac.argv_of("peekaboo", "click")) == 1


def test_an_open_sheet_is_observed_as_its_own_window(tmp_path: Path, mac: FakeMac) -> None:
    mac.sheet = True
    runtime = _runtime(tmp_path, mac)

    envelope = json.loads(runtime.dump_hierarchy())

    assert [element["label"] for element in envelope["elements"]] == ["Delete"]
    assert runtime.window_size() == (400, 240)
    assert mac.argv_of("peekaboo", "see", "--window-id", "91")


def test_a_failed_postcheck_is_never_permission_to_press_twice(mac: FakeMac) -> None:
    mac.failures["click --on"] = {
        "code": "INTERACTION_FAILED",
        "message": "Snapshot is stale",
        "mutation_dispatched": True,
    }
    tools = MacTools(mac)

    with pytest.raises(InterruptedInputError) as unknown:
        tools.peekaboo("click", "--on", "elem_1")
    assert unknown.value.retry_safe is False
    assert len(mac.argv_of("peekaboo", "click")) == 1

    mac.failures["click --on"]["mutation_dispatched"] = False
    with pytest.raises(DeviceError, match="Snapshot is stale"):
        tools.peekaboo("click", "--on", "elem_1")


def test_doctor_points_at_the_missing_permission(tmp_path: Path, mac: FakeMac) -> None:
    mac.permissions["Accessibility"] = False

    checks = _adapter(tmp_path, mac).doctor_checks()

    assert checks["peekaboo"]["ok"]
    assert checks["screen_recording"]["ok"]
    assert not checks["accessibility"]["ok"]
    assert "Privacy_Accessibility" in checks["accessibility"]["hint"]


def test_find_text_reads_the_same_elements_as_analyze() -> None:
    raw = macos_tree.envelope(
        [_element("elem_1", "AXButton", (120, 100, 60, 30), label="Continue", is_actionable=True)],
        app_id=APP_ID,
        window=WINDOW,
    )
    geometry = DisplayGeometry.scaled(
        native_size=(400, 300), canonical_size=(800, 600), offset=(-200, -100)
    )

    assert macos_tree.find_bounds(raw, (800, 600), geometry=geometry, query="Cont") == (
        40,
        100,
        160,
        160,
    )
    assert macos_tree.find_bounds(raw, (800, 600), geometry=geometry, query="Missing") is None


def test_web_errors_suggest_the_mac_only_when_peekaboo_is_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr("shutil.which", lambda name: "/fake/bin/peekaboo")
    assert "--platform macos" in macos_fallback_hint()

    monkeypatch.setattr("android_ui_analyser.platforms.macos_tools._installed_helper", lambda: None)
    assert macos_fallback_hint() == ""


def test_doctor_fix_opens_the_settings_pane_of_a_missing_permission(
    tmp_path: Path, mac: FakeMac
) -> None:
    mac.permissions["Screen Recording"] = False
    mac.choice = "Screen Recording"

    report = _adapter(tmp_path, mac).doctor_fix()

    assert [item["steps"][0]["ok"] for item in report["fixed"]] == [True]
    assert mac.argv_of(
        "open", "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
    )
    assert "Accessibility is already granted" in report["skipped"]
    assert report["access"]["ok"] is False
    assert report["access"]["status"] == "settings_opened"


def test_approval_is_local_explicit_and_never_grants_access(tmp_path: Path, mac: FakeMac) -> None:
    mac.permissions = {"Screen Recording": False, "Accessibility": False}
    service = _adapter(tmp_path, mac).capability("desktop_access")
    assert service.check()["status"] == "missing"
    assert not mac.argv_of("osascript")
    mac.choice = "Accessibility"
    result = service.check(request=True)
    assert result["status"] == "settings_opened" and not result["ok"]
    assert result["pane"] == "accessibility"
    assert mac.argv_of("osascript") == [("osascript", "-", "Accessibility", "Screen Recording")]
    assert mac.argv_of("open") == [
        ("open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility")
    ]
    assert b'default button "Cancel"' in next(iter(mac.inputs.values()))
    assert service.check()["status"] == "missing"
    mac.permissions = {"Screen Recording": True, "Accessibility": True}
    assert service.check(request=True)["status"] == "ready"
    assert len(mac.argv_of("osascript")) == 1
    assert not mac.argv_of("peekaboo", "permissions", "request")
    assert not mac.argv_of("peekaboo", "see")


@pytest.mark.parametrize(
    ("choice", "expected"),
    [
        ("cancel", "cancelled"),
        ("timeout", "timed_out"),
        ("Screen Recording", "setup_unavailable"),
        ("open https://example.invalid", "setup_unavailable"),
    ],
)
def test_setup_ignores_every_reply_except_a_missing_permission(
    tmp_path: Path,
    mac: FakeMac,
    choice: str,
    expected: str,
) -> None:
    mac.permissions["Accessibility"] = False
    mac.choice = choice
    result = _adapter(tmp_path, mac).doctor_fix()
    assert not result["fixed"] and not result["access"]["ok"]
    assert result["access"]["status"] == expected
    assert mac.argv_of("osascript") == [("osascript", "-", "Accessibility")]
    assert not mac.argv_of("open")


@pytest.mark.parametrize(
    "broken",
    [
        {},
        {"Accessibility": True},
        {"Accessibility": "false", "Screen Recording": True},
        {"Accessibility": True, "Screen Recording": True, "Screen & System Audio Recording": False},
    ],
)
def test_unverified_permissions_are_never_assumed_or_prompted(
    tmp_path: Path, mac: FakeMac, broken: dict[str, Any]
) -> None:
    mac.permissions = broken
    adapter = _adapter(tmp_path, mac)
    assert not all(check["ok"] for check in adapter.doctor_checks().values())
    report = adapter.doctor_fix()
    assert report["access"]["status"] == "unknown"
    assert "unknown" in report["access"]["permissions"].values()
    assert not mac.argv_of("osascript") and not mac.argv_of("open")


@pytest.mark.parametrize("env", ["AUA_MCP_PUBLIC_URL", "AUA_REMOTE_WORKSPACE"])
def test_remote_servers_cannot_even_check_host_access(
    tmp_path: Path, mac: FakeMac, monkeypatch: pytest.MonkeyPatch, env: str
) -> None:
    adapter = _adapter(tmp_path, mac)
    monkeypatch.setenv(env, "remote")
    for action in (
        adapter.doctor_checks,
        adapter.doctor_fix,
        adapter.connect,
        adapter.list_targets,
    ):
        with pytest.raises(UsageError) as exc:
            action()
        assert exc.value.code == "desktop_local_only"
    assert not mac.calls
