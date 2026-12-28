"""Semantic runtime for the Mac: one app window at a time.

AuA reads the window, presses controls and runs menu commands itself through Accessibility.
Peekaboo delivers typed text, raw keys, scrolling and coordinate clicks, and stands in where
the direct bridge is missing. Both act in the background, so the user's cursor and front app
are left alone.
"""

from __future__ import annotations

import contextlib
import io
import itertools
import logging
import math
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from .. import read_budget
from ..errors import AuaError, DeviceError, InterruptedInputError, UsageError, WindowClosedError
from ..providers.base import ScreenImage
from ..schema import AppContext, Bounds, Element, MatchMode
from . import macos_scroll, macos_tree
from .geometry import DisplayGeometry
from .ios_tools import png_size
from .macos_apps import App, Apps, settings_pane
from .macos_ax import MacAccessError
from .macos_browser import BrowserWindows
from .macos_host import MacHost, matches, until
from .macos_menu import MenuBar, MenuItem, command_name, consequential, split_chord
from .macos_page import in_page, reveal, reveal_end, same_number, scroll_page, set_number
from .macos_panel import FilePanel
from .macos_reader import WindowRead, WindowReader
from .macos_save import SavePanel
from .macos_tools import FOCUS_CHANGED, FOCUS_OUTSIDE, MacTools, process_id
from .macos_typing import DATE_ROLES, FIELD_ROLES, Typist, plain_key
from .macos_visibility import CaptionReader, drawn_nodes, overlapping
from .runtime import ListRow, Opened, ScrollStep, TargetRuntime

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
# These only move the view or the text cursor, so a press that was proven not to be sent may be
# prepared again. Every other key stays with its one attempt.
NAVIGATION_KEYS = frozenset({"pageup", "pagedown", "home", "end"})
_KEY_ATTEMPTS = 3
_SCROLL_WAYS = ("accessibility", "scroll-bar", "wheel", "page-key")
_NOT_OFFERED = frozenset({-25205, -25206})  # the element has no such action
_FRONT_WATCH_S = 4.0
_MENU_WATCH_S = 1.5
_DOCUMENT_S = 12.0
# These run what they are given instead of showing it.
_RUNS_FILES = frozenset({
    "org.python.pythonlauncher", "com.apple.javalauncher", "com.apple.installer",
    "com.apple.automator.runner", "com.apple.shortcuts", "com.apple.systemuiserver",
})
_NEW_WINDOW_S = 4.0  # how long a window that an action opens may take to appear
_PAGE_ACCESS = "AXEnhancedUserInterface"
_PAGE_WAIT_S = 4.0  # a browser builds the first tree in about two seconds
# Browsers on Chromium leave the page out of the tree until something asks for it.
_CHROMIUM = (
    "com.google.chrome", "org.chromium.chromium", "com.microsoft.edgemac", "com.brave.browser",
    "com.vivaldi.vivaldi", "com.operasoftware.opera", "company.thebrowser.",
)
_DIRECT_SCROLL_WAYS = ("scroll-bar", "accessibility", "wheel", "into-view", "page-key")
_SCROLL_JUMP_S = 0.05
_SCROLL_SETTLE_S = 0.25  # an animated page finishes before the window is read again
_SCROLL_LOAD_S = 0.6  # more rows can still be loading at the end of a list


_BOXES = frozenset({"AXWindow", "AXList", "AXGroup", "AXScrollArea", "AXSplitGroup", "AXLayoutArea"})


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


def _keep_front(
    host: MacHost, front: int, pid: int, seconds: float = _FRONT_WATCH_S,
    over: Callable[[], bool] = lambda: False,
) -> None:
    """Hand the front back once if the app AuA opened takes it late."""
    end, pause = time.monotonic() + seconds, threading.Event()
    with contextlib.suppress(Exception):
        while not over():
            now = None if host.borrowing else host.front()
            if now == pid:
                # Nobody clicked or pressed Command, so it came forward by itself.
                if not host.borrowing and not host.switched() and not over():
                    host.activate(front)
                return
            front = now or front  # the user may have moved on to another app meanwhile
            if time.monotonic() >= end:
                return
            pause.wait(0.05)


def _under_another() -> UsageError:
    return UsageError(
        "The middle of this control lies under another one, so a click would press that one.",
        code="control_covered",
        hint="Nothing was pressed. Finish or close what lies over it first.",
    )


def _exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _path_of(target: str) -> str | None:
    """The full path when ``target`` names a file or folder."""
    path = unquote(target.removeprefix("file://")) if target.startswith("file://") else target
    return os.path.normpath(os.path.expanduser(path)) if path.startswith(("/", "~")) else None


def _shows_file(host: MacHost, window: Any, path: str) -> bool:
    document = str(host.get(window, "AXDocument") or "")
    if document:
        shown = _path_of(document)
        return shown is not None and os.path.realpath(shown) == os.path.realpath(path)
    title = str(host.get(window, "AXTitle") or "").casefold()
    name = os.path.basename(path).casefold()
    return bool(title) and (name in title or os.path.splitext(name)[0] == title)


def _shows_pages_on_request(bundle_id: str) -> bool:
    return bundle_id.casefold().startswith(_CHROMIUM)


def _sheet_part(image: Any, read: WindowRead, window: Any) -> Any:
    """The sheet alone. macOS pictures a sheet together with the window it hangs on."""
    x, y, width, height = read.rect
    if abs(image.width * height - image.height * width) <= 0.02 * image.width * height:
        return image
    if window is None or window[2] <= 0:
        return None
    scale = image.width / window[2]
    if abs(image.height - window[3] * scale) > 4 * scale:
        return None  # Neither the sheet nor its window, so nothing in it can be placed.
    left, top = (x - window[0]) * scale, (y - window[1]) * scale
    return image.crop(
        (round(left), round(top), round(left + width * scale), round(top + height * scale))
    )


def _edges(window: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    x, y, width, height = window
    return (x, y, x + width, y + height)


def _area(rect: tuple[float, float, float, float]) -> float:
    return (rect[2] - rect[0]) * (rect[3] - rect[1])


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
    focus_role: str | None = None
    focus: tuple[float, float, float, float] | None = None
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
        read_caption: CaptionReader | None = None,
        destructive_labels: Sequence[str] = (),
    ) -> None:
        self.target_id = target_id
        self._tools = tools
        self._app = app
        self._allow_os_prompts = allow_os_prompts
        self._read_caption = read_caption
        self._instance: str | None = None
        self._instance_read = False
        # The way that last moved each container, so later pages do not try the others again.
        self._scroll_routes: dict[tuple[Any, ...], str] = {}
        self._destructive_labels = tuple(destructive_labels)
        self._last: _Observation | None = None
        self._fresh = False
        self._pending_tree: _Observation | None = None
        self._confirmed: _Observation | None = None
        self._direct: MacHost | bool | None = None
        self._directory: Apps | None = None
        self._window: Any = None  # One pinned window of the app, or the app's own choice.
        self._aimed_at: tuple[float, float] | None = None
        self._watching: object | None = None
        self._clicked_at: tuple[float, float] | None = None  # so that clearing empties that field only
        self._page_ended = False
        self._held = False  # That window was only pinned for the steps of one call.
        self._before_until = 0.0
        self._before: list[Any] | None = None  # The app's windows before the last action.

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
            def known() -> bool:
                return bool(host.bundle_id(pid) or host.app_name(pid))

            # A very busy Mac can fail to name a program that is running, so ask once more then.
            if not known() and not (_exists(pid) and until(known, 3.0)):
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

    def instance_token(self) -> str | None:
        """This boot of the Mac. Element handles are only good within it."""
        if not self._instance_read:
            self._instance_read = True
            self._instance = self._tools.boot_session()
        return self._instance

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
                hint=(
                    'Start with the step "open NAME", or with `aua session start --package NAME '
                    "--no-launch-app` (MCP: package and launch_app=false)."
                ),
            )
        self._app_id(app)
        return app

    def _app_id(self, app: str) -> str:
        """The bundle id or name behind ``app``, refusing agent hosts and terminals."""
        pid = process_id(app)
        names = [app]
        if pid is not None and (host := self._maybe_host()) is not None:
            pid = self._pid(app)
            # An app that a developer tool started can have a name and no bundle id.
            names = [found for found in (host.bundle_id(pid), host.app_name(pid)) if found]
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
            focus_role, focus = self._focus(host, read)
        x, y, width, height = read.rect
        size = max(1, round(width)), max(1, round(height))
        nodes = [macos_tree.public_node(node) for node in macos_tree.app_nodes(read.nodes)]
        observed = _Observation(
            snapshot_id="", pid=read.pid, window_id=read.window_id, app_id=app,
            window=read.rect, elements=nodes, png=b"",
            geometry=DisplayGeometry.scaled(
                native_size=(width, height), canonical_size=size,
                offset=(-x * size[0] / width, -y * size[1] / height),
            ),
            prompt=None, sheet=read.sheet, focus_role=focus_role, focus=focus, direct=read,
        )
        if overlapping(nodes):
            # Only the picture tells which of two controls in one place is really there.
            png = self._picture(observed)
            nodes = drawn_nodes(nodes, png, observed.geometry, self._read_caption)
            observed = replace(observed, png=png)
        self._last = replace(observed, elements=macos_tree.name_rows(nodes))
        self.read_was_cut, self.window_title = read.partial, " ".join(read.title.split())[:120]
        # A browser that was asked for its page and shows none keeps it back while it is covered.
        self.page_is_missing = _shows_pages_on_request(host.bundle_id(read.pid)) and not read.sheet and not any(
            node["ax_role"] == "AXWebArea" for node in read.nodes
        )
        self._fresh = True
        return self._last

    @staticmethod
    def _focus(
        host: MacHost, read: WindowRead
    ) -> tuple[str | None, tuple[float, float, float, float] | None]:
        """What has the app's keyboard focus, when that is in the window just read."""
        try:
            element = host.get(host.application(read.pid), "AXFocusedUIElement")
            if element is None:
                return None, None
            home = host.get(element, "AXWindow")
            box = host.box(element)
            if box is None or home is None or not host.same(home, read.window):
                return None, None
            return str(host.get(element, "AXRole") or "") or None, _edges(box)
        except MacAccessError:
            return None, None

    def _read(self, host: MacHost, app: str) -> WindowRead:
        reader, pid = WindowReader(host), self._pid(app)
        if self._window is not None:
            alive = host.owner(self._window) == pid and host.get(self._window, "AXRole") == "AXWindow"
            before = self._before if time.monotonic() < self._before_until else None
            fresh = [
                window for window in (reader.windows(pid) if before is not None else ())
                if not any(host.same(window, known) for known in before or ())
            ]
            if fresh or before is None:
                self._before = None  # Until then a window can still be on its way.
            main = host.get(host.application(pid), "AXMainWindow") if fresh else None
            if any(host.same(window, main) for window in fresh):
                # AuA's own command brought up this window. One that was there before is not
                # followed: the person at this Mac may just have clicked it.
                self._window = main
            elif not alive:
                host.check_unlocked()  # Its window may well be there after the user unlocks the Mac.
                self._window = fresh[0] if len(fresh) == 1 else None
                if self._window is None and self._held:
                    self._held = False  # A window AuA only kept to by itself, such as a dialog.
                elif self._window is None:
                    raise WindowClosedError(
                        "The window AuA was working in has closed.", code="macos_no_window",
                        hint="Choose another: `aua --platform macos app list`, then "
                        "`app window TITLE`, or open the address or file again.",
                    )
            return reader.read(pid, self._window)
        self._before = None
        return reader.read(pid)

    def hold_window(self, hold: bool) -> None:
        if not hold:
            if self._held:
                self._window, self._held = None, False
            return
        host = self._maybe_host()
        if host is None or not self._app or self._window is not None:
            return
        with contextlib.suppress(DeviceError, UsageError):
            pid = self._pid(self._target_app())
            self._window, self._held = WindowReader(host).main_window(pid), True

    def _expect_windows(self) -> None:
        """Remember the windows before an action, so that only a new one counts as its result."""
        if self._window is not None:
            with contextlib.suppress(DeviceError):
                self._before = WindowReader(self._host()).windows(self._pid(self._target_app()))
                self._before_until = time.monotonic() + _NEW_WINDOW_S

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
        with Image.open(io.BytesIO(png)) as whole:
            image = _sheet_part(whole, read, host.box(read.window)) if read.sheet else whole
            if image is None:
                return b""
            if image.size != size or read.sheet:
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
            for node in macos_tree.app_nodes(raw_nodes)
            if not authentication or node.get("ax_role") == "AXButton"
        ]
        if prompt is None:
            # Never offer, name a screen after or press a control the window does not show.
            nodes = drawn_nodes(nodes, png, geometry, self._read_caption)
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
        self.window_title = ""  # this read does not say it, and an older one may be wrong
        self.read_was_cut = any(
            value is True for value in (data.get("truncation") or {}).values()
        )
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
            focus_role=str(focus["role"]) if isinstance(focus, dict) and focus.get("role") else None,
            focus=macos_tree.focus_rect(focus),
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
        return ScreenImage(
            png, width=size[0], height=size[1], logical_width=observed.window[2]
        )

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
            self._refuse_private(observed)
        return observed

    def _gesture_frame(self, *, click: bool = False) -> _Observation:
        """The window for input that AuA aims itself, so Peekaboo need not read it again."""
        observed = self._current()
        if observed.direct is None:
            return self._input_frame()
        self._refuse_private(observed, click=click)
        return observed

    @staticmethod
    def _refuse_private(observed: _Observation, *, click: bool = False) -> None:
        # A click types nothing, and it is the way out of a password field.
        if (
            observed.prompt is not None
            and _bundle(observed.prompt.owner) in PASSWORD_PROMPT_OWNERS
        ) or not click and any(n.get("is_focused") and macos_tree.is_secure(n) for n in observed.elements):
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

    def _field_around(self, observed: _Observation, x: int, y: int) -> dict[str, Any] | None:
        """The text field whose middle this is. Text, a link or a button in it is not what was meant."""
        px, py = observed.geometry.to_native((x, y))
        found = [
            node for node in observed.elements
            if node.get("ax_role") in FIELD_ROLES and node.get("is_actionable")
            and (rect := macos_tree.native_rect(node)) is not None
            and abs((rect[0] + rect[2]) / 2 - px) <= 1 and abs((rect[1] + rect[3]) / 2 - py) <= 1
        ]
        if len(found) > 1 and observed.direct is not None:
            # A search box and the text field in it are one field to the eye.
            found.sort(key=lambda node: node["bounds"]["width"] * node["bounds"]["height"])
            if all(self._inside(observed, found[0], other) for other in found[1:]):
                return found[0]
        return found[0] if len(found) == 1 else None

    def _inside(self, observed: _Observation, node: dict[str, Any], holder: dict[str, Any]) -> bool:
        """Whether one control is a part of the other, and not something that lies over it."""
        read = observed.direct
        assert read is not None
        return self._within(read.refs[str(node["id"])], read.refs[str(holder["id"])])

    def _within(self, look: Any, holder: Any) -> bool:
        host = self._host()
        for _ in range(30):
            if look is None or host.same(look, holder):
                return look is not None
            look = host.get(look, "AXParent")
        return False

    def _hidden_at(self, observed: _Observation, node: dict[str, Any], x: int, y: int) -> bool:
        """Whether the app says that something apart from ``node`` lies on top at this point."""
        read = observed.direct
        assert read is not None
        top = self._host().at(read.pid, observed.geometry.to_native((x, y)))
        ref = read.refs[str(node["id"])]
        return (
            top is not None and not self._other_window(read, top)
            and not self._within(top, ref) and not self._within(ref, top)
        )

    def _window_point(self, observed: _Observation, x: int, y: int) -> str:
        native_x, native_y = observed.geometry.to_native((x, y))
        return f"{native_x - observed.window[0]:.0f},{native_y - observed.window[1]:.0f}"

    def _check_point(self, observed: _Observation, x: int, y: int) -> None:
        width, height = observed.geometry.canonical_size
        if not (0 <= x < width and 0 <= y < height):
            raise UsageError("Point outside the current Mac window.", code="unsafe_action_target")
        px, py = observed.geometry.to_native((x, y))

        def holds(node: dict[str, Any]) -> bool:
            rect = macos_tree.native_rect(node)
            return rect is not None and rect[0] <= px <= rect[2] and rect[1] <= py <= rect[3]

        # Finder calls the list around its icons disabled, though every icon in it works.
        works = any(
            node.get("is_enabled") is True and node.get("ax_role") not in _BOXES and holds(node)
            for node in observed.elements
        )
        for node in observed.elements:
            secure = macos_tree.is_secure(node)
            if not secure and (
                node.get("is_enabled") is not False or (works and node.get("ax_role") in _BOXES)
            ):
                continue
            if holds(node) or (secure and macos_tree.native_rect(node) is None):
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
        if observed.direct is not None:
            seen = self._gesture_frame(click=True) if observed.prompt is None else observed
            if self._cursor_by_mouse(seen, self._resolved(seen, element)):
                return x, y
        observed = self._input_frame(button=True)
        node = self._resolved(observed, element)
        if node.get("ax_role") in FIELD_ROLES and macos_scroll.covered(
            observed.geometry.to_native((x, y)), node, observed.elements
        ):
            raise _under_another()  # a field is clicked, and that lands on what lies over it
        self._check_prompt_button(observed, node)
        self._send(observed, "click", "--on", str(node["id"]))
        return x, y

    def _cursor_by_mouse(self, observed: _Observation, node: dict[str, Any]) -> bool:
        """Click into a field that took no cursor when asked, as Qt's do. False when it is no such field."""
        if (
            observed.direct is None or observed.prompt is not None
            or node.get("ax_role") not in FIELD_ROLES
        ):
            return False
        host, ref = self._host(), observed.direct.refs[str(node["id"])]
        if in_page(host, ref):
            return False
        x, y = observed.geometry.to_canonical(self._free_spot(observed, node))
        if not self._mouse(observed, round(x), round(y), 1):
            return False
        if until(lambda: host.get(ref, "AXFocused"), 1.0):
            return True
        raise InterruptedInputError(
            "The field was clicked, but the app did not say that the cursor is in it.",
            hint="Check the current window before continuing. Do not repeat the action.",
        )

    def _free_spot(self, observed: _Observation, node: dict[str, Any]) -> tuple[float, float]:
        """A place in this field where a click reaches the field and not a link in it or a box over it."""
        read, rect = observed.direct, macos_tree.native_rect(node)
        if read is None or rect is None:
            raise _under_another()
        left, top, right, bottom = rect
        ref, middle = read.refs[str(node["id"])], ((left + right) / 2, (top + bottom) / 2)
        for point in (
            middle, (right - 5, middle[1]), (middle[0], bottom - 5), (right - 5, bottom - 5), (left + 5, bottom - 5)
        ):
            above = self._host().at(read.pid, point)
            if above is not None and self._other_window(read, above):
                above = None
            in_field = above is not None and self._within(above, ref)
            if above is not None and not in_field and not self._within(ref, above):
                raise _under_another()
            inner = [
                other for other in observed.elements
                if other is not node and other.get("is_actionable")
                and (box := macos_tree.native_rect(other)) is not None
                and box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]
            ]
            if any(self._inside(observed, other, node) for other in inner):
                continue  # its own link or button
            if not in_field and any(not self._inside(observed, node, other) for other in inner):
                raise _under_another()
            return point
        raise _under_another()

    def _other_window(self, read: Any, found: Any) -> bool:
        """Whether this belongs to another window of the app, which says nothing about this one."""
        host = self._host()
        window = host.get(found, "AXWindow")
        return window is not None and not host.same(window, read.window)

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

    def show_item_menu(self, element: Element) -> None:
        observed = self._gesture_frame()
        read = observed.direct
        if read is None:
            raise DeviceError("item menus need direct Mac access", code="unsupported_capability")
        host = self._host()
        # Text and rows have menus too, so this does not ask for a control that can be pressed.
        there = [
            read.refs[str(node["id"])] for node in observed.elements
            if macos_tree.canonical_bounds(node, observed.geometry) == element.bounds
            and not macos_tree.is_secure(node)
        ]
        with_menu = [ref for ref in there if "AXShowMenu" in host.actions(ref)]
        if not with_menu:
            raise UsageError("this item has no menu of its own", code="unsafe_action_target")
        self._acted()
        error = host.perform(with_menu[0], "AXShowMenu")
        # An app that shows a menu is busy with it and often cannot answer.
        if error not in (0, _CANNOT_COMPLETE):
            raise DeviceError("The app did not open a menu for this item.", code="no_change")

    def adjust(self, element: Element, value: float) -> None:
        observed = self._gesture_frame()
        self._adjust(observed, self._resolved(observed, element), value)

    def _adjust(self, observed: _Observation, node: dict[str, Any], value: float) -> None:
        if observed.direct is None or node.get("ax_role") not in {"AXSlider", "AXIncrementor", "AXStepper"}:
            raise UsageError("only a slider or a stepper takes a number", code="unsafe_action_target")
        host, ref = self._host(), observed.direct.refs[str(node["id"])]
        low, high = host.get(ref, "AXMinValue"), host.get(ref, "AXMaxValue")
        if (low is not None and value < low) or (high is not None and value > high):
            raise UsageError(f"{node.get('label') or 'this control'} goes from {low:g} to {high:g}")
        self._acted()
        if in_page(host, ref):
            stands = set_number(host, observed.direct.pid, ref, float(value))

            def now() -> Any:
                return stands
        else:
            host.set(ref, "AXValue", value)

            def now() -> Any:
                return host.get(ref, "AXValue")

        span = float(high) - float(low) if low is not None and high is not None else 0.0
        # A slider with stops settles on the nearest one. Half a stop, or a hundredth of its way.
        step = float(host.get(ref, "AXValueIncrement") or 0)
        near = max(step / 2, span / 100, 1e-6)
        if node.get("ax_role") != "AXSlider" and in_page(host, ref):
            near = 1e-6  # a number box holds exactly what it is given
        if not until(lambda: now() is not None and (
            abs(float(now()) - value) <= near or in_page(host, ref) and same_number(float(now()), value)
        ), 1.0):
            raise DeviceError(f"It stands at {now()}, not {value}.", code="no_change")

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
        # A page can draw its own list and call it a combo box. It opens when it is pressed.
        drawn = role == "AXComboBox" and "AXPress" in host.actions(ref) and in_page(host, ref)
        if drawn:
            host.set(ref, "AXFocused", True)
        elif role in {"AXRow", "AXTextField", "AXTextArea", "AXComboBox"}:
            wanted = "AXSelected" if role == "AXRow" else "AXFocused"
            if wanted == "AXFocused":
                host.set(read.window, "AXMain", True)
            self._acted()
            host.set(ref, wanted, True)

            def taken() -> bool:
                if host.get(ref, wanted):
                    return True
                if read.pid not in host.pages:
                    return False
                host.touch(read.pid, host.pages[read.pid])  # a covered page has not reported it yet
                return bool(host.get(ref, wanted))

            return bool(until(taken, 0.4))
        if "AXPress" not in host.actions(ref):
            return False
        if self._window is not None:
            host.set(self._window, "AXMain", True)
            self._expect_windows()
        self._acted()
        app = host.application(read.pid)

        def shape() -> tuple[int, int] | None:
            windows = host.get(app, "AXWindows")
            if windows is None:
                return None  # The app does not answer, which says nothing about the press.
            return len(windows), len(host.children(ref)) + sum(
                len(host.children(window)) for window in windows
            )

        before, focus = shape(), host.get(app, "AXFocusedUIElement")

        def moved() -> bool:
            """The cursor went to another place, as when a search button opens its field."""
            now = host.get(app, "AXFocusedUIElement")
            return (
                not host.same(now, focus) and not host.same(now, ref)
                # Within this one window. Otherwise the window itself came forward, which says nothing.
                and all(host.same(host.get(one, "AXWindow"), read.window) for one in (focus, now) if one is not None)
                and None not in (focus, now)
            )

        error = host.perform(ref, "AXPress")
        if error in (0, _INVALID_ELEMENT):
            # A button that closes its own window is gone before it can answer.
            return True
        if error in _NOT_OFFERED:
            return False  # Nothing was pressed, so a click may stand in.
        if before is not None and until(lambda: shape() not in (before, None) or moved(), 1.0):
            return True  # A menu or dialog that keeps the app busy, or a new focus, is the answer.
        # Some views report an error for a press they do perform. A second one could undo it.
        raise InterruptedInputError(
            "The press was sent, but the app did not confirm it.",
            hint="Check the current window before continuing. Do not repeat the action.",
        )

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

    def mouse_click(self, element: Element, x: int, y: int) -> tuple[int, int]:
        """Click one plain button in the window as the mouse would, without moving the pointer."""
        observed = self._gesture_frame()
        node = macos_tree.resolve_target(
            observed.elements, element, observed.geometry, system=False, sheet=observed.sheet
        )
        rect = macos_tree.native_rect(node) if node is not None else None
        window = _edges(observed.window)
        if (
            node is None
            or rect is None
            or node.get("ax_role") != "AXButton"
            or observed.pid is None
            or observed.window_id is None
        ):
            raise UsageError(
                "A mouse click needs one enabled, plain button.",
                code="unsafe_action_target",
                hint="No input was sent. Tap this control without the mouse option.",
            )
        point = ((rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2)
        if not (
            window[0] <= point[0] < window[2] and window[1] <= point[1] < window[3]
        ) or macos_scroll.covered(point, node, observed.elements):
            raise UsageError(
                "The middle of this button is outside the window or under another control.",
                code="unsafe_action_target",
                hint="No input was sent. Bring the button into view first.",
            )
        self._check_point(observed, *map(round, observed.geometry.to_canonical(point)))
        self._acted()
        refusal = self._tools.mouse_click(
            pid=observed.pid,
            window_id=observed.window_id,
            screen=point,
            window=(point[0] - observed.window[0], point[1] - observed.window[1]),
        )
        if refusal is not None:
            raise DeviceError(
                f"No mouse click was sent: {refusal}",
                code="input_not_sent",
                hint="Look at the window again before you retry.",
            )
        return x, y

    def _click(self, x: int, y: int, *extra: str) -> None:
        current = self._current()
        if current.direct is not None and not extra:
            self._check_point(current, x, y)
            node = at = self._element_at(current, x, y)
            field = self._field_around(current, x, y)
            if field is not None and (
                at is None or self._inside(current, at, field) or self._inside(current, field, at)
            ):
                node = field
            elif field is not None and self._aimed_at is not None:
                raise _under_another()
            elif at is not None and self._aimed_at is None and (
                at.get("ax_role") in FIELD_ROLES
                and not in_page(self._host(), current.direct.refs[str(at["id"])])
                or self._hidden_at(current, at, x, y)
            ):
                # What is seen there may be missing from the app's own list. A click lands on it, and
                # in a field it puts the cursor there.
                node = at = None
            if node is not None and self._press_direct(current, node):
                return
            if node is not None and node is field:
                again = self._gesture_frame(click=True)
                same = self._field_around(again, x, y)
                if same is not None and self._cursor_by_mouse(again, same):
                    return
            if node is not at:
                raise DeviceError(
                    "The text field did not take the cursor. Nothing was pressed.", code="input_not_sent",
                    hint="Read the screen again, then try once more.",
                )
            if node is None and self._mouse(self._gesture_frame(click=True), x, y, 1):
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
        self._clicked_at = self._current().geometry.to_native((x, y))
        self._click(x, y)

    def click_field(self, x: int, y: int) -> None:
        self._aimed_at = self._current().geometry.to_native((x, y))
        try:
            self.click(x, y)
        finally:
            self._aimed_at = None

    def click_once(self, x: int, y: int) -> None:
        self._click(x, y)

    def double_click(self, x: int, y: int) -> None:
        if not self._mouse(self._gesture_frame(), x, y, 2):
            self._click(x, y, "--double")

    def _mouse(self, observed: _Observation, x: int, y: int, clicks: int) -> bool:
        """Click a point of the window without moving the pointer. False when Peekaboo must."""
        if observed.direct is None or observed.pid is None or observed.window_id is None:
            return False
        self._check_point(observed, x, y)
        point = observed.geometry.to_native((x, y))
        self._expect_windows()
        self._acted()
        host = self._maybe_host()
        front = host.front() if host is not None else None
        refusal = self._tools.mouse_click(
            pid=observed.pid, window_id=observed.window_id, screen=point,
            window=(point[0] - observed.window[0], point[1] - observed.window[1]), clicks=clicks,
        )
        if refusal is not None:
            raise DeviceError(
                f"No click was sent: {refusal}", code="input_not_sent",
                hint="Look at the window again before you retry.",
            )
        if host is not None:
            self._watch_front(front, _MENU_WATCH_S)  # Finder comes forward when a folder opens
        return True

    def long_click(self, x: int, y: int, duration_ms: int = 600) -> None:
        del duration_ms  # Peekaboo holds a long press for its own fixed 1.2 s
        observed = self._input_frame()
        self._check_point(observed, x, y)
        self._watching = None  # this one needs the front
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
        try:
            self._send(
                observed,
                "scroll",
                "--direction",
                direction,
                "--amount",
                "1",
                *self._scroll_target(observed, x1, y1),
            )
        except InterruptedInputError:
            raise
        except DeviceError as exc:
            # Refused before anything was sent. A wheel gesture over the same distance is the
            # nearest thing to this swipe, unless it would turn a control under the pointer.
            if (
                exc.code != "peekaboo_failed"
                or observed.pid is None
                or observed.window_id is None
                or macos_scroll.changes_value_at(start, observed.elements)
                or self._tools.wheel(
                    pid=observed.pid,
                    window_id=observed.window_id,
                    screen=start,
                    window=(start[0] - observed.window[0], start[1] - observed.window[1]),
                    dx=round(dx),
                    dy=round(dy),
                )
                is not None
            ):
                raise

    # -- the page in a browser ------------------------------------------------------------------

    def page_access_needed(self, *, before_link: bool = False) -> dict[str, Any] | None:
        host = self._maybe_host()
        if host is None or not (self._app or before_link):
            return None
        try:
            pid = self._link_browser() if before_link else self._pid(self._target_app())
        except (DeviceError, UsageError):
            return None  # The read that follows reports it.
        bundle = host.bundle_id(pid)
        if not _shows_pages_on_request(bundle):
            return None
        # A screen reader may have asked already. Then it is not AuA's to switch off.
        if host.get(host.application(pid), _PAGE_ACCESS) is not False:
            return None
        return {"process": pid, "app": bundle}

    def open_page_access(self, access: dict[str, Any]) -> bool:
        host, pid = self._host(), int(access["process"])
        self._acted()
        host.set(host.application(pid), _PAGE_ACCESS, True)
        return bool(access.get("before_link")) or self._await_page(pid)

    def _await_page(self, pid: int, *, words: int = 0) -> bool:
        """Wait until the browser shows a page, with at least that many texts on it."""
        host = self._host()
        reader = WindowReader(host)

        def page() -> bool:
            try:
                with host.pool():
                    nodes = reader.read(pid, self._window).nodes
            except DeviceError:
                return True  # No window, so there is no page to wait for.
            at = next((i for i, node in enumerate(nodes) if node["ax_role"] == "AXWebArea"), None)
            if at is None:
                return False
            inside = itertools.takewhile(lambda node: node["depth"] > nodes[at]["depth"], nodes[at + 1 :])
            return sum(node["ax_role"] == "AXStaticText" for node in inside) >= words

        return until(page, _PAGE_WAIT_S)

    def close_page_access(self, access: dict[str, Any]) -> bool:
        host, pid = self._host(), int(access["process"])
        # The number may belong to another program by now.
        if host.bundle_id(pid) != access.get("app"):
            return False
        self._acted()
        host.set(host.application(pid), _PAGE_ACCESS, False)
        return True

    # -- scrolling a named container ------------------------------------------------------------

    def list_rows(self, box: Bounds) -> list[ListRow]:
        observed = self._current()
        nodes, read, host = observed.elements, observed.direct, self._maybe_host()
        if read is not None and host is not None:
            # The window read keeps to the rows on show. This list is wanted whole.
            with host.pool():
                whole = WindowReader(host).read(read.pid, read.window, every_row=True)
            self.read_was_cut = whole.partial
            nodes = [macos_tree.public_node(node) for node in macos_tree.app_nodes(whole.nodes)]
        panel = macos_scroll.panel_at(nodes, _edges(observed.window), observed.geometry, box)
        return macos_scroll.list_rows(panel, nodes) if panel is not None else []

    def scroll_container(self, box: Bounds, direction: str, *, percent: int = 70) -> ScrollStep:
        """Scroll one list in the background and prove it from the window read afterwards.

        Apps differ in what they accept, so the ways are tried from the most exact to the least:
        the list's own accessibility scrolling, its scroll bar, a wheel gesture sent to the
        window, then Page Up or Page Down when the focus makes that safe. The next way is only
        tried after a fresh read shows the last one did nothing.
        """
        horizontal = direction in ("left", "right")
        observed = self._gesture_frame()
        window = _edges(observed.window)
        found = macos_scroll.panel_at(observed.elements, window, observed.geometry, box)
        if found is None:
            return ScrollStep(False, evidence="container-unverified", box=box)
        panel = found
        site = (observed.app_id, panel.role, macos_tree.scroll_identity(panel.node), horizontal)
        known = self._scroll_routes.get(site)
        order = _SCROLL_WAYS if observed.direct is None else _DIRECT_SCROLL_WAYS
        ways = sorted(order, key=lambda way: way != known)
        if observed.direct is not None:
            bar = self._scroll_bar(observed, panel, horizontal)
            if bar is not None and (bar[1] >= 1 if direction in ("up", "left") else bar[1] <= 0):
                return ScrollStep(False, evidence="scroll-edge", box=box)
        accepted = False
        self._page_ended = False
        edge: bool | None = None
        for way in ways:
            for attempt in range(_KEY_ATTEMPTS):
                try:
                    if not self._scroll_by(way, observed, panel, direction, percent):
                        break
                except InterruptedInputError:
                    # It may still arrive. Report what is visible and send nothing else.
                    step, observed, _, _ = self._scrolled(observed, panel, direction, way)
                    if step.moved:
                        return step
                    raise
                except DeviceError as exc:
                    if exc.code not in (FOCUS_CHANGED, "peekaboo_failed"):
                        raise
                    # Proven unsent. Prepare it again from what the window shows now.
                    logger.info("%s scrolling was not sent: %s", way, exc.message)
                    observed = self._gesture_frame()
                    again = macos_scroll.same_panel(panel, observed.elements, window)
                    if again is None or _edges(observed.window) != window:
                        return ScrollStep(False, evidence="container-unverified", box=box)
                    panel = again
                    if exc.code == FOCUS_CHANGED or not attempt:
                        continue
                    break
                step, observed, now, edge = self._scrolled(observed, panel, direction, way)
                if way == "into-view" and not step.moved:
                    # The page measured its own move. After a long one no line is left to compare.
                    step = ScrollStep(True, distance=step.distance, evidence=way, box=step.box or box)
                    self._scroll_routes[site] = way
                    return replace(step, via=way)
                if now is None or step.evidence == "container-unverified":
                    return step
                if step.moved:
                    self._scroll_routes[site] = way
                    return replace(step, via=way)
                # A covered page ignores the wheel and keys, so only the page itself knows its end.
                sure = way == known and (panel.role != "AXWebArea" or way == "into-view")
                accepted = accepted or sure or way in ("accessibility", "scroll-bar")
                grown = abs(_area(now.frame) - _area(panel.frame)) > 1.0
                panel = now
                if grown:
                    continue  # more rows loaded meanwhile, so there is something to scroll again
                if edge or (sure and edge is None):
                    return step
                break
        if self._page_ended:
            return ScrollStep(False, evidence="scroll-edge", box=box)
        # The app took the request and nothing changed: a plain "no change". When no way was
        # taken, or the list clearly goes on, that must not read as its end.
        ended = accepted and edge is not False
        return ScrollStep(
            False,
            evidence=None if ended else "container-unverified",
            box=macos_tree.canonical_bounds(panel.node, observed.geometry),
            hint=None
            if ended
            else "The list did not move. This app takes no background scrolling here. Page Up and "
            "Page Down work only while the keyboard focus is in this list or in a text field in "
            "its column.",
        )

    def _scroll_by(
        self,
        way: str,
        observed: _Observation,
        panel: macos_scroll.Panel,
        direction: str,
        percent: int,
    ) -> bool:
        """Send one scroll this way. False means it does not apply here and nothing was sent."""
        horizontal = direction in ("left", "right")
        if way in ("accessibility", "scroll-bar") and observed.direct is not None:
            return self._scroll_direct(way, observed, panel, direction, percent)
        if way in ("accessibility", "scroll-bar"):
            node = (
                panel.node
                if way == "accessibility"
                else macos_scroll.scroll_bar(panel, observed.elements, horizontal=horizontal)
            )
            if node is None or not node.get("id"):
                return False
            toward = {"up": "down", "down": "up", "left": "right", "right": "left"}[direction]
            try:
                self._send(
                    observed, "scroll", "--direction", toward, "--amount", "1", "--on", str(node["id"])
                )
            except InterruptedInputError:
                raise
            except DeviceError as exc:
                if exc.code != "peekaboo_failed":
                    raise
                # Peekaboo confirmed that nothing was sent, so this frame still holds.
                logger.info("%s scrolling is not supported here: %s", way, exc.message)
                self._fresh = True
                return False
            return True
        if way == "into-view":
            if panel.role != "AXWebArea" or horizontal or observed.direct is None:
                return False
            read = observed.direct
            self._acted()
            went = scroll_page(self._host(), read.pid, read.window, later=direction == "up")
            self._page_ended = went is False
            return bool(went)
        if way == "wheel":
            point = macos_scroll.wheel_point(panel, observed.elements)
            if point is None or observed.pid is None or observed.window_id is None:
                return False
            left, top, right, bottom = panel.visible
            length = (right - left) if horizontal else (bottom - top)
            distance = max(40, round(length * min(percent, 90) / 100))
            signed = -distance if direction in ("up", "left") else distance
            self._acted()
            refusal = self._tools.wheel(
                pid=observed.pid,
                window_id=observed.window_id,
                screen=point,
                window=(point[0] - observed.window[0], point[1] - observed.window[1]),
                dx=signed if horizontal else 0,
                dy=0 if horizontal else signed,
            )
            self._fresh = refusal is not None
            return refusal is None
        if horizontal:
            return False
        key = "pagedown" if direction == "up" else "pageup"
        if macos_scroll.page_key_reaches(
            panel, observed.elements, _edges(observed.window), observed.focus_role, observed.focus
        ):
            try:
                frame = observed if observed.direct is None else self._input_frame()
                self._send(frame, "press", key)
                return True
            except InterruptedInputError:
                raise
            except DeviceError as exc:
                if exc.code != FOCUS_OUTSIDE:
                    raise
        elif observed.focus_role is not None:
            return False
        # Peekaboo reports no focus at all when it is on a list taller than the window. This
        # list may be the one, and only this list may take the key.
        return self._key_to_list(observed, key, panel) is None

    def _scroll_area(self, observed: _Observation, panel: macos_scroll.Panel) -> Any:
        """The live scroll area that shows this container: itself, or the one around it."""
        read = observed.direct
        assert read is not None
        if panel.role == "AXScrollArea":
            return read.refs.get(str(panel.node.get("id")))
        around = [
            area
            for area in macos_scroll.panels(observed.elements, _edges(observed.window))
            if area.role == "AXScrollArea"
            and area.frame[0] - 4 <= panel.visible[0]
            and panel.visible[2] <= area.frame[2] + 4
            and area.frame[1] < panel.visible[3]
            and panel.visible[1] < area.frame[3]
        ]
        best = min(around, key=lambda area: _area(area.frame), default=None)
        return None if best is None else read.refs.get(str(best.node.get("id")))

    def _scroll_bar(
        self, observed: _Observation, panel: macos_scroll.Panel, horizontal: bool
    ) -> tuple[Any, float, float] | None:
        """The container's scroll bar, where it stands from 0 to 1, and one full view of it."""
        host, area = self._host(), self._scroll_area(observed, panel)
        if area is None:
            return None
        try:
            bar = host.get(area, "AXHorizontalScrollBar" if horizontal else "AXVerticalScrollBar")
            value = None if bar is None else host.get(bar, "AXValue")
            contents: Any = host.get(area, "AXContents") or ()
            view = host.box(area)
            whole = host.box(contents[0]) if len(contents) == 1 else None
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or view is None
                or whole is None
                or host.get(bar, "AXEnabled") is False
            ):
                return None
        except MacAccessError:
            return None
        shown, length = (view[2], whole[2]) if horizontal else (view[3], whole[3])
        rest = length - shown
        return None if rest <= 1 else (bar, float(value), shown / rest)

    def _scroll_direct(
        self,
        way: str,
        observed: _Observation,
        panel: macos_scroll.Panel,
        direction: str,
        percent: int,
    ) -> bool:
        """Move the scroll bar to an exact place, or ask the scroll area for one page."""
        host = self._host()
        horizontal = direction in ("left", "right")
        onward = direction in ("up", "left")
        if way == "scroll-bar":
            found = self._scroll_bar(observed, panel, horizontal)
            if found is None:
                return False
            bar, value, view = found
            step = view * min(percent, 90) / 100
            self._acted()
            host.set(bar, "AXValue", min(1.0, value + step) if onward else max(0.0, value - step))
            return True
        area = self._scroll_area(observed, panel)
        side = ("Right" if onward else "Left") if horizontal else ("Down" if onward else "Up")
        action = f"AXScroll{side}ByPage"
        if area is None or action not in host.actions(area):
            return False
        self._acted()
        # Views report an error for a page they do turn. The next read tells what happened.
        host.perform(area, action)
        return True

    def _key_to_list(
        self, observed: _Observation, key: str, panel: macos_scroll.Panel | None = None
    ) -> str | None:
        """Send a navigation key to a list with the focus. Returns why not, or None when sent."""
        if observed.pid is None or observed.window_id is None:
            return "the window's process is unknown"
        self._acted()
        refusal = self._tools.navigation_key(
            key,
            pid=observed.pid,
            window_id=observed.window_id,
            visible=_edges(observed.window),
            focused_list=None
            if panel is None
            else {"role": panel.role, "left": panel.frame[0], "right": panel.frame[2]},
        )
        self._fresh = refusal is not None
        return refusal

    def _scrolled(
        self, before: _Observation, panel: macos_scroll.Panel, direction: str, way: str = ""
    ) -> tuple[ScrollStep, _Observation, macos_scroll.Panel | None, bool | None]:
        """Read the window again and compare the same list in both frames."""
        window = _edges(before.window)
        horizontal = direction in ("left", "right")
        step = ScrollStep(False)
        after, now, edge = before, None, None
        # A wheel gesture can be applied late, and a list at its end can still be loading. One
        # quiet read is not proof of either.
        pauses: tuple[float, ...] = (_SCROLL_SETTLE_S, _SCROLL_LOAD_S)
        if way == "scroll-bar" and before.direct is not None:
            pauses = (_SCROLL_JUMP_S, *pauses)  # a bar that is set jumps, without an animation
        for pause in pauses:
            time.sleep(pause)
            after = self._observe()
            now = macos_scroll.same_panel(panel, after.elements, window)
            if (
                now is None
                or after.window != before.window
                or after.window_id != before.window_id
                or after.prompt != before.prompt
                or after.sheet != before.sheet
            ):
                return ScrollStep(False, evidence="container-unverified"), after, None, None
            box = macos_tree.canonical_bounds(now.node, after.geometry)
            shift = macos_scroll.travelled(
                panel, before.elements, now, after.elements, horizontal=horizontal
            )
            if shift:
                scale = after.geometry.canonical_size[0] / after.geometry.native_size[0]
                if (shift < 0) != (direction in ("up", "left")):
                    # Something else moved the list, for example the person using the app.
                    unsure = ScrollStep(False, evidence="container-unverified", box=box)
                    return unsure, after, now, None
                step = ScrollStep(True, round(-shift * scale), "scroll-offset", box)
                break
            if macos_scroll.turned_over(panel, before.elements, now, after.elements):
                if panel.frame != panel.visible:
                    # A list that shows where its content is would have moved it. This one was
                    # filled with something else, such as another chat.
                    return ScrollStep(False, evidence="container-unverified", box=box), after, now, None
                step = ScrollStep(True, 0, "content-turnover", box)
                break
            edge = macos_scroll.at_edge(now, window, direction, after.elements)
            step = ScrollStep(False, evidence="scroll-edge" if edge else None, box=box)
        return step, after, now, edge

    def _scroll_target(self, observed: _Observation, x: int, y: int) -> tuple[str, str]:
        container = self._element_at(observed, x, y, scrollable=True)
        if container is not None and container.get("id"):
            return ("--on", str(container["id"]))
        return ("--at", self._window_point(observed, x, y))

    def _hands(self) -> tuple[Typist, int, Any] | None:
        """AuA's own keys for the window it just read, or None when Peekaboo must send them."""
        observed = self._gesture_frame()
        if observed.direct is None:
            return None
        self._acted()
        return Typist(self._host()), observed.direct.pid, observed.direct.window

    def input_text(self, x: int, y: int, text: str, *, clear: bool = True, submit: bool = False) -> None:
        if self._fill_control(x, y, text, submit=submit):
            return
        self._aimed_at = self._current().geometry.to_native((x, y))
        try:
            super().input_text(x, y, text, clear=clear, submit=submit)
        finally:
            self._aimed_at = None

    def _fill_control(self, x: int, y: int, text: str, *, submit: bool) -> bool:
        """Fill in a number box or a date field, which hold no text to type over."""
        observed = self._gesture_frame()
        point, read = observed.geometry.to_native((x, y)), observed.direct
        if read is None:
            return False
        aimed: dict[str, dict[str, Any]] = {}
        for node in observed.elements:
            rect = macos_tree.native_rect(node)
            if rect and abs((rect[0] + rect[2]) / 2 - point[0]) <= 2 and abs((rect[1] + rect[3]) / 2 - point[1]) <= 2:
                aimed.setdefault(str(node.get("ax_role")), node)
        # The middle part of a date can sit in the middle of the whole field, which is what was meant.
        role = next((name for name in ("AXDateField", "AXTimeField", "AXIncrementor") if name in aimed), None)
        if role is None:
            return False
        node, host = aimed[role], self._host()
        ref = read.refs[str(node["id"])]
        if role in DATE_ROLES and not in_page(host, ref):
            return False
        self._check_point(observed, x, y)
        if submit:
            raise UsageError(
                "This field is not confirmed with Return. Nothing was typed.",
                code="unsafe_action_target", hint="Fill it in without submit, then tap the button.",
            )
        if role in DATE_ROLES:
            self._acted()
            Typist(host).fill_date(read.pid, read.window, ref, text)
            return True
        if not re.fullmatch(r"-?\d+(\.\d+)?", text.strip()):
            raise UsageError(f"{node.get('label') or 'this field'} takes a number, not {text!r}")
        self._adjust(observed, node, float(text))
        return True

    def _check_cursor(self, hands: tuple[Typist, int, Any] | None) -> None:
        """After a click into a field, the cursor must be there. Else the text lands elsewhere."""
        point = self._aimed_at
        if hands is None or point is None:
            return
        host = self._host()

        def there() -> bool:
            focused = hands[0].focus(hands[1], hands[2])
            box = None if focused is None else host.box(focused)
            return box is not None and (
                box[0] - 3 <= point[0] <= box[0] + box[2] + 3 and box[1] - 3 <= point[1] <= box[1] + box[3] + 3
            )

        if not until(there, 0.6):
            raise UsageError(
                "That is not a text field: the cursor did not go there. Nothing was typed.",
                code="unsafe_action_target", hint="Name the field itself, by its id or its label.",
            )

    def send_text(self, text: str, *, clear: bool = True) -> None:
        hands = self._hands()
        self._check_cursor(hands)
        if hands is not None:
            if hands[0].type(hands[1], hands[2], text, clear=clear):
                return
            if hands[0].field(hands[1], hands[2]) is None:
                raise UsageError(
                    "The cursor is not in a text field. Nothing was typed.",
                    code="unsafe_action_target", hint="Name the field, by its id or its label.",
                )
            if any(ord(char) < 32 for char in text):
                raise UsageError(
                    "This field takes no line breaks from AuA, because a line break can send a message.",
                    code="unsafe_action_target",
                    hint="Nothing was typed. Type one line, or ask the user to add the breaks.",
                )
        observed = self._input_frame()
        args = [text, "--accept-dispatched"]
        if clear:
            args.append("--clear")
        self._send(observed, "type", *args)

    def clear_text(self) -> None:
        hands = self._hands()
        self._aimed_at, self._clicked_at = self._clicked_at, None
        try:
            self._check_cursor(hands)
        finally:
            self._aimed_at = None
        if hands is not None:
            if hands[0].field(hands[1], hands[2]) is None:
                raise UsageError(
                    "The cursor is not in a text field. Nothing was deleted.",
                    code="unsafe_action_target", hint="Name the field, by its id or its label.",
                )
            typist, pid, window = hands
            host = self._host()
            web = in_page(host, typist.field(pid, window))
            if web:
                typist.await_user(pid)
            if web and host.front() != pid:
                with host.in_front(pid, window) as front:
                    if front.ready:
                        front.leave_to_user()
                        if typist.clear(pid, window):
                            return
                raise DeviceError("The field was not emptied.", code="input_not_sent",
                                  hint="Type the new text instead; it replaces the old one.")
            if typist.clear(pid, window):
                return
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
        return self._press_key(key_chord(key))

    def _page_window(self, box: Bounds) -> tuple[MacHost, int, Any] | None:
        """The window whose web page is the container at *box*, when it is one."""
        observed, host = self._gesture_frame(), self._maybe_host()
        read = observed.direct
        if read is None or host is None or read.pid not in host.pages:
            return None
        panel = macos_scroll.panel_at(observed.elements, _edges(observed.window), observed.geometry, box)
        if panel is None or panel.role != "AXWebArea":
            return None
        return host, read.pid, read.window

    def reveal(
        self, words: str, box: Bounds, *, match: MatchMode, ignore_case: bool, later: bool
    ) -> bool | None:
        found = self._page_window(box)
        if found is None or match not in (MatchMode.contains, MatchMode.exact):
            return None
        self._acted()
        return reveal(*found, words, exact=match is MatchMode.exact, ignore_case=ignore_case, later=later)

    def reveal_end(self, box: Bounds, *, later: bool) -> bool:
        found = self._page_window(box)
        if found is None:
            return False
        self._acted()
        return reveal_end(*found, later=later)

    def choose_in_page(self, element: Element, choice: str) -> bool:
        observed = self._gesture_frame()
        node = self._resolved(observed, element)
        if observed.direct is None or node.get("ax_role") != "AXPopUpButton":
            return False
        host, read = self._host(), observed.direct
        control = read.refs[str(node["id"])]
        if not in_page(host, control):
            return False
        wanted = choice.strip().casefold()

        def chosen() -> bool:
            return str(host.get(control, "AXValue") or "").strip().casefold() == wanted

        if chosen():
            return True
        if host.front() == read.pid and not until(lambda: host.idle_seconds() >= 1.0, 8.0):
            raise DeviceError(
                "The user is typing in this browser right now. Nothing was chosen.",
                code="macos_user_busy", hint="Try again in a moment.",
            )
        self._acted()
        typist = Typist(host)
        # The browser keeps the choices to itself, but typing the name of one picks it.
        with host.in_front(read.pid, read.window) as front:
            host.set(control, "AXFocused", True)
            app = host.application(read.pid)
            if front.ready and until(lambda: host.same(host.get(app, "AXFocusedUIElement"), control), 0.6):
                front.leave_to_user()
                for letter in choice.strip():  # a list listens to one letter at a time
                    typist.letters(read.pid, letter)
                    time.sleep(0.02)
                if until(chosen, 1.0):
                    return True
        raise UsageError(
            f"it stands at {host.get(control, 'AXValue')!r} and did not take {choice!r}", code="no_change",
            hint="Use the exact words of the choice, or `--platform chrome` for this form.",
        )

    def _press_in_page(self, hands: tuple[Typist, int, Any], chord: str) -> bool:
        """A browser page takes keys only in the front, so it gets the front for that moment."""
        host, (typist, pid, window) = self._host(), hands
        focused = typist.focus(pid, window)
        # A covered browser forgets where its cursor is, for example in its own find bar. Escape and
        # Tab may go to a place that is only known once it is in front. Return could send something.
        lost = focused is None and pid in host.pages and chord in {"escape", "tab"}
        if host.front() == pid or not (lost or in_page(host, focused) and typist.takes(focused, chord)):
            return False

        def there() -> bool:
            now = typist.focus(pid, window, bars=lost)
            return now is not None and (lost or in_page(host, now))

        with host.in_front(pid, window) as front:
            if front.ready and until(there, 0.5):
                front.leave_to_user()
                if typist.press(pid, window, chord, bars=lost):
                    time.sleep(0.05)
                    return True
        raise DeviceError(
            "The browser did not come to the front, and a page takes no keys behind other windows.",
            code="input_not_sent", hint="No key was sent. Tap a button of the page instead.",
        )

    def _press_key(self, chord: str) -> str | None:
        if "+" in chord:
            held, key = split_chord(chord)
            if "cmd" in held and key in {"q", "delete", "forward delete", "return"}:
                raise UsageError(
                    f"{chord} can quit, delete or send, and no menu item of this app says which",
                    code="destructive_step_refused",
                    hint="Run the menu command by name, or tap the button.",
                )
        self._expect_windows()
        hands = self._hands() if plain_key(chord) else None
        if chord in {"cmd+up", "cmd+down"}:
            # In a long text the field is larger than its window, and Peekaboo then sends no key.
            typist = self._hands()
            if typist is not None and typist[0].to_edge(*typist[1:], end=chord == "cmd+down"):
                return None
        if hands is not None and self._press_in_page(hands, chord):
            return None
        if hands is not None and hands[0].press(hands[1], hands[2], chord):
            return None
        seconds = self._press_shortcut(chord)
        if seconds is not None:
            return chord + self._front_note(seconds)
        attempts = _KEY_ATTEMPTS if chord in NAVIGATION_KEYS else 1
        for left in reversed(range(attempts)):
            observed = self._input_frame()
            try:
                self._send(observed, "press", chord)
                return None
            except InterruptedInputError:
                # The key may have arrived. A second one would move twice.
                raise
            except DeviceError as exc:
                if exc.code == FOCUS_OUTSIDE and chord in NAVIGATION_KEYS:
                    refusal = self._key_to_list(observed, chord)
                    if refusal is None:
                        return None
                    exc.hint = f"No key was sent: {refusal}."
                if exc.code != FOCUS_CHANGED or not left:
                    raise
                # Proven unsent. The new focus must still be a place where this key only moves.
                if self._input_frame().focus_role in macos_scroll.VALUE_ROLES:
                    raise
                logger.info("focus changed before %s was sent; trying again", chord)
        return None

    def _press_shortcut(self, chord: str) -> float | None:
        """A shortcut that is in no menu. Only an app in front listens to those."""
        held, key = split_chord(chord)
        host = self._maybe_host()
        if (
            host is None or key in NAVIGATION_KEYS | {"up", "down", "left", "right"}
            or not {"cmd", "ctrl"} & held
        ):
            return None
        observed = self._current()
        read = observed.direct
        if read is None or observed.sheet or observed.prompt is not None or host.front() == read.pid:
            return None
        frame = self._input_frame()  # read first, so that the app is in front only for the key
        with host.in_front(read.pid, read.window) as front:
            focused = host.get(host.application(read.pid), "AXFocusedWindow")
            if not front.ready or not host.same(focused, read.window):
                raise DeviceError(
                    "The app did not come to the front, and it takes this shortcut nowhere else.",
                    code="input_not_sent", hint="No key was sent. Tap the button for it instead.",
                )
            # An app that has just come forward may need a moment to say where its cursor is.
            app = host.application(read.pid)
            until(lambda: host.get(app, "AXFocusedUIElement") is not None, 0.5)
            front.leave_to_user()
            self._send(frame, "press", chord)
            time.sleep(0.05)
        return front.seconds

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
        self._expect_windows()
        front = self._host().front()
        try:
            seconds = self._menu_bar().press(item, window)
        finally:
            # Also when the app did not confirm: a dialog that keeps it busy may bring it forward.
            self._watch_front(front, _MENU_WATCH_S)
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
        self._app, self._window, self._before, self._held = app, window, None, False

    def find_app(self, name: str) -> str:
        """The id of the app that ``name`` loosely names."""
        bound = _bundle(name) == _bundle(self._app)
        if process_id(name) is not None or (bound and "." in name) or self._maybe_host() is None:
            return name
        try:
            app = self._apps().find(name)
        except AuaError:
            if bound:  # AuA already works in it, so its name was good enough
                return name
            raise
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
        if (path := _path_of(target)) is not None:
            return self._open_path(path)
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
            "so the user takes it from here.", observe=False, user_only=True,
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
        name = os.path.basename(path)
        return Opened(f"{title} in Finder" + (
            "" if folder == path else
            f', at {name}. The file is shown, not opened. To open it, name the app: `do "open {path} in APP"`'
        ))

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
            "" if not web or _shows_pages_on_request(app.bundle_id) else
            ". Fill in forms with `aua --platform web` or `--platform chrome`"
        ))

    def _link_browser(self) -> int:
        """The browser an address goes to: the one in use, or the user's default."""
        bound = self._app_id(self._app) if self._app else ""
        if self._app and (_shows_pages_on_request(bound) or _shows_pages_on_request(
            self._host().bundle_id(self._pid(self._app))
        )):
            return self._pid(self._app)
        browsers = [
            app for app in self._apps().openers("https://example.com") if _shows_pages_on_request(app.bundle_id)
        ]
        if not browsers:
            raise UsageError("no Chromium browser is installed", code="macos_app_missing")
        app = browsers[0]
        copies = next((a.pids for a in self._apps().running() if a.app_id == app.app_id), ())
        if not copies:
            raise DeviceError(
                f"{app.name} is not running.", code="no_target",
                hint=f"Open it first: `aua --platform macos open-and-analyze \"{app.name}\"`.",
            )
        return copies[0] if len(copies) == 1 else self._tools.own_process(app.app_id)

    def open_link_in(self, uri: str, profile: str) -> Opened:
        host, target = self._host(), uri.strip()
        if (path := _path_of(target)) is not None:
            return self._open_file_in(path, profile)
        if _WEB_ADDRESS.fullmatch(target):
            target = f"https://{target}"
        if not re.match(r"https?://[^\s]+$", target, re.IGNORECASE):
            raise UsageError(
                "only a web address opens in a browser profile, and only a file or folder in an app",
                hint="Give a file its full path.",
            )
        pid = self._link_browser()
        front = host.front()
        window, name = BrowserWindows(host, pid).open(target, profile)
        self._bind(f"PID:{pid}", window)
        if host.get(host.application(pid), _PAGE_ACCESS):
            self._await_page(pid, words=3)
        self._give_back(front)
        return Opened(f"{target} in a new window of {name}")

    def _open_file_in(self, path: str, name: str) -> Opened:
        """Open a document in the app the caller names, in the background."""
        if not os.path.exists(path):
            raise UsageError("that file or folder does not exist", hint="Give its full path.")
        app, host = self._apps().find(name), self._host()
        self._refuse_denied(app)
        if path.endswith(".app") or app.bundle_id.casefold() in _RUNS_FILES:
            raise UsageError(
                "that would run the file, not open it", code="app_not_allowed",
                hint="Name an app that shows or edits it.",
            )
        if len(app.pids) > 1:
            raise DeviceError(
                f"{len(app.pids)} copies of {app.name} are running, and macOS would pick one itself.",
                code="macos_app_ambiguous", hint="Choose a window with `app window TITLE` and open it there.",
            )
        if _shows_pages_on_request(app.bundle_id):
            return self._open_url(Path(path).as_uri(), app.bundle_id)
        front = host.front()
        self._open("-g", "-a", app.path, path)
        self._bind(app.app_id)
        reader, file = WindowReader(host), os.path.basename(path)

        def showing() -> Any:
            """The window of this very file. The app may show other documents already."""
            try:
                windows = reader.windows(self._pid(self._target_app()))
            except DeviceError:
                return None  # Still starting.
            return next((w for w in windows if _shows_file(host, w, path)), None)

        window = until(showing, _DOCUMENT_S)
        self._give_back(front)
        if window is None:
            raise DeviceError(
                f"{app.name} was asked to open {file}, but no window of it names that file.",
                code="macos_no_window",
                hint="Do not open it again. Read the app first: it may ask something or still be loading.",
            )
        self._bind(app.app_id, window)
        return Opened(f"{file} in {app.name}")

    def _give_back(self, front: int | None) -> None:
        """Some apps come forward by themselves. Return the front to the app that had it."""
        host = self._host()
        try:
            pid = self._pid(self._target_app())
        except DeviceError:
            return
        if front is None or front == pid:
            return
        if until(lambda: host.front() == pid, 0.3) and not host.switched():
            host.activate(front)
        self._watch_front(front)

    def _watch_front(self, front: int | None, seconds: float = _FRONT_WATCH_S) -> None:
        """Return the front later too, without holding up the command."""
        host = self._host()
        try:
            pid = self._pid(self._target_app())
        except DeviceError:
            return
        if front is None or front == pid:
            return
        # Browsers can come forward a second or two after they opened. Whoever types then would
        # be typing into the wrong app, so keep watching while the command goes on.
        self._watching = mine = object()  # one watch at a time: this ends an earlier one
        threading.Thread(
            target=_keep_front, args=(host, front, pid, seconds, lambda: self._watching is not mine),
            name="aua-mac-front", daemon=True,
        ).start()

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
            host.front()  # notices when the user is in Spotlight meanwhile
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
        self._watching = None  # it is meant to come forward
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


__all__ = ["DENIED_APPS", "KEYS", "NAVIGATION_KEYS", "MacRuntime", "key_chord"]
