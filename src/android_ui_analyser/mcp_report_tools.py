"""MCP tools for evidence pages; none of them touch a device."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import mcp.types as types

from .errors import UsageError
from .mcp_http import PUBLIC_URL_ENV, WORKSPACE_ENV, create_download_link, workspace_file


def tool_definitions() -> list[types.Tool]:
    text = {"type": "string"}
    texts = {"type": "array", "items": text}
    return [
        types.Tool(
            name="report_guide",
            description=(
                "Read how to turn a run's recording and screenshots into a page people can open: "
                "what to collect, the video and chapter markup, then report_player and "
                "report_publish. How the page looks is up to you."
            ),
            inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        types.Tool(
            name="report_player",
            description=(
                "Put AUA's video player and image viewer into HTML pages just before </body>; "
                "running it again replaces the earlier copy. Every <video controls> becomes a "
                "player that seeks from memory, elements with data-seek become chapters, and every "
                "<img> opens larger with zoom when clicked. Over aua mcp --http, pages outside "
                "this connection's workspace get a link to the player file to inline instead."
            ),
            inputSchema={
                "type": "object",
                "properties": {"pages": {**texts, "minItems": 1, "description": "HTML page paths."}},
                "required": ["pages"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="report_publish",
            description=(
                "Publish a folder (index.html at the top) to Drophere and check the result: link, "
                "expiry, who can open it, and that every file loads. With allow_domains or "
                "allow_emails, access is set before the upload. Without a Drophere API key the "
                "page is public for 24 hours. This uploads to an external host: publish only what "
                "the user means to share. Not over aua mcp --http: publish from your own machine."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "folder": {**text, "description": "Absolute path of the folder to publish."},
                    "ttl": {**text, "description": "Expiry such as 24h or 7d (default 7d); needs an API key."},
                    "allow_domains": {**texts, "description": "Email domains whose people may open it."},
                    "allow_emails": {**texts, "description": "Email addresses that may open it."},
                    "slug": {**text, "description": "Publish a new version at this existing link."},
                },
                "required": ["folder"],
                "additionalProperties": False,
            },
        ),
    ]


TOOL_NAMES = frozenset(tool.name for tool in tool_definitions())


def dispatch(name: str, args: dict[str, Any], *, downloads: Path) -> dict[str, Any]:
    from . import report

    public_url = os.environ.get(PUBLIC_URL_ENV)
    workspace = os.environ.get(WORKSPACE_ENV)
    if name == "report_guide":
        return {"ok": True, "guide": report.guide()}
    if name == "report_player":
        pages = [str(page) for page in args.get("pages") or []]
        if public_url and workspace and not all(workspace_file(Path(workspace), p) for p in pages):
            return _player_link(Path(workspace), downloads, public_url)
        return report.add_player(pages)
    if public_url:
        raise UsageError(
            "report_publish does not run on a shared AUA server",
            hint=(
                "Fetch the page's files with download_url and publish from your machine with "
                "`aua report publish <folder>` or your own Drophere key."
            ),
        )
    return report.publish(
        str(args.get("folder") or ""),
        ttl=args.get("ttl"),
        allow_domains=args.get("allow_domains"),
        allow_emails=args.get("allow_emails"),
        slug=args.get("slug"),
    )


def _player_link(workspace: Path, downloads: Path, public_url: str) -> dict[str, Any]:
    """The player for pages on the agent's machine: a link to fetch it, and where it goes."""
    from . import report

    shutil.copyfile(report.PLAYER, workspace / report.PLAYER.name)
    return {
        "ok": True,
        "player": create_download_link(downloads, workspace, report.PLAYER.name, public_url),
        "inline": (
            "Download the file with the curl command, then put its contents in "
            "<script data-video-player>...</script> just before </body> of each page; "
            "`aua report player PAGE` does that on a machine with AUA."
        ),
    }
