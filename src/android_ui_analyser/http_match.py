"""Shared path, method and status matching for completed HTTP exchanges."""

from __future__ import annotations

from typing import Any


def parse_http_spec(spec: str) -> tuple[str | None, str, int | None] | None:
    """Parse [METHOD ]PATH[=STATUS] without silently dropping a malformed status."""
    text = spec.strip()
    status: int | None = None
    if "=" in text:
        text, _, raw = text.rpartition("=")
        raw = raw.strip()
        if not (len(raw) == 3 and raw.isascii() and raw.isdecimal()):
            return None
        status = int(raw)
    text = text.strip()
    if not text:
        return None
    method: str | None = None
    parts = text.split(None, 1)
    if (
        len(parts) == 2
        and parts[0].isalpha()
        and parts[0].upper()
        in {
            "GET",
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
            "HEAD",
            "OPTIONS",
        }
    ):
        method, text = parts[0].upper(), parts[1].strip()
    return method, text, status


def flow_matches(entry: dict[str, Any], spec: str) -> bool:
    """Match method, path substring and optional status on a completed exchange."""
    parsed = parse_http_spec(spec)
    if parsed is None:
        return False
    method, text, status = parsed
    if method and str(entry.get("method", "")).upper() != method:
        return False
    if status is not None and int(entry.get("status") or 0) != status:
        return False
    return text in str(entry.get("path", ""))
