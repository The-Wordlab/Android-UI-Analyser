"""What an agent driving this machine through ``aua mcp --http`` may touch on it.

A path argument names a file on the server, so without a boundary a remote agent could read
``~/.ssh`` as easily as a recording. Outputs stay in the connection's workspace; inputs come from
there, the uploads folder, or a folder the owner lists in ``remote.input_roots``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .config import Config
from .errors import UsageError
from .mcp_http import WORKSPACE_ENV, uploads_dir

# Dual-use paths (a HAR or storage state saved or loaded) count as outputs: uploads land in the
# workspace too, so loading from there still works.
OUTPUT_PATHS: dict[str, tuple[str, ...]] = {
    "screenshot": ("path",),
    "screen_record_start": ("path",),
    "screen_record_stop": ("path",),
    "record_start": ("path",),
    "record_stop": ("path",),
    "capture_export": ("path",),
    "capture_sheet": ("path",),
    "browser_trace": ("path",),
    "save_as_and_analyze": ("path",),
    "browser_har": ("path",),
    "browser_storage": ("path",),
    "session_start": ("artifacts_dir",),
    "journey_start": ("artifacts_dir",),
    "flow_run": ("artifacts_dir",),
    "prepare_answer": ("artifacts_dir",),
    "prepare_run": ("output",),
    "preview_render": ("output",),
}
INPUT_PATHS: dict[str, tuple[str, ...]] = {
    "session_start": ("apk",),
    "journey_start": ("apk", "file"),
    "journey_validate": ("file",),
    "flow_run": ("file",),
    "install_app": ("bundle",),
    "media_add": ("path",),
    "upload_and_analyze": ("files",),
    "mic_inject_and_analyze": ("path",),
    "flags_apply_and_analyze": ("path",),
    "suite_run": ("path",),
    "preview_inspect": ("path",),
    "preview_check": ("path",),
    "preview_list": ("project_dir",),
    "preview_render": ("project_dir",),
    "development_tool": ("project_dir",),
}
# The argument value that would open a window on the server's desktop, where nobody watches.
DESKTOP_WINDOWS: dict[str, tuple[str, bool]] = {
    "session_start": ("headed", True),
    "emulator_start": ("headless", False),
    "virtual_target_start": ("headless", False),
    "virtual_target_provision": ("headless", False),
}


def confine(name: str, args: Mapping[str, Any], config: Config) -> dict[str, Any]:
    """``args`` with each path made absolute inside what the agent may use; refuses the rest."""
    window = DESKTOP_WINDOWS.get(name)
    if window is not None and args.get(window[0]) == window[1]:
        raise UsageError(
            f"{name} with {window[0]}={str(window[1]).lower()} would open a window on the "
            "server's desktop, where nobody sees it",
            hint="Leave it headless; watch the run with screen_record_start/stop or "
            "capture_sheet and fetch the file with download_url.",
        )
    workspace = Path(os.environ.get(WORKSPACE_ENV) or Path.cwd()).resolve()
    readable = [workspace, uploads_dir(config).resolve()]
    readable += [Path(root).expanduser().resolve() for root in config.remote.input_roots]
    confined = dict(args)
    for arg in OUTPUT_PATHS.get(name, ()):
        if args.get(arg):
            confined[arg] = _inside(arg, args[arg], workspace, [workspace])
    for arg in INPUT_PATHS.get(name, ()):
        value = args.get(arg)
        if isinstance(value, list):
            confined[arg] = [_inside(arg, item, workspace, readable) for item in value]
        elif value:
            confined[arg] = _inside(arg, value, workspace, readable)
    # mock_replay takes a saved cassette's name or, failing that, a file path.
    cassette = str(args.get("name") or "") if name == "mock_replay" else ""
    if "/" in cassette or cassette.endswith((".yaml", ".yml")):
        confined["name"] = _inside("name", cassette, workspace, readable)
    return confined


def _inside(arg: str, value: Any, workspace: Path, roots: list[Path]) -> str:
    path = (workspace / Path(str(value)).expanduser()).resolve()
    if any(path.is_relative_to(root) for root in roots):
        return str(path)
    raise UsageError(
        f"{arg} {value!r} is outside the files this connection may use",
        hint="Give a path relative to the session workspace, and bring files from your "
        "machine with upload_url.",
    )


def check_link(uri: str) -> None:
    """In server mode, refuse a file: link outside the connection's folder: the browser or
    simulator opening it runs on the server and would show the server's own files."""
    workspace = os.environ.get(WORKSPACE_ENV)
    if not workspace:
        return
    target = uri.strip()
    if target.casefold().startswith("view-source:"):
        target = target[len("view-source:"):]
    parsed = urlsplit(target)
    if parsed.scheme.casefold() != "file":
        return
    if Path(unquote(parsed.path)).resolve().is_relative_to(Path(workspace).resolve()):
        return
    raise UsageError(
        f"{uri!r} opens a file on the server outside this connection's folder",
        hint="Serve the page over http(s), or upload it with upload_url and open it from there.",
    )
