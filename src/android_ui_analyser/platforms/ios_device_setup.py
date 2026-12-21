"""Local, opt-in provisioning for a standalone XCUITest runner. No UI input."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..errors import DeviceError, UsageError
from ..schema import TargetStatus
from .ios_device_tap import XCTestTap

if TYPE_CHECKING:
    from .ios_device import IOSDevicePlatform

_PROJECT = "AuATap.xcodeproj"
_FILES = (
    "Tap.swift",
    f"{_PROJECT}/project.pbxproj",
    f"{_PROJECT}/xcshareddata/xcschemes/AuATap.xcscheme",
)
_ACCOUNT = (
    "Sign in under Xcode → Settings → Accounts. Choose your Personal Team or development "
    "team and create an Apple Development signing certificate if needed. Supply --team TEAM_ID."
)
_DEVICE = (
    "Connect, pair and unlock the phone, enable Developer Mode and check Xcode's device support."
)


def _project_path() -> Path:
    # Wheels contain a fixed allowlist. Editable checkouts use the very same source files.
    package = Path(__file__).resolve().parent.parent
    root = package / "resources/ios-helper"
    if not root.is_dir() and package.parent.name == "src":
        root = package.parent.parent / "ios-helper"
    if not all((root / name).is_file() for name in _FILES):
        raise DeviceError("AuATap sources are missing. Reinstall AuA.", code="ios_helper_missing")
    return root


def _runner(team: str) -> str:
    if not re.fullmatch(r"[A-Z0-9]{10}", team):
        raise UsageError("Expected a ten-character Apple team ID.", code="ios_team_invalid")
    return f"org.example.AuATap{team}.xctrunner"


def _profile(target: str, app: str, team: str, *, write: bool) -> Path | None:
    runner = _runner(team)
    options = {"tap": {"runner": runner, "app": app}}
    XCTestTap.from_options(options, target)
    data = {
        "device": {"platform": "ios-device", "serial": target},
        "platforms": {"ios-device": options},
        "daemon": {"enabled": False},
        "perf": {"auto_daemon": False},
    }
    # Separate private profiles, never edit a project or a user's default configuration.
    directory = Path.home() / ".config/aua/ios-device"
    key = hashlib.sha256(f"{target}/{runner}/{app}".encode()).hexdigest()[:20]
    path = directory / f"{key}.yaml"
    content = json.dumps(data, indent=2) + "\n"  # JSON is a YAML subset.
    if write:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory) as tmp:
            source = Path(tmp) / "profile"
            source.write_text(content)
            source.chmod(0o600)
            with contextlib.suppress(FileExistsError):
                os.link(source, path)
    if not path.exists() and not path.is_symlink() and not write:
        return None
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or path.read_bytes() != content.encode()
    ):
        raise UsageError(f"Refusing to overwrite or use a changed or non-private profile: {path}")
    return path


class IOSDeviceSetup:
    def __init__(self, adapter: IOSDevicePlatform) -> None:
        self.adapter = adapter
        self.tools = adapter.tools

    def _teams(self) -> list[str]:
        # Only public certificates with a usable signing identity. The suffix in a
        # certificate's common name may identify a person, so read the subject OU.
        run = self.tools.runner.run
        ids = run(["/usr/bin/security", "find-identity", "-v", "-p", "codesigning"], timeout_s=10)
        hashes = set(re.findall(r'\b([0-9A-F]{40})\s+"Apple Development:', ids.text))
        if not ids.ok or not hashes:
            return []
        certs = run(
            ["/usr/bin/security", "find-certificate", "-a", "-c", "Apple Development", "-p"],
            timeout_s=10,
        )
        teams = set()
        for pem in re.findall(
            rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", certs.stdout, re.S
        ):
            info = run(
                [
                    "/usr/bin/openssl",
                    "x509",
                    "-noout",
                    "-subject",
                    "-nameopt",
                    "sep_multiline",
                    "-fingerprint",
                    "-sha1",
                ],
                input_bytes=pem + b"\n",
                timeout_s=5,
            )
            team = re.search(r"^\s*OU\s*=\s*([A-Z0-9]{10})\s*$", info.text, re.M)
            fingerprint = re.search(r"Fingerprint=([0-9A-F:]+)", info.text, re.I)
            if (
                info.ok
                and team
                and fingerprint
                and fingerprint[1].replace(":", "").upper() in hashes
            ):
                teams.add(team[1])
        return sorted(teams)

    def select_target(self, device: str | None) -> str:
        tools = self.tools
        for binary in ("xcodebuild", "devicectl", "xcresulttool"):
            if not tools.runner.run([tools.xcrun(), "--find", binary], timeout_s=8).ok:
                raise DeviceError(
                    f"Xcode tool {binary} is unavailable.",
                    code="ios_tool_missing",
                    hint="Install and select the full Xcode developer tools on this Mac.",
                )
        _project_path()
        pinned = self.adapter.config.device.serial
        if pinned and device and pinned.casefold() != device.casefold():
            raise UsageError("The chosen device conflicts with device.serial.")
        target = device or pinned
        if not target:
            options = [
                d.target_id for d in self.adapter.list_targets() if d.status == TargetStatus.online
            ]
            if len(options) != 1:
                if options:
                    raise UsageError(
                        "Multiple phones available. Select --device UDID.",
                        code="multiple_targets",
                        hint="Available UDIDs: " + ", ".join(options),
                    )
                raise DeviceError(
                    "No available physical iOS device.", code="no_target", hint=_DEVICE
                )
            target = options[0]
        if not re.fullmatch(r"[a-fA-F0-9]{8}-[a-fA-F0-9]{16}|[a-fA-F0-9]{40}", target):
            raise UsageError("Use the physical device UDID for setup.")
        return target.upper()

    def _installed(self, target: str, bundle: str) -> bool:
        result = self.tools.command(
            "device", "info", "apps", "--device", target, "--bundle-id", bundle, timeout_s=10
        )
        apps = result.get("apps")
        if not isinstance(apps, list):
            raise DeviceError("Cannot verify installed apps.", code="ios_tool_failed")
        return any(isinstance(a, dict) and a.get("bundleIdentifier") == bundle for a in apps)

    def inspect(self, target: str, app: str | None, team: str | None) -> dict[str, Any]:
        info, state = self.adapter.connected_device(target)
        if info.target_id.upper() != target:
            raise DeviceError(
                "Connected device differs from setup target.", code="ios_tap_wrong_device"
            )
        major = (info.os_version or "").split(".")[0]
        if major.isdecimal() and int(major) < 17:
            raise DeviceError(
                "AuATap requires iOS or iPadOS 17 or later.", code="ios_tap_unsupported"
            )
        if state.get("developerModeStatus") == "disabled":
            raise DeviceError(
                "Enable Developer Mode on this device.", code="ios_developer_mode_off"
            )
        lock = self.tools.command("device", "info", "lockState", "--device", target, timeout_s=8)
        if lock.get("passcodeRequired") is not False:
            raise DeviceError(
                "Unlock the phone before setup.", code="ios_device_locked", hint=_DEVICE
            )
        result: dict[str, Any] = {"device": target, "app": app, "screenshot_supported": True}
        if app:
            if not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", app) or app.endswith(
                ".xctrunner"
            ):
                raise UsageError("Use the installed target app's bundle ID.")
            if not self._installed(target, app):
                raise DeviceError(
                    "Target app is not installed. Check its bundle ID.", code="ios_app_missing"
                )
        if not team:
            teams = self._teams()
            if len(teams) != 1:
                return {**result, "status": "needs_team", "teams": teams, "hint": _ACCOUNT}
            team = teams[0]
        runner = _runner(team)
        installed = self._installed(target, runner)
        result.update(team=team, runner=runner, installed=installed)
        if not app:
            return {**result, "status": "needs_app", "hint": "Repeat with --app BUNDLE_ID."}
        path = _profile(target, app, team, write=False)
        if installed and path:
            return {**result, **self._ready(path)}
        action = "configure" if installed else "install"
        return {
            **result,
            "status": f"needs_{action}",
            "approval_required": not installed,
            "next": f"aua ios-device setup --device {target} --team {team} --app {app} --action {action}",
            "hint": (
                "Create a private profile for the existing runner."
                if installed
                else "Ask before allowing Xcode to register this device with Apple, provision, "
                "sign and install AuATap. No app under test will be installed or launched."
            ),
        }

    @staticmethod
    def _ready(path: Path) -> dict[str, Any]:
        return {
            "status": "configured",
            "config": str(path),
            "next": f"aua --config {shlex.quote(str(path))} doctor",
            "hint": "Runner present. No tap or launch attempted. Use this --config on every call. "
            "For local MCP, configure with activate=true. If signing expires, ask before "
            "repeating setup with --action renew.",
        }

    def configure(self, target: str, app: str, team: str) -> dict[str, Any]:
        XCTestTap(target, _runner(team), app).check(self.tools, target)
        path = _profile(target, app, team, write=True)
        assert path is not None
        return {
            **self._ready(path),
            "platform_options": {"tap": {"runner": _runner(team), "app": app}},
        }

    def install(
        self,
        target: str,
        team: str,
        *,
        replace: bool,
        before_install: Callable[[], None],
    ) -> None:
        runner = _runner(team)
        source = _project_path()
        with tempfile.TemporaryDirectory(prefix="aua-sign-") as directory:
            tmp = Path(directory)
            for name in _FILES:
                (tmp / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source / name, tmp / name)
            build = self.tools.runner.run(
                [
                    self.tools.xcrun(),
                    "xcodebuild",
                    "build-for-testing",
                    "-project",
                    str(tmp / _PROJECT),
                    "-scheme",
                    "AuATap",
                    "-destination",
                    f"platform=iOS,id={target}",
                    "-destination-timeout",
                    "15",
                    "-derivedDataPath",
                    str(tmp / "build"),
                    "-allowProvisioningUpdates",
                    "-allowProvisioningDeviceRegistration",
                    "-disableAutomaticPackageResolution",
                    f"DEVELOPMENT_TEAM={team}",
                ],
                timeout_s=180,
            )
            if not build.ok:
                raise DeviceError(
                    "Xcode could not sign AuATap.",
                    code="ios_signing_failed",
                    hint=_ACCOUNT + " " + _DEVICE,
                )
            bundle = tmp / "build/Build/Products/Debug-iphoneos/AuATap-Runner.app"
            verify = self.tools.runner.run(
                ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(bundle)], timeout_s=20
            )
            if not verify.ok or not (bundle / "PlugIns/AuATap.xctest").is_dir():
                raise DeviceError(
                    "AuATap signature or test bundle is invalid.", code="ios_signing_failed"
                )
            try:
                info = plistlib.loads((bundle / "Info.plist").read_bytes())
            except (OSError, plistlib.InvalidFileException) as exc:
                raise DeviceError(
                    "Invalid signed runner metadata.", code="ios_signing_failed"
                ) from exc
            if not isinstance(info, dict) or info.get("CFBundleIdentifier") != runner:
                raise DeviceError("Unexpected signed runner ID.", code="ios_signing_failed")
            if self._installed(target, runner) != replace:
                raise DeviceError(
                    "Runner changed during setup. Inspect again.", code="ios_runner_changed"
                )
            before_install()
            self.tools.command(
                "device", "install", "app", "--device", target, str(bundle), timeout_s=60
            )

    def remove_incomplete(self, target: str, team: str) -> None:
        runner = _runner(team)
        if self._installed(target, runner):
            self.tools.command("device", "uninstall", "app", "--device", target, runner)
