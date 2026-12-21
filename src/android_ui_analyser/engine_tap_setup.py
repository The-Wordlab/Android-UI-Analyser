"""One local setup path for CLI and MCP, outside live UI sessions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from . import leases
from .errors import DeviceError, UsageError

if TYPE_CHECKING:
    from .engine import Engine


def setup_point_taps(
    self: Engine,
    *,
    platform: str,
    app: str | None = None,
    device: str | None = None,
    team: str | None = None,
    action: str = "preview",
) -> dict[str, Any]:
    """Never infer consent from discovery, a config file or a prior successful run."""
    if action not in ("preview", "configure", "install", "renew"):
        raise UsageError("Choose preview, configure, install or renew.")
    if action != "preview" and not (device and team and app):
        raise UsageError(
            "Preview first. Pin device, app and team explicitly before applying setup."
        )
    # A local MCP server may be serving another platform. Never repurpose its live Engine,
    # transport, selected serial or device ledger for setup.
    if self.config.device.platform != platform:
        cfg = self.config.model_copy(deep=True)
        cfg.device.platform = platform
        cfg.device.serial = None
        cfg.platforms.pop(platform, None)
        local = type(self)(cfg)
        try:
            return setup_point_taps(
                local, platform=platform, app=app, device=device, team=team, action=action
            )
        finally:
            local.close()

    service = self.platform.capability("point_tap_setup")
    try:
        target = service.select_target(device)
        if device and target.casefold() != device.casefold():
            raise UsageError("Selected device changed. Preview setup again.")
        # One exclusive operation, even when the caller disabled ordinary session leasing.
        with leases.device_transaction(self._lease_registry_dir, target, platform=platform):
            if leases.read_lease(self._lease_registry_dir, target, platform=platform):
                raise DeviceError(
                    "Finish the current device session before setup.", code="device_busy"
                )
            plan = service.inspect(target, app, team)
            if action == "preview":
                return plan
            if not (
                app
                and team
                and plan.get("team") == team
                and plan.get("app") == app
                and plan.get("device") == target
                and isinstance(plan.get("installed"), bool)
            ):
                raise UsageError("Could not confirm the requested setup. Preview again.")
            existing = plan["installed"]
            if existing != (action != "install"):
                raise UsageError("Runner state differs from the requested action. Preview again.")
            key = f"pending_tap_helper:{team}"

            def record_install() -> None:
                self.record_device_change(
                    key=key,
                    kind="pending_tap_helper",
                    op="remove_pending_tap_helper",
                    args={"team": team, "preexisting": existing},
                    detail="Point input setup awaiting verification",
                    serial=target,
                )

            if action in ("install", "renew"):
                if not self.config.teardown.enabled:
                    raise UsageError("Enable teardown before installing a helper.")
                service.install(target, team, replace=existing, before_install=record_install)
            result = service.configure(target, app, team)
            # Only a verified, deliberately retained installation outlives this transaction.
            self.forget_device_change(key, serial=target)
            return {
                **plan,
                **result,
                "installed": True,
                "action": action,
                "approval_required": False,
            }
    except (OSError, ValueError) as exc:
        raise DeviceError(
            "Setup failed. Check local files and preview again.", code="setup_failed"
        ) from exc
