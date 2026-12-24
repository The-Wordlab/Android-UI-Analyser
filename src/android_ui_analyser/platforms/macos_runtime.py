"""Semantic runtime for the Mac: one app window at a time.

AuA reads the window, presses controls and runs menu commands itself through Accessibility.
Peekaboo delivers typed text, raw keys, scrolling and coordinate clicks, and stands in where
the direct bridge is missing. Both act in the background, so the user's cursor and front app
are left alone.
"""

from __future__ import annotations

import contextlib
import io
import logging
import math
import os
import re
import tempfile
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .. import read_budget
from ..errors import DeviceError, InterruptedInputError, UsageError
from ..providers.base import ScreenImage
from ..schema import AppContext, Bounds, Element, MatchMode
from . import macos_tree
from .geometry import DisplayGeometry
from .ios_tools import png_size
from .macos_apps import App, Apps, settings_pane
from .macos_ax import MacAccessError
from .macos_host import MacHost, matches, until
from .macos_menu import MenuBar, MenuItem, command_name, consequential
from .macos_panel import FilePanel
from .macos_reader import WindowRead, WindowReader
from .macos_save import SavePanel
from .macos_tools import MacTools, process_id
from .runtime import Opened, TargetRuntime

logger = logging.getLogger(__name__)

_CANNOT_COMPLETE, _INVALID_ELEMENT = -25204, -25202
FINDER = "com.apple.finder"
_EDITING_KEYS = frozenset({"cmd+a", "cmd+c", "cmd+v", "cmd+x", "cmd+z"})
# Without a scheme, only these look like a web address and not like a file or an app.
_WEB_ADDRESS = re.compile(
    r"(localhost|\d{1,3}(\.\d{1,3}){3}|([\w-]+\.)+(com|org|net|edu|gov|io|ai|dev|app|co|me|tv|info|"
    r"ir|uk|de|fr|es|it|nl|eu|us|ca|jp|cn|br|in|ru|tr|ae|se|no|ch|at|be|au|nz))(:\d+)?([/?#]\S*)?", re.IGNORECASE,
)

# Agents never drive these: an agent host or a terminal would let one agent approve another's
# permissions or run shell commands through the UI.
DENIED_APPS = frozenset(
    {
        "com.anthropic.claudefordesktop",
        "com.openai.codex",
        "com.openai.chat",
        "com.apple.terminal",
        "com.googlecode.iterm2",
        "com.mitchellh.ghostty",
        "com.cmuxterm.app",
        "dev.warp.warp-stable",
        "com.apple.osascript",
        "com.apple.systempreferences",
    }
)
# A prompt naming one of these would grant an agent host or a terminal more access.
DENIED_APP_NAMES = ("claude", "codex", "chatgpt", "terminal", "iterm", "ghostty", "cmux", "warp")
# Owners of macOS permission and authentication prompts.
PROMPT_OWNERS = frozenset(
    {
        "com.apple.usernotificationcenter",
        "com.apple.securityagent",
        "com.apple.localauthentication.uiagent",
        "com.apple.coreservices.uiagent",
    }
)
# Prompts that ask for a password: agents never type into them.
PASSWORD_PROMPT_OWNERS = frozenset(
    {"com.apple.securityagent", "com.apple.localauthentication.uiagent"}
)
# Pressing these never grants anything, so they need no opt-in.
DECLINE_BUTTONS = frozenset(
    {"don't allow", "deny", "cancel", "not now", "close", "later", "ignore", "decline"}
)

KEYS: dict[str, str] = {
    "enter": "return",
    "return": "return",
    "search": "return",
    "done": "return",
    "go": "return",
    "send": "return",
    "next": "tab",
    "escape": "escape",
    "esc": "escape",
    "back": "escape",
    "delete": "delete",
    "del": "delete",
    "backspace": "delete",
    "forward_delete": "forwarddelete",
    "tab": "tab",
    "space": "space",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "home": "home",
    "end": "end",
    "pageup": "pageup",
    "page_up": "pageup",
    "pagedown": "pagedown",
    "page_down": "pagedown",
}


def key_chord(name: str) -> str:
    key = name.strip().casefold()
    return KEYS.get(key, key)


def _bundle(value: str | None) -> str:
    return (value or "").strip().casefold()


def _denied(app: str) -> bool:
    value = _bundle(app)
    name = value.rsplit("/", 1)[-1].removesuffix(".app")
    return value in DENIED_APPS or name in (
        *DENIED_APP_NAMES,
        "iterm2",
        "osascript",
        "system settings",
        "system preferences",
    )


def _protect_image(
    png: bytes,
    nodes: Sequence[dict[str, Any]],
    geometry: DisplayGeometry,
    *,
    authentication: bool,
) -> bytes:
    protected = [node for node in nodes if macos_tree.is_secure(node)]
    if not protected and not authentication:
        return png
    from PIL import Image, ImageDraw

    # Do this before the screenshot reaches OCR, evidence, recordings or agent output.
    # A missing secure rectangle or an authentication prompt hides the entire frame.
    rects = [macos_tree.native_rect(node) for node in protected]
    with Image.open(io.BytesIO(png)) as source:
        image = source.convert("RGB")
    if authentication or None in rects:
        image = Image.new("RGB", image.size)
    else:
        draw = ImageDraw.Draw(image)
        for rect in rects:
            if rect is not None:
                left, top, right, bottom = geometry.bounds_to_canonical(rect)
                if right <= 0 or bottom <= 0 or left >= image.width or top >= image.height:
                    image = Image.new("RGB", image.size)
                    break
                draw.rectangle((left - 2, top - 2, right + 2, bottom + 2), fill="black")
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def _button_name(label: str | None) -> str:
    return (label or "").replace("’", "'").strip().casefold()


@dataclass(frozen=True)
class _Prompt:
    window_id: int
    owner: str


@dataclass(frozen=True)
class _Observation:
    snapshot_id: str
    pid: int | None
    window_id: int | None
    app_id: str | None
    window: tuple[float, float, float, float]
    elements: list[dict[str, Any]]
    png: bytes
    geometry: DisplayGeometry
    prompt: _Prompt | None
    sheet: bool
    # Set when AuA read the window itself: the live elements, and pixels only on request.
    direct: WindowRead | None = None


class MacRuntime(TargetRuntime):
    """The logged-in Mac session; the observed app is chosen per call."""

    def __init__(
        self,
        tools: MacTools,
        target_id: str,
        *,
        app: str | None = None,
        allow_os_prompts: bool = False,
        destructive_labels: Sequence[str] = (),
    ) -> None:
        self.target_id = target_id
        self._tools = tools
        self._app = app
        self._allow_os_prompts = allow_os_prompts
        self._destructive_labels = tuple(destructive_labels)
        self._last: _Observation | None = None
        self._fresh = False
        self._pending_tree: _Observation | None = None
        self._confirmed: _Observation | None = None
        self._direct: MacHost | bool | None = None
        self._directory: Apps | None = None
        self._window: Any = None  # One pinned window of the app, or the app's own choice.
        self._follow = False  # An action just ran, so a new main window is its result.

    # -- direct access ----------------------------------------------------------------------

    def _host(self) -> MacHost:
        """Direct access to this Mac. Raises with the way to enable it."""
        if not isinstance(self._direct, MacHost):
            self._direct = MacHost()
        return self._direct

    def _maybe_host(self) -> MacHost | None:
        if self._direct is None:
            try:
                return self._host()
            except DeviceError:
                self._direct = False
        return self._direct if isinstance(self._direct, MacHost) else None

    def _apps(self) -> Apps:
        if self._directory is None:
            self._directory = Apps(self._host())
        return self._directory

    def _pid(self, app: str) -> int:
        """The one process that ``app`` names, or an error that lists the candidates."""
        host = self._maybe_host()
        pid = process_id(app)
        if host is None:
            return int(self._tools.process(app)["pid"])
        if pid is not None:
            if not host.bundle_id(pid):
                raise DeviceError(
                    f"no running Mac app matches {app}", code="no_target",
                    hint="Start the app first. A process id changes each time an app starts.",
                )
            return pid
        name = _bundle(app)
        running = self._apps().running()
        found = [item for item in running if item.bundle_id.casefold() == name] or [
            item for item in running if item.name.casefold() == name
        ]
        pids = [pid for item in found for pid in item.pids]
        if len(pids) == 1:
            return pids[0]
        # Tells a person's own copy from an automated one, or says that none is running.
        return int(self._tools.process(app)["pid"])

    # -- observation ------------------------------------------------------------------------

    def read_deadline(
        self, budget: read_budget.ReadBudget
    ) -> contextlib.AbstractContextManager[None]:
        return read_budget.activate(budget)

    def _target_app(self) -> str:
        app = self._app
        if not app or _bundle(app) in {"frontmost", "menubar"} or app.startswith("-"):
            raise DeviceError(
                "Name the Mac app to observe.",
                code="no_target",
                hint="Set platforms.macos.app or pass package with launch_app=false in session_start.",
            )
        self._app_id(app)
        return app

    def _app_id(self, app: str) -> str:
        """The bundle id or name behind ``app``, refusing agent hosts and terminals."""
        pid = process_id(app)
        names = [app]
        if pid is not None and (host := self._maybe_host()) is not None:
            names = [host.bundle_id(self._pid(app))]
        elif pid is not None:
            found = self._tools.process(app)
            names = [str(found.get(key) or "") for key in ("bundle_id", "name")]
        if any(_denied(name) for name in names):
            raise DeviceError(
                f"AuA does not drive {app}",
                code="app_not_allowed",
                hint="Agents never drive terminals or agent apps. Launch or name the app under "
                "test (`aua app launch <bundle-id>`, or platforms.macos.app).",
            )
        return names[0] or names[-1]

    def _prompt(self) -> _Prompt | None:
        try:
            data = self._tools.peekaboo("dialog", "list", timeout_s=10.0)
        except DeviceError as exc:
            if exc.code != "peekaboo_failed":
                raise
            return None
        for dialog in (data.get("discovery") or {}).get("dialogs") or []:
            owner = dialog.get("owner") or {}
            bundle_id = str(owner.get("bundleIdentifier") or "")
            elements = dialog.get("elements") or {}
            if _bundle(bundle_id) not in PROMPT_OWNERS or not elements.get("buttons"):
                continue
            identity = ((elements.get("resolvedTarget") or {}).get("target") or {}).get(
                "identity"
            ) or {}
            window_id = identity.get("windowID")
            if isinstance(window_id, int):
                return _Prompt(window_id=window_id, owner=bundle_id)
        return None

    def _see(self, target: tuple[str, ...], path: Path) -> dict[str, Any]:
        args = (
            "see",
            *target,
            "--fresh",
            "--timeout",
            "5000",
            "--capture-engine",
            "classic",
            "--path",
            str(path),
        )
        try:
            return self._tools.peekaboo(*args, timeout_s=6.0)
        except DeviceError as exc:
            if exc.code != "macos_frame_changed":
                raise
            # Only the read can be retried, and only for a discarded mid-change frame.
            path.unlink(missing_ok=True)
            return self._tools.peekaboo(*args, timeout_s=6.0)

    def _sheet_window(self, app: str, data: dict[str, Any]) -> int | None:
        """The window of a sheet open on the observed window: pictures leave sheets out."""

        sheets = [
            node
            for node in data.get("ui_elements") or []
            if isinstance(node, dict) and node.get("ax_role") == "AXSheet"
        ]
        if not sheets:
            return None
        rect = macos_tree.native_rect(sheets[0]) if len(sheets) == 1 else None
        if rect is None:
            raise DeviceError("Cannot identify one Mac sheet.", code="macos_frame_changed")
        windows = self._tools.peekaboo("window", "list", "--app", app, timeout_s=10.0).get(
            "windows"
        )
        matches = set()
        for window in windows or []:
            if not isinstance(window, dict):
                continue
            edges = macos_tree.native_rect(window)
            window_id = window.get("window_id")
            if (
                edges
                and type(window_id) is int
                and all(abs(a - b) <= 4 for a, b in zip(edges, rect, strict=True))
            ):
                matches.add(window_id)
        if len(matches) != 1:
            raise DeviceError("The Mac sheet is missing or ambiguous.", code="macos_frame_changed")
        return matches.pop()

    def _observe(self) -> _Observation:
        # A failed refresh must never leave the previous window eligible for input.
        self._acted()
        app = self._target_app()
        host = self._maybe_host()
        if host is None or self._prompt_showing(host):
            return self._observe_peekaboo()
        with host.pool():
            read = self._read(host, app)
        x, y, width, height = read.rect
        size = max(1, round(width)), max(1, round(height))
        nodes = macos_tree.name_rows([macos_tree.public_node(node) for node in read.nodes])
        self._last = _Observation(
            snapshot_id="", pid=read.pid, window_id=read.window_id, app_id=app,
            window=read.rect, elements=nodes, png=b"",
            geometry=DisplayGeometry.scaled(
                native_size=(width, height), canonical_size=size,
                offset=(-x * size[0] / width, -y * size[1] / height),
            ),
            prompt=None, sheet=read.sheet, direct=read,
        )
        self._fresh = True
        return self._last

    def _read(self, host: MacHost, app: str) -> WindowRead:
        reader, pid = WindowReader(host), self._pid(app)
        if self._window is not None:
            alive = host.owner(self._window) == pid and host.get(self._window, "AXRole") == "AXWindow"
            main = host.get(host.application(pid), "AXMainWindow") if self._follow else None
            if alive and (main is None or host.same(main, self._window)):
                self._follow = False
                return reader.read(pid, self._window)
            # That window has closed, or AuA's own command brought up another one.
            self._window = None
        self._follow = False
        return reader.read(pid)

    @staticmethod
    def _prompt_showing(host: MacHost) -> bool:
        """Whether macOS itself is asking something. Peekaboo then reads that prompt."""
        owners = {window.pid for window in host.screen_windows() if min(window.rect[2:]) > 40}
        return any(_bundle(host.bundle_id(pid)) in PROMPT_OWNERS for pid in owners)

    def _picture(self, observed: _Observation) -> bytes:
        """Pixels for a direct read, masked by the same elements, if the window has not moved."""
        read, host = observed.direct, self._maybe_host()
        if read is None or host is None or read.window_id is None:
            return b""
        # A separate, bounded process: the window server's own call from inside this one
        # serves a single client at a time and can wait forever for its turn.
        with tempfile.TemporaryDirectory(prefix="aua-macos-") as folder:
            path = Path(folder) / "window.png"
            try:
                self._tools.run(
                    "/usr/sbin/screencapture", "-x", "-o", "-l", str(read.window_id), str(path),
                    timeout_s=5.0,
                )
                same = host.box(read.root) == read.rect
            except (DeviceError, MacAccessError):
                return b""
            png = path.read_bytes() if same and path.is_file() else b""
        if not png:
            return b""
        from PIL import Image

        size = observed.geometry.canonical_size
        with Image.open(io.BytesIO(png)) as image:
            if image.size != size:
                # Retina pictures hold several pixels per point. Coordinates count points.
                output = io.BytesIO()
                image.convert("RGB").resize(size, Image.Resampling.LANCZOS).save(output, "PNG")
                png = output.getvalue()
        return _protect_image(png, read.nodes, observed.geometry, authentication=False)

    def _observe_peekaboo(self, exact: int | None = None) -> _Observation:
        """One Peekaboo frame, of the ``exact`` window number when AuA just read it itself."""
        self._acted()
        app = self._target_app()
        prompt = self._prompt() if exact is None else None
        sheet_id: int | None = None
        with tempfile.TemporaryDirectory(prefix="aua-macos-") as tmp:
            path = Path(tmp) / "window.png"
            if prompt is not None:
                data = self._see(("--window-id", str(prompt.window_id)), path)
            elif exact is not None:
                data = self._see(("--window-id", str(exact)), path)
            else:
                data = self._see(("--app", str(app)), path)
                sheet_id = self._sheet_window(str(app), data)
                if sheet_id is not None:
                    path.unlink(missing_ok=True)
                    data = self._see(("--window-id", str(sheet_id)), path)
            png = path.read_bytes() if path.is_file() else b""
        size = png_size(png)
        context = data.get("coordinate_context") or {}
        logical = context.get("logical_bounds") or []
        if size is None or len(logical) != 2:
            raise DeviceError(
                "Peekaboo returned no window picture",
                code="screencap_failed",
                hint="Is the app's window open and on this Space? Screen Recording must be granted.",
            )
        try:
            (x, y), (width, height) = logical
            window = (float(x), float(y), float(width), float(height))
            if not all(map(math.isfinite, window)) or min(window[2:]) <= 0:
                raise ValueError
        except (ValueError, TypeError):
            raise DeviceError("Invalid Mac window geometry", code="screencap_failed") from None
        geometry = DisplayGeometry.scaled(
            native_size=(window[2], window[3]),
            canonical_size=size,
            offset=(-window[0] * size[0] / window[2], -window[1] * size[1] / window[3]),
        )
        receipt = data.get("target_receipt") or {}
        window_id: Any
        if prompt is not None:
            window_id = prompt.window_id
        elif sheet_id is not None:
            window_id = sheet_id
        else:
            window_id = (context.get("window") or {}).get("window_id") or receipt.get("window_id")
        for actual in (receipt.get("window_id"), (context.get("window") or {}).get("window_id")):
            if actual is not None and actual != window_id:
                raise DeviceError("The captured window changed.", code="macos_frame_changed")
        bundle = str(receipt.get("bundle_identifier") or receipt.get("bundle_id") or "")
        if bundle:
            if _denied(bundle):
                raise DeviceError("AuA does not drive this app.", code="app_not_allowed")
            # A process id can pass to another app once its owner quits.
            named = prompt.owner if prompt else self._app_id(app)
            if (
                named
                and "." in named
                and not named.endswith(".app")
                and _bundle(named) != _bundle(bundle)
            ):
                raise DeviceError("The captured app changed.", code="macos_frame_changed")
        raw_nodes = [node for node in data.get("ui_elements") or [] if isinstance(node, dict)]
        focus = data.get("focused_element")
        if isinstance(focus, dict) and macos_tree.is_secure(focus):
            # Some helpers supply the subrole only on the separate focus record.
            raw_nodes = [
                dict(n, is_secure=True, is_focused=True)
                if focus.get("id") and focus["id"] == n.get("id")
                else n
                for n in raw_nodes
            ]
            if not any(n.get("is_focused") and macos_tree.is_secure(n) for n in raw_nodes):
                raw_nodes.append(dict(focus, is_focused=True))
        authentication = bool(prompt and _bundle(prompt.owner) in PASSWORD_PROMPT_OWNERS)
        png = _protect_image(png, raw_nodes, geometry, authentication=authentication)
        nodes = [
            macos_tree.public_node(node)
            for node in raw_nodes
            if not authentication or node.get("ax_role") == "AXButton"
        ]
        nodes = macos_tree.name_rows(nodes)
        raw_snapshot = data.get("snapshot_id")
        snapshot_id = raw_snapshot.strip() if isinstance(raw_snapshot, str) else ""
        if (
            not snapshot_id
            or data.get("semantic_scope") == "application_partial"
            or data.get("snapshot_reusable") is False
            or data.get("mutation_targeting_available") is False
        ):
            snapshot_id = ""
            nodes = [dict(node, is_actionable=False, is_enabled=False) for node in nodes]
        self._last = _Observation(
            snapshot_id=snapshot_id,
            pid=receipt.get("pid") if isinstance(receipt.get("pid"), int) else None,
            window_id=window_id if isinstance(window_id, int) else None,
            app_id=prompt.owner if prompt else app,
            window=window,
            elements=nodes,
            png=png,
            geometry=geometry,
            prompt=prompt,
            sheet=sheet_id is not None,
        )
        self._fresh = True
        return self._last

    def _current(self) -> _Observation:
        return self._last if self._last is not None and self._fresh else self._observe()

    @contextlib.contextmanager
    def confirmed_observation(self) -> Iterator[None]:
        # A second matching read already includes a complete image, tree and
        # window receipt. Never carry it over into another caller turn.
        self._confirmed = self._last if self._fresh else None
        try:
            yield
        finally:
            self._confirmed = None

    def begin_observation(self) -> tuple[int, int]:
        # One Peekaboo frame contains all three. Sheets can change both scale
        # and dimensions. Never pair a new tree with the previous window's size.
        self._pending_tree = self._confirmed or self._observe()
        self._confirmed = None
        return self._pending_tree.geometry.canonical_size

    def display_geometry(self) -> DisplayGeometry:
        return (self._last or self._observe()).geometry

    def window_size(self) -> tuple[int, int]:
        return self.display_geometry().canonical_size

    def dump_hierarchy(self, compressed: bool = False) -> str:
        del compressed
        observed = self._pending_tree or self._observe()
        self._pending_tree = None
        return macos_tree.envelope(
            observed.elements,
            app_id=observed.app_id,
            window=observed.window,
            system=observed.prompt is not None,
            sheet=observed.sheet,
            window_id=observed.window_id,
        )

    def screenshot(self) -> ScreenImage:
        observed = self._current()
        png = observed.png or self._picture(observed)
        if not png:
            observed = self._observe_peekaboo()
            png = observed.png
        size = png_size(png) or observed.geometry.canonical_size
        return ScreenImage(png, width=size[0], height=size[1])

    def find_text(
        self,
        text: str,
        *,
        match: MatchMode | str = MatchMode.contains,
        ignore_case: bool = False,
        by: str = "text",
    ) -> Bounds | None:
        observed = self._observe()
        return macos_tree.find_bounds(
            macos_tree.envelope(observed.elements, app_id=observed.app_id, window=observed.window),
            observed.geometry.canonical_size,
            geometry=observed.geometry,
            query=text,
            match=match,
            ignore_case=ignore_case,
            by=by,
        )

    def current_app(self) -> AppContext:
        if self._last is not None and self._fresh:
            return AppContext(app_id=self._last.app_id)
        return AppContext(app_id=self._app)

    # -- input --------------------------------------------------------------------------------

    def _acted(self) -> None:
        self._confirmed = None
        self._pending_tree = None
        self._fresh = False

    def _input_frame(self, *, button: bool = False) -> _Observation:
        observed = self._current()
        if observed.direct is not None:
            # Peekaboo pins raw input to its own receipt of this same window.
            sheet = observed.sheet
            observed = self._observe_peekaboo(observed.window_id)
            observed = replace(observed, sheet=sheet)
        if not observed.snapshot_id:
            raise DeviceError(
                "The Mac window is available only for inspection.",
                code="unsafe_action_target",
                hint="No input was sent. Get a fresh, complete window snapshot.",
            )
        if not button:
            if (
                observed.prompt is not None
                and _bundle(observed.prompt.owner) in PASSWORD_PROMPT_OWNERS
            ) or any(n.get("is_focused") and macos_tree.is_secure(n) for n in observed.elements):
                raise DeviceError(
                    "AuA never types into a macOS password prompt",
                    code="os_password_refused",
                    hint="Ask the user to enter it.",
                )
            if observed.prompt is not None:
                raise DeviceError(
                    "Only an identified button can be used on a macOS prompt.",
                    code="os_prompt_needs_user",
                )
        return observed

    def _send(self, observed: _Observation, command: str, *args: str) -> None:
        # Consume the frame even on timeout. A transport error is not proof
        # the app missed the input, and the next request must read again.
        self._acted()
        self._tools.peekaboo(command, *args, "--snapshot", observed.snapshot_id)

    def _element_at(
        self, observed: _Observation, x: int, y: int, *, scrollable: bool = False
    ) -> dict[str, Any] | None:
        native_x, native_y = observed.geometry.to_native((x, y))
        best: tuple[float, dict[str, Any]] | None = None
        for node in observed.elements:
            rect = macos_tree.native_rect(node)
            if scrollable:
                wanted = node.get("ax_role") in macos_tree.SCROLL_ROLES
            else:
                wanted = bool(node.get("is_actionable"))
            if rect is None or not wanted:
                continue
            if rect[0] <= native_x <= rect[2] and rect[1] <= native_y <= rect[3]:
                area = (rect[2] - rect[0]) * (rect[3] - rect[1])
                if best is None or area < best[0]:
                    best = (area, node)
        return best[1] if best else None

    def _window_point(self, observed: _Observation, x: int, y: int) -> str:
        native_x, native_y = observed.geometry.to_native((x, y))
        return f"{native_x - observed.window[0]:.0f},{native_y - observed.window[1]:.0f}"

    def _check_point(self, observed: _Observation, x: int, y: int) -> None:
        width, height = observed.geometry.canonical_size
        if not (0 <= x < width and 0 <= y < height):
            raise UsageError("Point outside the current Mac window.", code="unsafe_action_target")
        px, py = observed.geometry.to_native((x, y))
        for node in observed.elements:
            secure = macos_tree.is_secure(node)
            if not secure and node.get("is_enabled") is not False:
                continue
            rect = macos_tree.native_rect(node)
            if (secure and not rect) or (
                rect and rect[0] <= px <= rect[2] and rect[1] <= py <= rect[3]
            ):
                raise UsageError("Protected or disabled Mac control.", code="unsafe_action_target")

    def _check_prompt_button(self, observed: _Observation, node: dict[str, Any] | None) -> None:
        if observed.prompt is None:
            return
        if not node or node.get("ax_role") != "AXButton" or not node.get("id"):
            raise DeviceError(
                "The permission button is not identified.", code="os_prompt_needs_user"
            )
        label = _button_name((node or {}).get("label") or (node or {}).get("value"))
        if label in DECLINE_BUTTONS:
            return
        if _bundle(observed.prompt.owner) in PASSWORD_PROMPT_OWNERS:
            raise DeviceError("Only the user can authenticate.", code="os_password_refused")
        prompt_text = " ".join(
            str(element.get(key) or "")
            for element in observed.elements
            for key in ("label", "value", "description")
        ).casefold()
        if any(name in prompt_text for name in (*DENIED_APP_NAMES, "peekaboo", "aua")):
            raise DeviceError(
                "this macOS prompt would grant a terminal or agent app more access",
                code="os_prompt_needs_user",
                hint="Only the user answers prompts about terminals and agent apps.",
            )
        if not self._allow_os_prompts:
            raise DeviceError(
                f"a macOS permission prompt is open; AuA does not press {label or 'that'!r} "
                "on its own",
                code="os_prompt_needs_user",
                hint="Ask the user, or set platforms.macos.allow_os_prompts: true to let agents "
                "answer macOS permission prompts.",
            )
        logger.warning("answering macOS prompt from %s with %r", observed.prompt.owner, label)

    def click_element(self, element: Element, x: int, y: int) -> tuple[int, int]:
        """Press the AX item the engine just resolved, even when controls overlap."""
        observed = self._current()
        if observed.direct is not None and self._press_direct(
            observed, self._resolved(observed, element)
        ):
            return x, y
        observed = self._input_frame(button=True)
        node = self._resolved(observed, element)
        self._check_prompt_button(observed, node)
        self._send(observed, "click", "--on", str(node["id"]))
        return x, y

    @staticmethod
    def _resolved(observed: _Observation, element: Element) -> dict[str, Any]:
        node = macos_tree.resolve_target(
            observed.elements,
            element,
            observed.geometry,
            system=observed.prompt is not None,
            sheet=observed.sheet,
        )
        if node is None:
            raise UsageError(
                "The named Mac control is missing, ambiguous or disabled.",
                code="unsafe_action_target",
                hint="No input was sent. Choose an enabled control from a fresh observation.",
            )
        return node

    def _press_direct(self, observed: _Observation, node: dict[str, Any]) -> bool:
        """Act on the observed element itself. False when it takes no such action."""
        read, host = observed.direct, self._host()
        assert read is not None
        ref, role = read.refs[str(node["id"])], node.get("ax_role")
        bounds = tuple(node["bounds"][key] for key in ("x", "y", "width", "height"))
        try:
            same = host.get(ref, "AXRole") == role and host.box(ref) == bounds
        except MacAccessError:
            same = False
        if not same or host.get(ref, "AXEnabled") is False:
            self._acted()
            raise UsageError(
                "The control moved, changed or is disabled. No input was sent.",
                code="unsafe_action_target", hint="Choose it again from a fresh observation.",
            )
        if role in {"AXRow", "AXTextField", "AXTextArea", "AXComboBox"}:
            wanted = "AXSelected" if role == "AXRow" else "AXFocused"
            if wanted == "AXFocused":
                host.set(read.window, "AXMain", True)
            self._acted()
            host.set(ref, wanted, True)
            return bool(until(lambda: host.get(ref, wanted), 0.4))
        if "AXPress" not in host.actions(ref):
            return False
        if self._window is not None:
            host.set(self._window, "AXMain", True)
            self._follow = True
        self._acted()
        app = host.application(read.pid)

        def shape() -> tuple[int, int]:
            windows = host.get(app, "AXWindows") or ()
            return len(windows), len(host.children(ref)) + sum(
                len(host.children(window)) for window in windows
            )

        before = shape()
        error = host.perform(ref, "AXPress")
        if error in (0, _INVALID_ELEMENT):
            # A button that closes its own window is gone before it can answer.
            return True
        if error == _CANNOT_COMPLETE and until(lambda: shape() != before, 1.0):
            return True  # A menu or dialog that keeps the app busy is the answer.
        if error == _CANNOT_COMPLETE:
            raise InterruptedInputError(
                "The press was sent, but the app did not confirm it.",
                hint="Check the current window before continuing. Do not repeat the action.",
            )
        return False

    def set_files(
        self,
        files: list[str],
        *,
        element: Element | None = None,
        point: tuple[int, int] | None = None,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Pick files in the Open window that the app shows already."""
        if element is not None or point is not None or name is not None:
            raise UsageError(
                "on a Mac the app's file window takes the files, not a control",
                hint="Press the app's Open or Upload button first, then give only the file paths.",
            )
        if not files:
            raise UsageError("a file window has nothing to clear", hint="Press its Cancel button instead.")
        pid = self._pid(self._target_app())
        self._acted()
        return FilePanel(self._host(), pid).choose(files)

    def save_file(self, path: str, *, overwrite: bool = False) -> dict[str, Any]:
        """Save through the Save window that the app shows already."""
        pid = self._pid(self._target_app())
        self._acted()
        return SavePanel(self._host(), pid).save(path, overwrite=overwrite)

    def _click(self, x: int, y: int, *extra: str) -> None:
        current = self._current()
        if current.direct is not None and not extra:
            self._check_point(current, x, y)
            node = self._element_at(current, x, y)
            if node is not None and self._press_direct(current, node):
                return
        observed = self._input_frame(button=not extra)
        self._check_point(observed, x, y)
        node = self._element_at(observed, x, y)
        self._check_prompt_button(observed, node)
        target = (
            ("--on", str(node["id"]))
            if node is not None and node.get("id")
            else ("--at", self._window_point(observed, x, y))
        )
        self._send(observed, "click", *target, *extra)

    def click(self, x: int, y: int) -> None:
        self._click(x, y)

    def click_once(self, x: int, y: int) -> None:
        self._click(x, y)

    def double_click(self, x: int, y: int) -> None:
        self._click(x, y, "--double")

    def long_click(self, x: int, y: int, duration_ms: int = 600) -> None:
        del duration_ms  # Peekaboo holds a long press for its own fixed 1.2 s
        observed = self._input_frame()
        self._check_point(observed, x, y)
        self._send(
            observed,
            "click",
            "--at",
            self._window_point(observed, x, y),
            "--long-press",
            "--foreground",
        )

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        del duration_ms
        observed = self._input_frame()
        start = observed.geometry.to_native((x1, y1))
        end = observed.geometry.to_native((x2, y2))
        dx, dy = end[0] - start[0], end[1] - start[1]
        # A swipe names the finger's direction; the content scrolls the other way.
        if abs(dy) >= abs(dx):
            direction = "down" if dy < 0 else "up"
        else:
            direction = "right" if dx < 0 else "left"
        # In the background one unit is a page (or a tenth of the scroll bar): about one swipe.
        self._send(
            observed,
            "scroll",
            "--direction",
            direction,
            "--amount",
            "1",
            *self._scroll_target(observed, x1, y1),
        )

    def _scroll_target(self, observed: _Observation, x: int, y: int) -> tuple[str, str]:
        container = self._element_at(observed, x, y, scrollable=True)
        if container is not None and container.get("id"):
            return ("--on", str(container["id"]))
        return ("--at", self._window_point(observed, x, y))

    def send_text(self, text: str, *, clear: bool = True) -> None:
        observed = self._input_frame()
        args = [text, "--accept-dispatched"]
        if clear:
            args.append("--clear")
        self._send(observed, "type", *args)

    def clear_text(self) -> None:
        self._send(self._input_frame(), "press", "cmd+a", "delete")

    def send_ime_action(self, action: str = "search") -> None:
        self.press(action)

    def press(self, key: str) -> str | None:
        """Run the app's own menu command for ``key`` when it has one, else send the key."""
        command = command_name(key)
        if self._maybe_host() is not None:
            modified = "+" in key.strip("+ ")
            if command is None and key.strip().casefold() == "back" and not self._current().sheet:
                command = "go-back"
            if command is not None or modified:
                item = self._menu_item(command, key)
                if item is not None:
                    return self._run_item(item, allow_destructive=False)
        self._send(self._input_frame(), "press", key_chord(key))
        return None

    def _menu_item(self, command: str | None, key: str) -> MenuItem | None:
        observed = self._current()
        bar = self._menu_bar()
        if command is None:
            item = bar.by_key(key)
        else:
            try:
                item = bar.command(command)
            except UsageError:
                if key.strip().casefold() != "back":
                    raise
                return None  # No such command here, so Escape is what goes back.
        if macos_tree.is_open_panel(observed.elements) and (
            item is None or item.key not in _EDITING_KEYS
        ):
            raise UsageError(
                "A file window is open, and this key would go to the page behind it.",
                code="unsafe_action_target",
                hint="Use `pick-file /abs/path`, `open-and-analyze /abs/folder` or its Cancel button.",
            )
        return item

    # -- menu commands ----------------------------------------------------------------------

    def _menu_bar(self) -> MenuBar:
        return MenuBar(self._host(), self._pid(self._target_app()))

    def find_menu(self, words: str) -> list[dict[str, Any]]:
        bar = self._menu_bar()
        return [item.public() for item in (bar.search(words) if words.strip() else bar.items())]

    def run_menu(self, path: str, *, allow_destructive: bool = False) -> str:
        return self._run_item(self._menu_bar().find(path), allow_destructive=allow_destructive)

    def _run_item(self, item: MenuItem, *, allow_destructive: bool) -> str:
        observed = self._current()
        if observed.prompt is not None:
            raise DeviceError(
                "macOS is asking something. Answer that prompt first.", code="os_prompt_needs_user"
            )
        label = item.path[-1]
        finder_undo = "z" in (item.key or "").split("+") and self._app_id(
            self._target_app()
        ).casefold() == FINDER
        if not allow_destructive and (finder_undo or consequential(item) or any(
            re.search(rf"\b{re.escape(word)}\b", label, re.IGNORECASE)
            for word in self._destructive_labels
        )):
            raise UsageError(
                f"{item.name} can end work, delete, send or pay, so it needs explicit permission",
                code="destructive_step_refused",
                hint=f"With the user's approval: `menu-and-analyze \"{item.name}\" --allow-destructive` "
                "(MCP allow_destructive=true).",
            )
        window = observed.direct.window if observed.direct is not None else None
        self._acted()
        self._follow = True
        seconds = self._menu_bar().press(item, window)
        note = item.name + (f" ({item.key})" if item.key else "")
        return note + self._front_note(seconds)

    @staticmethod
    def _front_note(seconds: float) -> str:
        if not seconds:
            return ""
        return f". The app was in front for {max(seconds, 0.1):.1f} s and gave the front back"

    # -- apps ---------------------------------------------------------------------------------

    def attach_app(self, app_id: str) -> None:
        self._bind(app_id.strip())
        self._target_app()

    def _bind(self, app: str, window: Any = None) -> None:
        self._acted()
        self._last = None
        self._app, self._window = app, window

    def find_app(self, name: str) -> str:
        """The id of the app that ``name`` loosely names."""
        if process_id(name) is not None or _bundle(name) == _bundle(self._app):
            return name
        if self._maybe_host() is None:
            return name
        app = self._apps().find(name)
        self._refuse_denied(app)
        return app.app_id

    @staticmethod
    def _refuse_denied(app: App) -> None:
        if any(_denied(name) for name in (app.bundle_id, app.name, app.path)):
            raise DeviceError(
                f"AuA does not drive {app.name}", code="app_not_allowed",
                hint="Agents never drive terminals, agent apps or System Settings.",
            )

    def list_apps(self, query: str | None = None) -> dict[str, Any]:
        """Running apps with their windows, or the running and installed apps ``query`` names."""
        host, apps = self._host(), self._apps()
        reader = WindowReader(host)
        rows = []
        for app in apps.search(query)[:12] if query else apps.running():
            row: dict[str, Any] = {"name": app.name, "app": app.app_id, "running": bool(app.pids)}
            if any(_denied(name) for name in (app.bundle_id, app.name)):
                row["allowed"] = False
            elif app.pids:
                row["windows"] = [
                    title for pid in app.pids for window in reader.windows(pid)
                    if (title := str(host.get(window, "AXTitle") or ""))
                ]
                if len(app.pids) > 1:
                    row["processes"] = [f"PID:{pid}" for pid in app.pids]
            rows.append(row)
        return {"apps": rows, "current": self._app}

    def select_window(self, title: str) -> str:
        """Work in the one window whose title matches, first in this app, then in any other."""
        host, reader = self._host(), WindowReader(self._host())
        current = self._pid(self._target_app()) if self._app else None
        found: list[tuple[int, int, Any, str, App]] = []
        for app in self._apps().running():
            if any(_denied(name) for name in (app.bundle_id, app.name)):
                continue
            for pid in app.pids:
                for window in reader.windows(pid):
                    name = str(host.get(window, "AXTitle") or "")
                    if score := matches(title, [name]):
                        found.append((score * 2 + (pid == current), pid, window, name, app))
        best = max((entry[0] for entry in found), default=0)
        chosen = [entry for entry in found if entry[0] == best]
        if len(chosen) != 1:
            raise UsageError(
                f"{len(chosen) or 'no'} windows match {title!r}",
                code="selector_ambiguous" if chosen else "macos_no_window",
                hint=("Use more of the title: " + " | ".join(f"{e[3]} ({e[4].name})" for e in chosen[:6]))
                if chosen else "List them with `aua --platform macos app list`.",
            )
        _, pid, window, name, app = chosen[0]
        if host.get(window, "AXMinimized"):
            host.set(window, "AXMinimized", False)
        host.set(window, "AXMain", True)
        host.perform(window, "AXRaise")
        self._bind(app.app_id if len(app.pids) == 1 else f"PID:{pid}", window)
        return f"{name} in {app.name}"

    # -- going places -----------------------------------------------------------------------

    def open_link(self, uri: str, *, package: str | None = None) -> Opened | None:
        """Go to a file, folder, web address, System Settings pane or app, in the background."""
        target = uri.strip()
        if self._maybe_host() is None:
            argv = ["open", "-g", *(["-b", package] if package else []), target]
            self._open(*argv[1:])
            self._acted()
            return None
        if target.casefold().startswith(("settings:", "x-apple.systempreferences:")):
            return self._open_settings(target)
        path = target.removeprefix("file://") if target.startswith("file://") else target
        if path.startswith(("/", "~")):
            return self._open_path(os.path.normpath(os.path.expanduser(path)))
        if re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d+(/|$))", target):
            return self._open_url(target, package)
        if _WEB_ADDRESS.fullmatch(target):
            return self._open_url(f"https://{target}", package)
        return self._open_app(self._apps().find(target))

    def _open(self, *arguments: str) -> None:
        result = self._tools.run("open", *arguments, timeout_s=15.0)
        if result.returncode != 0:
            raise DeviceError(
                f"could not open {arguments[-1]}: {result.error_text}", code="open_link_failed"
            )

    def _open_settings(self, target: str) -> Opened:
        kind, _, name = target.partition(":")
        title, link = (name, target) if kind.casefold() != "settings" else settings_pane(name)
        self._open("-g", link)
        return Opened(
            f"System Settings is open at {title}. AuA neither reads nor changes settings, "
            "so the user takes it from here.", observe=False,
        )

    def _open_path(self, path: str) -> Opened:
        if not os.path.exists(path):
            raise UsageError("that file or folder does not exist", hint="Give its full path.")
        if path.endswith(".app"):
            return self._open_app(self._apps().find(path))
        host = self._host()
        if self._panel_showing():
            note = FilePanel(host, self._pid(self._target_app())).go(path)
            self._acted()
            return Opened(note, settled=True)
        folder = path if os.path.isdir(path) else os.path.dirname(path)
        front = host.front()
        self._open("-g", *([] if folder == path else ["-R"]), path)
        self._bind(FINDER)
        pid, title = self._pid(FINDER), host.display_name(folder)
        reader = WindowReader(host)

        def showing() -> Any:
            return next(
                (w for w in reader.windows(pid) if str(host.get(w, "AXTitle") or "") == title), None
            )

        self._window = until(showing, 3.0)
        self._give_back(front)
        return Opened(f"{title} in Finder" + ("" if folder == path else f", at {os.path.basename(path)}"))

    def _panel_showing(self) -> bool:
        try:
            return bool(self._app) and macos_tree.is_open_panel(self._current().elements)
        except DeviceError:
            return False  # No window at all.

    def _open_url(self, url: str, package: str | None) -> Opened:
        web = url.casefold().startswith(("http://", "https://"))
        browsers = self._apps().openers("https://example.com") if web else []
        app: App | None = None
        if package:
            app = self._apps().find(package)
        elif web and self._app:
            bound = self._app_id(self._app).casefold()
            app = next((item for item in browsers if item.bundle_id.casefold() == bound), None)
        if app is None and browsers:
            app = browsers[0]
        if app is not None:
            self._refuse_denied(app)
        copies = next((a.pids for a in self._apps().running() if app and a.app_id == app.app_id), ())
        if app is not None and len(copies) > 1:
            raise DeviceError(
                f"{len(copies)} copies of {app.name} are running, and macOS would pick one itself.",
                code="macos_app_ambiguous",
                hint="Open a new tab in the right copy and type the address: `key-and-analyze new-tab`.",
            )
        front = self._host().front()
        self._open("-g", *(["-a", app.path] if app is not None else []), url)
        if app is None:
            return Opened(url, observe=bool(self._app))
        self._bind(app.app_id)
        self._await_window()
        self._give_back(front)
        return Opened(f"{url} in {app.name}" + (
            ". AuA sees the browser's own controls here, not the page. To read or fill the page "
            "use `aua --platform chrome`" if web else ""
        ))

    def _give_back(self, front: int | None) -> None:
        """Some apps come forward by themselves. Return the front to the app that had it."""
        host = self._host()
        try:
            pid = self._pid(self._target_app())
        except DeviceError:
            return
        if front is not None and front != pid and until(lambda: host.front() == pid, 0.3):
            host.activate(front)

    def _open_app(self, app: App) -> Opened:
        self._refuse_denied(app)
        running = bool(app.pids)
        if len(app.pids) > 1:
            self._bind(f"PID:{self._tools.own_process(app.app_id)}")
        else:
            self._bind(app.app_id)
        ready = running and self._await_window(0.0)
        if not ready:
            # Opening a running app again asks it for a window without taking the front.
            front = self._host().front()
            self._open("-g", "-a", app.path)
            self._await_window()
            self._give_back(front)
        return Opened(
            f"{app.name} was already open" if running else f"{app.name} is open", settled=ready
        )

    def _await_window(self, seconds: float = 12.0) -> bool:
        host, reader = self._host(), WindowReader(self._host())

        def ready() -> bool:
            try:
                pid = self._pid(self._target_app())
            except DeviceError:
                return False  # Still starting.
            window = reader.main_window(pid)
            if window is not None and host.get(window, "AXMinimized"):
                host.set(window, "AXMinimized", False)
            return window is not None and bool(host.children(window))

        return until(ready, seconds)

    def launch_app(
        self, app_id: str, *, activity: str | None = None, arguments: Sequence[str] = ()
    ) -> None:
        """Open the app and bring it to the front, because the caller asked for that."""
        del activity
        if arguments:
            raise DeviceError(
                "Mac apps are launched without arguments", code="unsupported_capability"
            )
        if _denied(app_id):
            raise DeviceError(f"AuA does not drive {app_id}", code="app_not_allowed")
        host = self._maybe_host()
        if host is None or process_id(app_id) is not None:
            selector = ("--bundle-id", app_id) if "." in app_id else (app_id,)
            self._tools.peekaboo("app", "launch", *selector, "--foreground", "--wait-for-window")
            self._bind(app_id)
            return
        app = self._apps().find(app_id)
        self._refuse_denied(app)
        self._bind(app_id)
        self._open("-a", app.path)
        self._await_window()

    def stop_app(self, app_id: str) -> None:
        self._app_id(app_id)
        self._tools.peekaboo("app", "quit", "--app", app_id)
        self._acted()

    def clear_app(self, app_id: str) -> str | None:
        raise DeviceError(
            "AuA does not delete a Mac app's data",
            code="unsupported_capability",
            hint="Reset the app's own state by hand or with its own reset option.",
        )

    def grant_permissions(self, app_id: str) -> None:
        raise DeviceError(
            "macOS privacy permissions cannot be granted from a script",
            code="unsupported_capability",
            hint="Grant them in System Settings > Privacy & Security, or let the app ask and "
            "answer the prompt (platforms.macos.allow_os_prompts).",
        )

    def granted_permissions(self, app_id: str) -> list[str]:
        return []

    def restore_permissions(self, app_id: str, granted: Sequence[str]) -> None:
        return None

    def query_uri_handlers(self, uri: str) -> list[str]:
        return []

    def set_clipboard(self, text: str) -> None:
        self._tools.run("pbcopy", timeout_s=5.0, input_bytes=text.encode("utf-8"))

    def get_clipboard(self) -> str:
        return self._tools.run("pbpaste", timeout_s=5.0).text

    def paste(self) -> None:
        self.press("cmd+v")

    def wait_idle(self, timeout_ms: int = 5000) -> None:
        time.sleep(min(timeout_ms, 300) / 1000)

    def close(self) -> None:
        self._last = None
        self._acted()


__all__ = ["DENIED_APPS", "KEYS", "MacRuntime", "key_chord"]
