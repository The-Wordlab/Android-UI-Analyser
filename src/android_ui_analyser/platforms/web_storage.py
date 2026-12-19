"""Private saved state for dedicated browser contexts."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..errors import ConfigError


def _origin(url: str) -> str:
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username is not None or "\\" in parts.netloc
            or not parts.hostname.isascii() or "%" in parts.hostname
        ):
            raise ValueError
        # Compare browser-serialized hosts. A lossy IDNA conversion could
        # make two different origins look the same.
        host = parts.hostname
        if ":" in host:
            host = f"[{host}]"
        port = parts.port
        if port is not None and port != (443 if parts.scheme == "https" else 80):
            host += f":{port}"
        return f"{parts.scheme}://{host}"
    except ValueError:
        raise ConfigError("Saved browser state requires an absolute HTTP(S) URL.") from None


def load_state(
    source: Path, url: str, *, startup: bool,
) -> tuple[dict[str, Any], dict[str, str], str]:
    """Read plain Playwright state or a dedicated AUA browser export."""
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ConfigError("Cannot read the browser storage file as JSON.") from None
    if not isinstance(payload, dict):
        raise ConfigError("Browser storage must be a JSON object.")
    if "storage_state" not in payload:
        if not startup:
            _origin(url)
        return payload, {}, url
    if payload.get("format") not in (None, "aua-web-storage/1"):
        raise ConfigError("Unsupported AuA browser storage format.")
    state = payload["storage_state"]
    session = payload.get("session_storage", {})
    if not isinstance(state, dict) or not isinstance(session, dict) or not all(
        isinstance(v, str) for v in session.values()
    ):
        raise ConfigError("Invalid AuA browser storage data.")
    saved_url = payload.get("url")
    if not isinstance(saved_url, str) or not saved_url:
        raise ConfigError("The AuA browser storage file has no source URL.")
    origin = _origin(saved_url)
    if startup and origin != _origin(url):
        raise ConfigError("The stored browser session belongs to a different origin.")
    # Startup must respect the configured route, including after a reset.
    return state, session, url if startup else saved_url


def open_with_session(page: Any, url: str, session: Mapping[str, str]) -> None:
    """Restore tab state for the first top-level document of its own origin."""
    origin = _origin(url)
    script = (
        "(() => {"
        f"if (window !== window.top || location.origin !== {json.dumps(origin)}) return;"
        f"for (const [k,v] of {json.dumps(list(session.items()))}) sessionStorage.setItem(k,v);"
        "})()"
    )
    # The registration expires as soon as the first navigation finishes.
    # A subsequent logout or reload must never bring the old values back.
    with page.add_init_script(script=script):
        page.goto(url, wait_until="domcontentloaded")


def save_state(destination: Path, payload: dict[str, Any]) -> None:
    """Set owner-only permissions at creation and never overwrite an existing file."""
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with open(
            destination, "x", encoding="utf-8", opener=lambda path, flags: os.open(path, flags, 0o600)
        ) as stream:
            json.dump(payload, stream, indent=2, ensure_ascii=False)
    except FileExistsError:
        raise ConfigError(f"browser storage export already exists: {destination}") from None
