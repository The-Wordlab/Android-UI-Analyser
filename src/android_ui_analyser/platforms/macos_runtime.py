"""Semantic runtime for the Mac: one app window at a time, driven through Peekaboo.

Coordinates arrive from the engine as pixels of the observed window's screenshot and leave as
Peekaboo element ids or window-relative points. Peekaboo acts in the background (Accessibility
presses, process-targeted events), so the user's cursor and front app are left alone.
"""

from __future__ import annotations

import contextlib
import io
import logging
import math
import tempfile
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .. import read_budget
from ..errors import AuaError, DeviceError, InterruptedInputError, UsageError
from ..providers.base import ScreenImage
from ..schema import AppContext, Bounds, Element, MatchMode
from . import macos_scroll, macos_tree
from .geometry import DisplayGeometry
from .ios_tools import png_size
from .macos_panel import FilePanel, PanelAccess
from .macos_tools import FOCUS_CHANGED, FOCUS_OUTSIDE, MacTools, process_id
from .macos_visibility import CaptionReader, drawn_nodes
from .runtime import ListRow, ScrollStep, TargetRuntime

logger = logging.getLogger(__name__)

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
_SCROLL_SETTLE_S = 0.25  # an animated page finishes before the window is read again
_SCROLL_LOAD_S = 0.6  # more rows can still be loading at the end of a list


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
        self._last: _Observation | None = None
        self._fresh = False
        self._pending_tree: _Observation | None = None
        self._confirmed: _Observation | None = None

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
                hint="Set platforms.macos.app or pass package with launch_app=false in session_start.",
            )
        self._app_id(app)
        return app

    def _app_id(self, app: str) -> str:
        """The bundle id or name behind ``app``, refusing agent hosts and terminals."""
        pid = process_id(app)
        names = [app]
        if pid is not None:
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
        self._confirmed = None
        self._pending_tree = None
        self._fresh = False
        app = self._target_app()
        prompt = self._prompt()
        sheet_id: int | None = None
        with tempfile.TemporaryDirectory(prefix="aua-macos-") as tmp:
            path = Path(tmp) / "window.png"
            if prompt is not None:
                data = self._see(("--window-id", str(prompt.window_id)), path)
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
        nodes = macos_tree.name_panel_rows(nodes)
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
        width, height = observed.geometry.canonical_size
        return ScreenImage(
            observed.png, width=width, height=height, logical_width=observed.window[2]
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
        observed = self._input_frame(button=True)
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
        self._check_prompt_button(observed, node)
        if not self._select_panel_row(observed, x, y):
            self._send(observed, "click", "--on", str(node["id"]))
        return x, y

    def _select_panel_row(self, observed: _Observation, x: int, y: int) -> bool:
        """Rows of a file window belong to another process, so a background click misses them."""
        if observed.prompt is not None or not macos_tree.is_open_panel(observed.elements):
            return False
        try:
            # A window picture of a sheet does not say which process owns it.
            pid = observed.pid or int(self._tools.process(self._target_app())["pid"])
            selected = FilePanel(self._panel_access(), pid).select_at(
                *observed.geometry.to_native((x, y))
            )
        except AuaError:
            return False
        if selected:
            self._acted()
        return selected

    def _panel_access(self) -> PanelAccess:
        return PanelAccess()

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
        pid = int(self._tools.process(self._target_app())["pid"])
        self._acted()
        return FilePanel(self._panel_access(), pid).choose(files)

    def mouse_click(self, element: Element, x: int, y: int) -> tuple[int, int]:
        """Click one plain button in the window as the mouse would, without moving the pointer."""
        observed = self._input_frame()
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
        observed = self._input_frame(button=not extra)
        self._check_point(observed, x, y)
        if not extra and self._select_panel_row(observed, x, y):
            return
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

    # -- scrolling a named container ------------------------------------------------------------

    def list_rows(self, box: Bounds) -> list[ListRow]:
        observed = self._current()
        panel = macos_scroll.panel_at(
            observed.elements, _edges(observed.window), observed.geometry, box
        )
        return macos_scroll.list_rows(panel, observed.elements) if panel is not None else []

    def scroll_container(self, box: Bounds, direction: str, *, percent: int = 70) -> ScrollStep:
        """Scroll one list in the background and prove it from the window read afterwards.

        Apps differ in what they accept, so the ways are tried from the most exact to the least:
        the list's own accessibility scrolling, its scroll bar, a wheel gesture sent to the
        window, then Page Up or Page Down when the focus makes that safe. The next way is only
        tried after a fresh read shows the last one did nothing.
        """
        horizontal = direction in ("left", "right")
        observed = self._input_frame()
        window = _edges(observed.window)
        found = macos_scroll.panel_at(observed.elements, window, observed.geometry, box)
        if found is None:
            return ScrollStep(False, evidence="container-unverified", box=box)
        panel = found
        site = (observed.app_id, panel.role, macos_tree.scroll_identity(panel.node), horizontal)
        known = self._scroll_routes.get(site)
        ways = sorted(_SCROLL_WAYS, key=lambda way: way != known)
        accepted = False
        edge: bool | None = None
        for way in ways:
            for attempt in range(_KEY_ATTEMPTS):
                try:
                    if not self._scroll_by(way, observed, panel, direction, percent):
                        break
                except InterruptedInputError:
                    # It may still arrive. Report what is visible and send nothing else.
                    step, observed, _, _ = self._scrolled(observed, panel, direction)
                    if step.moved:
                        return step
                    raise
                except DeviceError as exc:
                    if exc.code not in (FOCUS_CHANGED, "peekaboo_failed"):
                        raise
                    # Proven unsent. Prepare it again from what the window shows now.
                    logger.info("%s scrolling was not sent: %s", way, exc.message)
                    observed = self._input_frame()
                    again = macos_scroll.same_panel(panel, observed.elements, window)
                    if again is None or _edges(observed.window) != window:
                        return ScrollStep(False, evidence="container-unverified", box=box)
                    panel = again
                    if exc.code == FOCUS_CHANGED or not attempt:
                        continue
                    break
                step, observed, now, edge = self._scrolled(observed, panel, direction)
                if now is None or step.evidence == "container-unverified":
                    return step
                if step.moved:
                    self._scroll_routes[site] = way
                    return replace(step, via=way)
                accepted = accepted or way == known or way in ("accessibility", "scroll-bar")
                grown = abs(_area(now.frame) - _area(panel.frame)) > 1.0
                panel = now
                if grown:
                    continue  # more rows loaded meanwhile, so there is something to scroll again
                if edge or (way == known and edge is None):
                    return step
                break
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
                self._send(observed, "press", key)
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
        self, before: _Observation, panel: macos_scroll.Panel, direction: str
    ) -> tuple[ScrollStep, _Observation, macos_scroll.Panel | None, bool | None]:
        """Read the window again and compare the same list in both frames."""
        window = _edges(before.window)
        horizontal = direction in ("left", "right")
        step = ScrollStep(False)
        after, now, edge = before, None, None
        # A wheel gesture can be applied late, and a list at its end can still be loading. One
        # quiet read is not proof of either.
        for pause in (_SCROLL_SETTLE_S, _SCROLL_LOAD_S):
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

    def press(self, key: str) -> None:
        chord = key_chord(key)
        attempts = _KEY_ATTEMPTS if chord in NAVIGATION_KEYS else 1
        for left in reversed(range(attempts)):
            observed = self._input_frame()
            try:
                self._send(observed, "press", chord)
                return
            except InterruptedInputError:
                # The key may have arrived. A second one would move twice.
                raise
            except DeviceError as exc:
                if exc.code == FOCUS_OUTSIDE and chord in NAVIGATION_KEYS:
                    refusal = self._key_to_list(observed, chord)
                    if refusal is None:
                        return
                    exc.hint = f"No key was sent: {refusal}."
                if exc.code != FOCUS_CHANGED or not left:
                    raise
                # Proven unsent. The new focus must still be a place where this key only moves.
                if self._input_frame().focus_role in macos_scroll.VALUE_ROLES:
                    raise
                logger.info("focus changed before %s was sent; trying again", chord)

    # -- apps ---------------------------------------------------------------------------------

    def attach_app(self, app_id: str) -> None:
        self._acted()
        self._last = None
        self._app = app_id.strip()
        self._target_app()

    def launch_app(
        self, app_id: str, *, activity: str | None = None, arguments: Sequence[str] = ()
    ) -> None:
        del activity
        if arguments:
            raise DeviceError(
                "Mac apps are launched without arguments", code="unsupported_capability"
            )
        if _denied(app_id):
            raise DeviceError(f"AuA does not drive {app_id}", code="app_not_allowed")
        selector = ("--bundle-id", app_id) if "." in app_id else (app_id,)
        self._tools.peekaboo("app", "launch", *selector, "--foreground", "--wait-for-window")
        self._app = app_id
        self._acted()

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

    def open_link(self, uri: str, *, package: str | None = None) -> None:
        argv = ["open", "-b", package, uri] if package else ["open", uri]
        result = self._tools.run(*argv, timeout_s=15.0)
        if result.returncode != 0:
            raise DeviceError(f"could not open {uri}: {result.error_text}", code="open_link_failed")
        self._acted()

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
