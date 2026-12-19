"""Built-in macOS platform: drive any Mac app's window through Peekaboo.

Select it with ``--platform macos``. The single target is this Mac's logged-in session; the app
under test is ``platforms.macos.app`` (a bundle id or name), the last app AUA launched, or the
frontmost app. Peekaboo needs Screen Recording and Accessibility for the process that runs AUA
(your terminal or agent host); ``aua --platform macos doctor`` checks both.
"""

from __future__ import annotations

import os
import platform
from collections.abc import Mapping, Sequence
from typing import Any

from ..config import Config
from ..errors import ConfigError, DeviceError, UsageError
from ..mcp_http import PUBLIC_URL_ENV
from ..providers.base import ScreenImage
from ..schema import TargetInfo, TargetStatus
from . import macos_tree
from .base import DiscoveredTarget, NormalizedTree, PlatformAdapter
from .geometry import DisplayGeometry
from .ios_tools import CommandRunner, HostCommandRunner
from .macos_runtime import MacRuntime
from .macos_tools import PEEKABOO_INSTALL_HINT, MacTools
from .registry import register_platform
from .runtime import TargetRuntime

TARGET_ID = "mac"
_PERMISSION_PANES = {
    "Screen Recording": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
    "Accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
}


@register_platform("macos")
class MacPlatform(PlatformAdapter):
    """This Mac's apps through Peekaboo's Accessibility and screen-capture CLI."""

    direct_arrival_wait = True
    capabilities = frozenset(
        {
            "app.lifecycle",
            "app.links",
            "device.clipboard",
            "ui.input",
            "ui.read_deadline",
            "ui.screenshot",
            "ui.target_tap",
            "ui.tree",
        }
    )

    def __init__(self, config: Config, runner: CommandRunner | None = None) -> None:
        super().__init__(config)
        self._runner: CommandRunner = runner or HostCommandRunner()
        self._tools: MacTools | None = None

    def validate_options(self, options: Mapping[str, Any]) -> Mapping[str, Any]:
        known = {"app", "peekaboo_path", "allow_os_prompts"}
        unknown = sorted(str(key) for key in options if key not in known)
        if unknown:
            raise ConfigError(
                f"platform 'macos' does not accept options: {', '.join(unknown)}",
                hint="Known options: app (bundle id or name), peekaboo_path (str), "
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
        allow = options.get("allow_os_prompts")
        if allow is not None:
            if not isinstance(allow, bool):
                raise ConfigError("platform 'macos' option allow_os_prompts must be true or false")
            normalized["allow_os_prompts"] = allow
        return normalized

    @property
    def tools(self) -> MacTools:
        if self._tools is None:
            self._tools = MacTools(self._runner, peekaboo_path=self.options.get("peekaboo_path"))
        return self._tools

    def prepare_host(self) -> None:
        if platform.system() != "Darwin":
            raise DeviceError("--platform macos runs only on a Mac", code="unsupported_host")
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
        if os.environ.get(PUBLIC_URL_ENV):
            raise UsageError(
                "the macOS platform drives the server's own desktop, which aua mcp --http "
                "does not share",
                hint="Run aua mcp on your own Mac to test Mac apps.",
            )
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
        )

    def begin_observation(self, runtime: TargetRuntime) -> tuple[int, int]:
        if isinstance(runtime, MacRuntime):
            return runtime.begin_observation()
        return super().begin_observation(runtime)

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
        try:
            path = self.tools.resolve_peekaboo()
            checks["peekaboo"] = {"ok": True, "detail": f"{path} ({self.tools.version()})"}
        except DeviceError as exc:
            checks["peekaboo"] = {"ok": False, "detail": exc.message, "hint": exc.hint}
            return checks
        try:
            permissions = (
                self.tools.peekaboo("permissions", timeout_s=15.0).get("permissions") or []
            )
        except DeviceError as exc:
            checks["permissions"] = {"ok": False, "detail": exc.message, "hint": exc.hint}
            return checks
        for entry in permissions:
            name = str(entry.get("name") or "")
            if name not in _PERMISSION_PANES:
                continue
            granted = bool(entry.get("isGranted"))
            check: dict[str, Any] = {"ok": granted, "detail": "granted" if granted else "missing"}
            if not granted:
                check["hint"] = (
                    f"Turn on {name} for the app that runs AuA (your terminal or agent host): "
                    f"`open '{_PERMISSION_PANES[name]}'`, then restart that app."
                )
            checks[name.lower().replace(" ", "_")] = check
        return checks

    def doctor_fix(self) -> dict[str, Any]:
        """Open the Settings pane for each missing permission; installing stays with the person."""

        fixed: list[dict[str, Any]] = []
        skipped: list[str] = []
        checks = self.doctor_checks()
        if not checks["peekaboo"]["ok"]:
            return {"fixed": fixed, "skipped": [PEEKABOO_INSTALL_HINT]}
        for name, pane in _PERMISSION_PANES.items():
            check = checks.get(name.lower().replace(" ", "_"))
            if check is None or check["ok"]:
                skipped.append(f"{name} is already granted")
                continue
            result = self.tools.run("open", pane, timeout_s=10.0)
            step = {"command": f"open '{pane}'", "ok": result.returncode == 0}
            if result.returncode != 0:
                step["detail"] = result.error_text
            fixed.append({"tool": f"the {name} settings pane (turn it on there)", "steps": [step]})
        return {"fixed": fixed, "skipped": skipped}


__all__ = ["TARGET_ID", "MacPlatform"]
