"""Semantic runtime for the Mac: one app window at a time, driven through Peekaboo.

Coordinates arrive from the engine as pixels of the observed window's screenshot and leave as
Peekaboo element ids or window-relative points. Peekaboo acts in the background (Accessibility
presses, process-targeted events), so the user's cursor and front app are left alone.
"""

from __future__ import annotations

import contextlib
import logging
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import read_budget
from ..errors import DeviceError
from ..providers.base import ScreenImage
from ..schema import AppContext, Bounds, MatchMode
from . import macos_tree
from .geometry import DisplayGeometry
from .ios_tools import png_size
from .macos_tools import MacTools
from .runtime import TargetRuntime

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


class MacRuntime(TargetRuntime):
    """The logged-in Mac session; the observed app is chosen per call."""

    def __init__(
        self,
        tools: MacTools,
        target_id: str,
        *,
        app: str | None = None,
        allow_os_prompts: bool = False,
    ) -> None:
        self.target_id = target_id
        self._tools = tools
        self._app = app
        self._allow_os_prompts = allow_os_prompts
        self._last: _Observation | None = None
        self._fresh = False

    # -- observation ------------------------------------------------------------------------

    def read_deadline(
        self, budget: read_budget.ReadBudget
    ) -> contextlib.AbstractContextManager[None]:
        return read_budget.activate(budget)

    def _frontmost_app(self) -> str | None:
        apps = self._tools.peekaboo("app", "list").get("apps") or []
        active = [app for app in apps if isinstance(app, dict) and app.get("is_active")]
        bundle = str(active[0].get("bundle_id") or "") if active else ""
        return bundle or None

    def _target_app(self) -> str:
        app = self._app or self._frontmost_app()
        if not app:
            raise DeviceError(
                "no Mac app to observe",
                code="no_target",
                hint="Launch one (`aua app launch <bundle-id>`) or set platforms.macos.app.",
            )
        if _bundle(app) in DENIED_APPS:
            raise DeviceError(
                f"AUA does not drive {app}",
                code="app_not_allowed",
                hint="Agents never drive terminals or agent apps. Launch or name the app under "
                "test (`aua app launch <bundle-id>`, or platforms.macos.app).",
            )
        return app

    def _prompt(self) -> _Prompt | None:
        try:
            data = self._tools.peekaboo("dialog", "list", timeout_s=10.0)
        except DeviceError:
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
        args = ("see", *target, "--capture-engine", "classic", "--path", str(path))
        try:
            return self._tools.peekaboo(*args, timeout_s=30.0)
        except DeviceError:
            # Peekaboo drops a frame whose window changed mid-read and asks for one more read.
            return self._tools.peekaboo(*args, timeout_s=30.0)

    def _sheet_window(self, app: str, data: dict[str, Any]) -> int | None:
        """The window of a sheet open on the observed window: pictures leave sheets out."""

        sheets = [
            node
            for node in data.get("ui_elements") or []
            if isinstance(node, dict) and node.get("ax_role") == "AXSheet"
        ]
        rect = macos_tree.native_rect(sheets[0]) if sheets else None
        if rect is None:
            return None
        windows = self._tools.peekaboo("window", "list", "--app", app, timeout_s=10.0).get(
            "windows"
        )
        for window in windows or []:
            bounds = window.get("bounds") or {}
            edges = (
                bounds.get("x", 0),
                bounds.get("y", 0),
                bounds.get("x", 0) + bounds.get("width", 0),
                bounds.get("y", 0) + bounds.get("height", 0),
            )
            window_id = window.get("window_id")
            if isinstance(window_id, int) and all(
                abs(a - b) <= 4 for a, b in zip(edges, rect, strict=True)
            ):
                return window_id
        return None

    def _observe(self) -> _Observation:
        prompt = self._prompt()
        app = None if prompt else self._target_app()
        sheet_id: int | None = None
        with tempfile.TemporaryDirectory(prefix="aua-macos-") as tmp:
            path = Path(tmp) / "window.png"
            if prompt is not None:
                data = self._see(("--window-id", str(prompt.window_id)), path)
            else:
                data = self._see(("--app", str(app)), path)
                sheet_id = self._sheet_window(str(app), data)
                if sheet_id is not None:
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
        (x, y), (width, height) = logical
        window = (float(x), float(y), float(width), float(height))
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
        self._last = _Observation(
            snapshot_id=str(data.get("snapshot_id") or ""),
            pid=receipt.get("pid") if isinstance(receipt.get("pid"), int) else None,
            window_id=window_id if isinstance(window_id, int) else None,
            app_id=prompt.owner if prompt else app,
            window=window,
            elements=[node for node in data.get("ui_elements") or [] if isinstance(node, dict)],
            png=png,
            geometry=geometry,
            prompt=prompt,
        )
        self._fresh = True
        return self._last

    def _current(self) -> _Observation:
        return self._last if self._last is not None and self._fresh else self._observe()

    def display_geometry(self) -> DisplayGeometry:
        return (self._last or self._observe()).geometry

    def window_size(self) -> tuple[int, int]:
        return self.display_geometry().canonical_size

    def dump_hierarchy(self, compressed: bool = False) -> str:
        del compressed
        observed = self._observe()
        return macos_tree.envelope(
            observed.elements,
            app_id=observed.app_id,
            window=observed.window,
            system=observed.prompt is not None,
        )

    def screenshot(self) -> ScreenImage:
        observed = self._current()
        width, height = observed.geometry.canonical_size
        return ScreenImage(observed.png, width=width, height=height)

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
        return AppContext(app_id=self._app or self._frontmost_app())

    # -- input --------------------------------------------------------------------------------

    def _acted(self) -> None:
        self._fresh = False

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

    def _check_prompt_button(self, observed: _Observation, node: dict[str, Any] | None) -> None:
        if observed.prompt is None:
            return
        label = _button_name((node or {}).get("label") or (node or {}).get("value"))
        if label in DECLINE_BUTTONS:
            return
        prompt_text = " ".join(
            str(element.get(key) or "")
            for element in observed.elements
            for key in ("label", "value", "description")
        ).casefold()
        if any(name in prompt_text for name in DENIED_APP_NAMES):
            raise DeviceError(
                "this macOS prompt would grant a terminal or agent app more access",
                code="os_prompt_needs_user",
                hint="Only the user answers prompts about terminals and agent apps.",
            )
        if not self._allow_os_prompts:
            raise DeviceError(
                f"a macOS permission prompt is open; AUA does not press {label or 'that'!r} "
                "on its own",
                code="os_prompt_needs_user",
                hint="Ask the user, or set platforms.macos.allow_os_prompts: true to let agents "
                "answer macOS permission prompts.",
            )
        logger.warning("answering macOS prompt from %s with %r", observed.prompt.owner, label)

    def _click(self, x: int, y: int, *extra: str) -> None:
        observed = self._current()
        node = self._element_at(observed, x, y)
        self._check_prompt_button(observed, node)
        target = (
            ("--on", str(node["id"]))
            if node is not None and node.get("id")
            else ("--at", self._window_point(observed, x, y))
        )
        self._tools.peekaboo("click", *target, "--snapshot", observed.snapshot_id, *extra)
        self._acted()

    def click(self, x: int, y: int) -> None:
        self._click(x, y)

    def click_once(self, x: int, y: int) -> None:
        self._click(x, y)

    def double_click(self, x: int, y: int) -> None:
        self._click(x, y, "--double")

    def long_click(self, x: int, y: int, duration_ms: int = 600) -> None:
        del duration_ms  # Peekaboo holds a long press for its own fixed 1.2 s
        observed = self._current()
        self._tools.peekaboo(
            "click",
            "--at",
            self._window_point(observed, x, y),
            "--snapshot",
            observed.snapshot_id,
            "--long-press",
            "--foreground",
        )
        self._acted()

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        del duration_ms
        observed = self._current()
        start = observed.geometry.to_native((x1, y1))
        end = observed.geometry.to_native((x2, y2))
        dx, dy = end[0] - start[0], end[1] - start[1]
        # A swipe names the finger's direction; the content scrolls the other way.
        if abs(dy) >= abs(dx):
            direction = "down" if dy < 0 else "up"
        else:
            direction = "right" if dx < 0 else "left"
        # In the background one unit is a page (or a tenth of the scroll bar): about one swipe.
        self._tools.peekaboo(
            "scroll",
            "--direction",
            direction,
            "--amount",
            "1",
            *self._scroll_target(observed, x1, y1),
            "--snapshot",
            observed.snapshot_id,
        )
        self._acted()

    def _scroll_target(self, observed: _Observation, x: int, y: int) -> tuple[str, str]:
        container = self._element_at(observed, x, y, scrollable=True)
        if container is not None and container.get("id"):
            return ("--on", str(container["id"]))
        return ("--at", self._window_point(observed, x, y))

    def send_text(self, text: str, *, clear: bool = True) -> None:
        observed = self._current()
        if observed.prompt is not None and _bundle(observed.prompt.owner) in PASSWORD_PROMPT_OWNERS:
            raise DeviceError(
                "AUA never types into a macOS password prompt",
                code="os_password_refused",
                hint="Ask the user to enter it.",
            )
        if observed.window_id is not None:
            target: tuple[str, ...] = ("--window-id", str(observed.window_id))
        else:
            target = ("--app", self._target_app())
        args = ["type", text, *target, "--accept-dispatched"]
        if clear:
            args.append("--clear")
        self._tools.peekaboo(*args)
        self._acted()

    def clear_text(self) -> None:
        observed = self._current()
        self._tools.peekaboo("press", "cmd+a", "delete", "--snapshot", observed.snapshot_id)
        self._acted()

    def send_ime_action(self, action: str = "search") -> None:
        self.press(action)

    def press(self, key: str) -> None:
        observed = self._current()
        self._tools.peekaboo("press", key_chord(key), "--snapshot", observed.snapshot_id)
        self._acted()

    # -- apps ---------------------------------------------------------------------------------

    def launch_app(
        self, app_id: str, *, activity: str | None = None, arguments: Sequence[str] = ()
    ) -> None:
        del activity
        if arguments:
            raise DeviceError(
                "Mac apps are launched without arguments", code="unsupported_capability"
            )
        if _bundle(app_id) in DENIED_APPS:
            raise DeviceError(f"AUA does not drive {app_id}", code="app_not_allowed")
        selector = ("--bundle-id", app_id) if "." in app_id else (app_id,)
        self._tools.peekaboo("app", "launch", *selector, "--foreground", "--wait-for-window")
        self._app = app_id
        self._acted()

    def stop_app(self, app_id: str) -> None:
        if _bundle(app_id) in DENIED_APPS:
            raise DeviceError(f"AUA does not drive {app_id}", code="app_not_allowed")
        self._tools.peekaboo("app", "quit", "--app", app_id)
        self._acted()

    def clear_app(self, app_id: str) -> str | None:
        raise DeviceError(
            "AUA does not delete a Mac app's data",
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


__all__ = ["DENIED_APPS", "KEYS", "MacRuntime", "key_chord"]
