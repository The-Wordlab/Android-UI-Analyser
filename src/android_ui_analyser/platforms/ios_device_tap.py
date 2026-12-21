"""One physical-device coordinate tap using an already installed AuATap UI test runner."""

from __future__ import annotations

import json
import plistlib
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..errors import ConfigError, DeviceError, InterruptedInputError, UsageError

if TYPE_CHECKING:
    from .ios_device import IOSDeviceTools


_SETUP = (
    "See docs/ios.md for the one-time AuATap setup. Ask before signing or installing. "
    "Screenshots work without the runner."
)


@dataclass(frozen=True)
class XCTestTap:
    udid: str
    runner: str
    app: str

    @classmethod
    def from_options(cls, options: Mapping[str, Any], serial: str | None) -> XCTestTap | None:
        if not options:
            return None
        tap = options.get("tap")
        if (
            set(options) != {"tap"}
            or not isinstance(tap, dict)
            or set(tap) != {"runner", "app"}
            or not all(
                isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", v)
                for v in tap.values()
            )
            or not tap["runner"].endswith(".xctrunner")
            or tap["app"] == tap["runner"]
        ):
            raise ConfigError("ios-device tap requires runner and app bundle identifiers")
        if not serial or not re.fullmatch(
            r"[a-fA-F0-9]{8}-[a-fA-F0-9]{16}|[a-fA-F0-9]{40}", serial
        ):
            raise ConfigError("Pin device.serial to the physical UDID for coordinate taps")
        return cls(serial, tap["runner"], tap["app"])

    def check(self, tools: IOSDeviceTools, target: str) -> None:
        if self.udid.casefold() != target.casefold():
            raise DeviceError(
                "Leased device differs from the tap UDID", code="ios_tap_wrong_device"
            )
        # No test launch during discovery, capture or doctor. Query only the chosen runner.
        result = tools.command(
            "device", "info", "apps", "--device", target, "--bundle-id", self.runner, timeout_s=8
        )
        apps = result.get("apps")
        if not isinstance(apps, list) or not any(
            isinstance(app, dict) and app.get("bundleIdentifier") == self.runner for app in apps
        ):
            raise DeviceError(
                "AuATap runner not found on the selected device",
                code="ios_tap_runner_missing",
                hint=_SETUP,
            )

    def _plan(self, x: int, y: int, width: int, height: int) -> dict[str, Any]:
        # xcodebuild.xctestrun(5): use destination artifacts exclusively. No host paths,
        # build, provisioning or app installation, even when the runner is missing.
        test_target = {
            "BlueprintName": "AuATap",
            "ProductModuleName": "AuATap",
            "IsUITestBundle": True,
            "IsXCTRunnerHostedTestBundle": True,
            "UseDestinationArtifacts": True,
            "TestHostBundleIdentifier": self.runner,
            "TestBundleDestinationRelativePath": "__TESTHOST__/PlugIns/AuATap.xctest",
            "UITargetAppBundleIdentifier": self.app,
            "UseUITargetAppProvidedByTests": True,
            "ParallelizationEnabled": False,
            "SystemAttachmentLifetime": "keepNever",
            "UserAttachmentLifetime": "keepNever",
            "TestingEnvironmentVariables": {"XCODE_SCHEME_NAME": "AuATap"},
            "EnvironmentVariables": {
                "AUA_TAP_APP": self.app,
                "AUA_TAP_X": str(x),
                "AUA_TAP_Y": str(y),
                "AUA_TAP_WIDTH": str(width),
                "AUA_TAP_HEIGHT": str(height),
            },
        }
        return {
            "__xctestrun_metadata__": {"FormatVersion": 2},
            "TestConfigurations": [
                {"Name": "AuATap", "IsEnabled": True, "TestTargets": [test_target]}
            ],
        }

    def click(self, tools: IOSDeviceTools, target: str, x: int, y: int) -> None:
        self.check(tools, target)
        frame = tools.screenshot(target)
        if not (
            type(x) is int and type(y) is int and 0 <= x < frame.width and 0 <= y < frame.height
        ):
            raise UsageError(
                f"Tap outside {frame.width}x{frame.height} screenshot", code="ios_tap_out_of_bounds"
            )

        xcrun = tools.xcrun()
        with tempfile.TemporaryDirectory(prefix="aua-tap-") as directory:
            plan = Path(directory) / "AuATap.xctestrun"
            report = Path(directory) / "tap.xcresult"
            plan.write_bytes(plistlib.dumps(self._plan(x, y, frame.width, frame.height)))
            # An exit code alone can mean that zero tests were selected or the test skipped.
            # Do not expose arbitrary Xcode logs (they can contain UI text), or resend input.
            try:
                run = tools.runner.run(
                    [
                        xcrun,
                        "xcodebuild",
                        "test-without-building",
                        "-xctestrun",
                        str(plan),
                        "-destination",
                        f"platform=iOS,id={target}",
                        "-destination-timeout",
                        "5",
                        "-only-testing:AuATap/Tap/testTap",
                        "-parallel-testing-enabled",
                        "NO",
                        "-test-iterations",
                        "1",
                        "-collect-test-diagnostics",
                        "never",
                        "-resultBundlePath",
                        str(report),
                    ],
                    timeout_s=45,
                )
                if run.ok:
                    result = tools.runner.run(
                        [
                            xcrun,
                            "xcresulttool",
                            "get",
                            "test-results",
                            "summary",
                            "--path",
                            str(report),
                        ],
                        timeout_s=8,
                    )
                    summary = json.loads(result.stdout) if result.ok else None
                    if (
                        isinstance(summary, dict)
                        and summary.get("result") == "Passed"
                        and summary.get("passedTests") == 1
                        and summary.get("totalTestCount") == 1
                    ):
                        return
            except (DeviceError, OSError, ValueError):
                pass
            raise InterruptedInputError(
                "Xcode did not confirm one AuATap gesture.",
                hint="Do not replay. Inspect a fresh screenshot and check runner signing, "
                "device trust and the configured full-screen foreground app.",
            )
