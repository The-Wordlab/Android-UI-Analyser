"""Built-in macOS platform: drive any Mac app's window through Peekaboo.

Select it with ``--platform macos``. The single target is this Mac's logged-in session; the app
under test is ``platforms.macos.app`` (a bundle id, name or ``PID:1234``) or the app bound to the
session.
Peekaboo needs Screen Recording and Accessibility for the process that runs AuA
(your terminal or agent host); ``aua --platform macos doctor`` checks both.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ..config import Config
from ..errors import ConfigError, DeviceError
from ..providers.base import ScreenImage
from ..schema import TargetInfo, TargetStatus
from . import macos_tree
from .base import DiscoveredTarget, NormalizedTree, PlatformAdapter
from .geometry import DisplayGeometry
from .ios_tools import CommandRunner, HostCommandRunner
from .macos_access import MacAccess, require_local
from .macos_host import MacHost
from .macos_runtime import MacRuntime
from .macos_tools import MacTools, process_id
from .macos_visibility import BoundedReader, CaptionReader
from .registry import register_platform
from .runtime import TargetRuntime
from .services import DESKTOP_ACCESS

if TYPE_CHECKING:
    from PIL import Image

TARGET_ID = "mac"
# A direct read takes milliseconds, so the settle loop itself can do most of the waiting.
_DELAYS = {"default": 40, "swipe": 150, "launch": 200, "open-link": 150}


@register_platform("macos")
class MacPlatform(PlatformAdapter):
    """This Mac's apps through Peekaboo's Accessibility and screen-capture CLI."""

    direct_arrival_wait = True
    pins_links = False
    single_target_id = TARGET_ID
    capabilities = frozenset(
        {
            DESKTOP_ACCESS,
            "app.attach",
            "app.directory",
            "app.lifecycle",
            "app.link_window",
            "app.links",
            "app.menu",
            "device.clipboard",
            "ui.adjust",
            "ui.files",
            "ui.save_file",
            "ui.input",
            "ui.item_menu",
            "ui.list_rows",
            "ui.mouse_click",
            "ui.page_access",
            "ui.page_choice",
            "ui.page_reveal",
            "ui.read_deadline",
            "ui.screenshot",
            "ui.scroll_container",
            "ui.target_tap",
            "ui.tree",
        }
    )

    def __init__(self, config: Config, runner: CommandRunner | None = None) -> None:
        super().__init__(config)
        self._runner: CommandRunner = runner or HostCommandRunner()
        self._tools: MacTools | None = None
        self._reads_directly: bool | None = None

    def validate_options(self, options: Mapping[str, Any]) -> Mapping[str, Any]:
        known = {"app", "peekaboo_path", "allow_os_prompts"}
        unknown = sorted(str(key) for key in options if key not in known)
        if unknown:
            raise ConfigError(
                f"platform 'macos' does not accept options: {', '.join(unknown)}",
                hint="Known options: app (bundle id, name or PID:1234), peekaboo_path (str), "
                "allow_os_prompts (bool).",
            )
        normalized: dict[str, Any] = {}
        for key in ("app", "peekaboo_path"):
            value = options.get(key)
            if value is None:
                continue
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"platform 'macos' option {key} must be a non-empty string")
            normalized[key] = value.strip()
        app = normalized.get("app", "")
        if app.casefold().startswith("pid:"):
            pid = process_id(app)
            if pid is None:
                raise ConfigError("platform 'macos' option app needs a number after PID:, like PID:1234")
            normalized["app"] = f"PID:{pid}"
        allow = options.get("allow_os_prompts")
        if allow is not None:
            if not isinstance(allow, bool):
                raise ConfigError("platform 'macos' option allow_os_prompts must be true or false")
            normalized["allow_os_prompts"] = allow
        return normalized

    def recovery_options(self, options: Mapping[str, Any]) -> Mapping[str, Any]:
        # There is one Mac, and every undo names its own app. The app being driven changes all day.
        return {key: value for key, value in options.items() if key == "peekaboo_path"}

    @property
    def tools(self) -> MacTools:
        if self._tools is None:
            self._tools = MacTools(self._runner, peekaboo_path=self.options.get("peekaboo_path"))
        return self._tools

    def load_capability(self, capability: str) -> Any | None:
        if capability == DESKTOP_ACCESS:
            return self.access
        return super().load_capability(capability)

    def settles_by_tree(self) -> bool:
        if self._reads_directly is None:
            try:
                MacHost()
                self._reads_directly = True
            except DeviceError:
                self._reads_directly = False
        return self._reads_directly

    def stable_delays(self) -> Mapping[str, int] | None:
        return _DELAYS if self.settles_by_tree() else None

    @property
    def access(self) -> MacAccess:
        return MacAccess(self.tools)

    def prepare_host(self) -> None:
        require_local()
        self.tools.resolve_peekaboo()

    def list_targets(self) -> list[DiscoveredTarget]:
        self.prepare_host()
        return [
            TargetInfo(
                target_id=TARGET_ID,
                platform=self.name,
                status=TargetStatus.online,
                model="Mac",
                os_name="macos",
                os_version=self.tools.macos_version(),
            )
        ]

    def connect(self, target_id: str | None = None) -> TargetRuntime:
        self.prepare_host()
        if target_id not in (None, TARGET_ID):
            raise DeviceError(
                f"no Mac target {target_id!r}",
                code="no_target",
                hint=f"The only macOS target is {TARGET_ID!r}.",
            )
        return MacRuntime(
            self.tools,
            TARGET_ID,
            app=self.options.get("app"),
            allow_os_prompts=bool(self.options.get("allow_os_prompts")),
            read_caption=self._caption_reader(),
            destructive_labels=self.config.memory.destructive_labels,
        )

    def _caption_reader(self) -> CaptionReader:
        """Vision, for checking whether one caption is drawn. Loaded only when pixels cannot tell."""
        settings = {**(self.config.models.get("apple_vision") or {}), "max_width": 0}

        def read(picture: Image.Image) -> str:
            from ..providers.ocr.apple_vision import AppleVisionOcrProvider

            # Captions are about ten pixels tall in a window picture; Vision wants more. Without
            # Vision there is no reading, which counts as "cannot tell".
            larger = picture.resize((picture.width * 3, picture.height * 3))
            boxes = AppleVisionOcrProvider(settings).recognize(ScreenImage.from_pil(larger))
            return " ".join(box.text for box in boxes)

        return BoundedReader(read)

    def ignored_tap_hint(self, *, mouse: bool) -> str:
        if mouse:
            return (
                "The click was sent, but nothing in the window changed so far. Look again before "
                "you press anything twice."
            )
        return (
            "The app accepted the accessibility press, but nothing in the window changed so far. "
            "Some controls ignore it. If a second press would do no harm, send a mouse click to "
            "the same button: `tap-and-analyze <id> --mouse` (MCP: mouse=true)."
        )

    def unanswered_command_hint(self, command: str) -> str | None:
        words = command.casefold().replace(" ", "")
        if words in {"copy", "save", "cmd+c", "cmd+s"} or re.search(r"[>/](copy|save)$", words):
            return None  # These do their work without anything to see.
        if words in {"select-all", "selectall", "cmd+a"} or re.search(r"[>/]selectall$", words) or re.fullmatch(
            r"(?:(?:cmd|shift|alt|option|ctrl)\+)*(?:left|right|up|down|home|end)", words
        ):
            return None  # They move the cursor or the selection inside a field, which is not read.
        return (
            f"{command} was sent, but nothing to read in the window changed so far. It can depend on "
            "what has the focus. Look again, then tap the place it belongs to, or find the app's "
            "own command with `menu-and-analyze --find <word>`."
        )

    def lease_idle_expiry_s(self) -> float | None:
        # Every agent shares this one Mac, so a forgotten lease would block all of them for as
        # long as the forgetful agent's process lives.
        idle_s = self.config.teardown.effective_virtual_target_idle_stop_s()
        return idle_s if idle_s > 0 else None

    def lease_conflict_hint(self) -> str:
        idle_s = self.lease_idle_expiry_s()
        quiet = (
            f"A lease its agent has not used for {idle_s / 60:g} min frees by itself."
            if idle_s
            else "A holder that is still running keeps its lease however long it is quiet."
        )
        return (
            "One agent at a time uses this Mac, whichever app or process it names. Wait with "
            "`aua --platform macos session start --goal <goal> --wait-for-lease 60`, or ask the "
            "user or that agent to hand it over: the holder runs "
            f"`aua --platform macos lease transfer {TARGET_ID}` and gives you the one-time token "
            f"for `aua --platform macos lease accept <token>`. {quiet} Never take it with --force."
        )

    def begin_observation(self, runtime: TargetRuntime) -> tuple[int, int]:
        if isinstance(runtime, MacRuntime):
            return runtime.begin_observation()
        return super().begin_observation(runtime)

    def confirmed_observation(
        self, runtime: TargetRuntime
    ) -> contextlib.AbstractContextManager[None]:
        if isinstance(runtime, MacRuntime):
            return runtime.confirmed_observation()
        return super().confirmed_observation(runtime)

    def normalize_tree(
        self,
        raw_tree: str,
        screen_size: tuple[int, int],
        *,
        geometry: DisplayGeometry | None = None,
        ignored_app_ids: Sequence[str] = (),
    ) -> NormalizedTree:
        return macos_tree.normalize(
            raw_tree,
            screen_size,
            geometry=geometry or DisplayGeometry.identity(*screen_size),
            ignored_app_ids=ignored_app_ids,
        )

    def capture_screenshot(self, runtime: TargetRuntime) -> ScreenImage:
        return runtime.screenshot()

    def doctor_checks(self) -> dict[str, Any]:
        checks: dict[str, Any] = {
            "platform": {"ok": True, "detail": self.name, "capabilities": sorted(self.capabilities)}
        }
        checks.update(self.access.checks())
        return checks

    def doctor_fix(self) -> dict[str, Any]:
        return self.access.fix()


__all__ = ["TARGET_ID", "MacPlatform"]
