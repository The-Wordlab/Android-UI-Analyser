"""Serve AUA's MCP tools over streamable HTTP, so agents on other machines can use this one.

Each MCP session runs its own ``aua mcp`` stdio process: an agent connected over HTTP gets
exactly what a local agent gets, including the cleanup ``aua mcp`` does when its client
leaves. Callers sign in with Google (accounts of the allowed domains only, see
``mcp_http_auth``) or send a machine token from ``aua mcp-token add``; only token hashes are
stored. The ``upload_url`` tool hands out one-time links that put a file (an APK to install)
on this machine; ``download_url`` hands out links that fetch a file from the session's
workspace, the folder its ``aua mcp`` runs in, where uploads land too. Each ``session_start``
deletes what the previous session left, and the folder goes when the session ends.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sys
import time
import uuid
import zipfile
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .atomic import atomic_write_text
from .config import Config, user_config_path

PUBLIC_URL_ENV = "AUA_MCP_PUBLIC_URL"
WORKSPACE_ENV = "AUA_REMOTE_WORKSPACE"
GOOGLE_CLIENT_ID_ENV = "AUA_GOOGLE_CLIENT_ID"
GOOGLE_CLIENT_SECRET_ENV = "AUA_GOOGLE_CLIENT_SECRET"
TOKEN_FILE_NAME = "mcp-tokens.json"
UPLOAD_MAX_BYTES = 2 * 1024**3
UNZIP_MAX_BYTES = 4 * UPLOAD_MAX_BYTES
UPLOAD_KEEP_SECONDS = 24 * 3600
#: A workspace left this long belongs to a server that died without cleaning up.
WORKSPACE_KEEP_SECONDS = 24 * 3600
UPLOAD_LINK_SECONDS = 15 * 60
#: How long a session's `aua mcp` gets to finish its own cleanup (stopping the emulators it
#: started) after its client leaves, before it is terminated.
CHILD_EXIT_GRACE_SECONDS = 60.0
# Longer than a reverse proxy keeps idle connections to us (cloudflared: 90 s). Shorter, and the
# proxy can reuse a connection just as we close it, and the agent gets a 502 for that call.
KEEP_ALIVE_SECONDS = 120
_FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TOKEN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
_GRANT_FILE = "grant.json"
#: Where a folder asked for through download_url is zipped, inside the workspace.
_ZIPS = ".aua-downloads"


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _write_private_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n")
    path.chmod(0o600)


# ------------------------------------------------------------------------ machine tokens


def token_file() -> Path:
    return user_config_path().parent / TOKEN_FILE_NAME


def _token_entries(path: Path) -> dict[str, Any]:
    try:
        return dict(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}


def _live_digest(entry: Any, now: float) -> str | None:
    """A plain digest never expires; ``{"sha256", "expires"}`` lasts until ``expires``."""
    if isinstance(entry, str):
        return entry
    if float(entry["expires"]) <= now:
        return None
    return str(entry["sha256"])


def load_tokens(path: Path | None = None) -> dict[str, str]:
    """Token name -> sha256 of the token, for tokens that have not expired."""
    now = time.time()
    tokens = {}
    for name, entry in _token_entries(path or token_file()).items():
        digest = _live_digest(entry, now)
        if digest is not None:
            tokens[str(name)] = digest
    return tokens


def token_expiries(path: Path | None = None) -> dict[str, float]:
    """Expiry time of each token that has one and has not expired."""
    now = time.time()
    return {
        str(name): float(entry["expires"])
        for name, entry in _token_entries(path or token_file()).items()
        if not isinstance(entry, str) and _live_digest(entry, now) is not None
    }


def add_token(name: str, path: Path | None = None, *, ttl_s: int | None = None) -> str:
    """Create a token for ``name`` and return it; it is never stored or shown again.

    With ``ttl_s`` the token stops working after that many seconds. Expired tokens are dropped
    from the file here, so a name can be reused once its token has expired.
    """
    if not _TOKEN_NAME.match(name):
        raise ValueError(f"invalid token name {name!r}: use letters, digits, . _ @ -")
    path = path or token_file()
    now = time.time()
    entries = {
        key: entry
        for key, entry in _token_entries(path).items()
        if _live_digest(entry, now) is not None
    }
    if name in entries:
        raise ValueError(f"a token named {name!r} already exists; revoke it first")
    token = secrets.token_urlsafe(32)
    if ttl_s is None:
        entries[name] = _digest(token)
    else:
        entries[name] = {"sha256": _digest(token), "expires": int(now + ttl_s)}
    _write_private_json(path, entries)
    return token


def revoke_token(name: str, path: Path | None = None) -> bool:
    path = path or token_file()
    entries = _token_entries(path)
    if entries.pop(name, None) is None:
        return False
    _write_private_json(path, entries)
    return True


def token_owner(token: str, tokens: dict[str, str]) -> str | None:
    digest = _digest(token)
    for name, known in tokens.items():
        if hmac.compare_digest(digest, known):
            return name
    return None


# ------------------------------------------------------------------------------ uploads


def uploads_dir(config: Config) -> Path:
    return Path(config.cache.dir).expanduser() / "uploads"


def upload_tool_definition() -> Any:
    from mcp import types

    return types.Tool(
        name="upload_url",
        description=(
            "Get a one-time link that uploads a file from YOUR machine to the AuA server, "
            "e.g. an APK to install. Run the returned `curl` command on your machine, then pass "
            "the returned `path` to install_app or session_start. The file lands in this "
            "connection's workspace and stays for the next session. With unzip, a .zip is "
            "extracted next to it: zip an iOS .app, a report or a project folder to bring it "
            "over. The link expires after 15 minutes and works once."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "File name, e.g. app-debug.apk."},
                "path": {
                    "type": "string",
                    "description": "Folder in the workspace to put it in, e.g. builds; created "
                    "if missing. Default: the workspace itself.",
                },
                "unzip": {
                    "type": "boolean",
                    "default": False,
                    "description": "Extract the uploaded .zip next to it.",
                },
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    )


def create_upload_link(
    upload_root: Path,
    name: str,
    public_url: str,
    *,
    workspace: Path | None = None,
    folder: str = "",
    unzip: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Reserve ``<workspace>/<folder>/<name>`` (``upload_root/<id>/<name>`` without a workspace)
    and return the one-time link that fills it."""
    if not _FILE_NAME.match(name):
        raise ValueError(f"invalid file name {name!r}: use letters, digits, . _ -")
    if unzip and not name.endswith(".zip"):
        raise ValueError(f"unzip needs a .zip file, not {name!r}")
    now = time.time() if now is None else now
    _prune(upload_root, now, UPLOAD_KEEP_SECONDS)
    grant_id = uuid.uuid4().hex
    secret = secrets.token_urlsafe(24)
    grant_dir = upload_root / grant_id
    target = grant_dir / name
    if workspace is not None:
        root = workspace.resolve()
        destination = (root / folder).resolve()
        if not destination.is_relative_to(root):
            raise ValueError(f"{folder!r} is outside this connection's workspace {root}")
        target = destination / name
    _write_private_json(
        grant_dir / _GRANT_FILE,
        {
            "digest": _digest(secret),
            "name": name,
            "target": str(target),
            "unzip": unzip,
            "expires_at": now + UPLOAD_LINK_SECONDS,
        },
    )
    url = f"{public_url.rstrip('/')}/files/{grant_id}/{secret}/{name}"
    link = {
        "url": url,
        "curl": f"curl -fsS -T <local file> '{url}'",
        "path": str(target),
        "expires_in_s": UPLOAD_LINK_SECONDS,
    }
    if unzip:
        link["extracts_into"] = str(target.parent)
    return link


def claim_upload(
    upload_root: Path,
    workspace_root: Path,
    grant_id: str,
    secret: str,
    name: str,
    *,
    now: float | None = None,
) -> tuple[Path, bool] | None:
    """Use up a link: where the file goes and whether to unzip it, if ``secret`` matches an
    unexpired, unused grant."""
    if not re.fullmatch(r"[0-9a-f]{32}", grant_id) or not _FILE_NAME.match(name):
        return None
    grant_dir = upload_root / grant_id
    grant = _use_grant(grant_dir / _GRANT_FILE, secret, name, now)
    if grant is None:
        return None
    target = Path(str(grant.get("target") or grant_dir / name))
    inside = target.parent == grant_dir or target.resolve().is_relative_to(workspace_root.resolve())
    return (target, bool(grant.get("unzip"))) if inside else None


def unzip_next_to(archive: Path) -> list[str]:
    """Extract ``archive`` into its folder; refused whole if any member would land outside it."""
    folder = archive.parent.resolve()
    try:
        with zipfile.ZipFile(archive) as zipped:
            members = zipped.infolist()
            if sum(member.file_size for member in members) > UNZIP_MAX_BYTES:
                raise ValueError(f"{archive.name} unpacks to more than {UNZIP_MAX_BYTES} bytes")
            for member in members:
                if not (folder / member.filename).resolve().is_relative_to(folder):
                    raise ValueError(f"{member.filename!r} would land outside {folder}")
            for member in members:
                extracted = Path(zipped.extract(member, folder))
                mode = (member.external_attr >> 16) & 0o777
                if mode and not member.is_dir():
                    extracted.chmod(mode)  # An .app's executable must stay executable.
    except zipfile.BadZipFile as err:
        raise ValueError(f"{archive.name} is not a zip file") from err
    tops = {Path(member.filename).parts[0] for member in members if member.filename.strip("/")}
    return sorted(str(folder / top) for top in tops)


def _use_grant(
    grant_path: Path, secret: str, name: str, now: float | None
) -> dict[str, Any] | None:
    """The grant, deleted so its link works once, if it is unexpired and ``secret`` matches."""
    try:
        grant = json.loads(grant_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    now = time.time() if now is None else now
    valid = (
        grant.get("name") == name
        and float(grant.get("expires_at", 0)) > now
        and hmac.compare_digest(_digest(secret), str(grant.get("digest", "")))
    )
    if not valid:
        return None
    grant_path.unlink()
    return grant


def _prune(directory: Path, now: float, max_age: float) -> None:
    for entry in directory.iterdir() if directory.is_dir() else ():
        try:
            if now - entry.stat().st_mtime > max_age:
                shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
        except OSError:
            continue


# ------------------------------------------------------------- workspaces and downloads


def workspaces_dir(config: Config) -> Path:
    return Path(config.cache.dir).expanduser() / "remote"


def downloads_dir(config: Config) -> Path:
    return Path(config.cache.dir).expanduser() / "downloads"


def frames_dir(config: Config) -> Path:
    """Where analyze saves the frame each observation names in ``meta.raw_image``."""
    return Path(config.cache.dir).expanduser() / "runs"


def download_tool_definition() -> Any:
    from mcp import types

    return types.Tool(
        name="download_url",
        description=(
            "Get a one-time link that downloads a file from the AuA server to YOUR machine, "
            "e.g. a screen recording or a scenario run's evidence. A folder (a run, an artifacts "
            "dir, a recording's segments) comes as a .zip without the links inside it. Run the "
            "returned `curl` command on your machine. Only this connection's workspace can be "
            "fetched: relative paths you give other tools land there. Its files stay until this "
            "connection's next session_start or until it closes, so fetch them after "
            "session_finish and before the next session_start. The link expires after 15 "
            "minutes and works once."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File or folder, relative to the workspace or an absolute "
                    "path in it.",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    )


def workspace_file(workspace: Path, path: str | Path) -> Path | None:
    """``path`` resolved, if it is a regular file inside ``workspace`` after following links."""
    root = workspace.resolve()
    target = (root / path).resolve()
    return target if target.is_relative_to(root) and target.is_file() else None


def frame_file(frame_root: Path, path: str | Path) -> Path | None:
    """``path`` resolved, if it is absolute and a PNG inside ``frame_root`` after following
    links. A relative path names a file in the workspace, never one here."""
    if not Path(path).is_absolute():
        return None
    target = workspace_file(frame_root, path)
    return target if target is not None and target.suffix == ".png" else None


def _zip_folder(root: Path, folder: Path) -> Path:
    """``folder`` as a zip inside the workspace; links in it are left out, not followed."""
    zips = root / _ZIPS
    archive = zips / uuid.uuid4().hex / f"{folder.name if folder != root else 'workspace'}.zip"
    archive.parent.mkdir(parents=True)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
        for current, dirs, files in os.walk(folder):
            here = Path(current)
            dirs[:] = [d for d in dirs if not (here / d).is_symlink() and here / d != zips]
            for name in files:
                if not (here / name).is_symlink():
                    zipped.write(here / name, (here / name).relative_to(folder))
    return archive


def create_download_link(
    download_root: Path, workspace: Path, path: str, public_url: str, *, now: float | None = None
) -> dict[str, Any]:
    """A one-time link to a file, or a folder as a zip, in ``workspace``; nothing outside it can
    be served."""
    root = workspace.resolve()
    target = (root / path).resolve()
    if target.is_relative_to(root) and target.is_dir():
        target = _zip_folder(root, target)
    elif workspace_file(workspace, path) is None:
        raise ValueError(
            f"{path!r} is not a file or folder in this connection's workspace {workspace}"
        )
    url = _grant_download(download_root, target, public_url, now)
    return {
        "url": url,
        "curl": f"curl -fsS -o <local file> '{url}'",
        "expires_in_s": UPLOAD_LINK_SECONDS,
    }


def create_frame_link(
    download_root: Path,
    frame_root: Path,
    workspace: Path,
    path: str,
    public_url: str,
    *,
    now: float | None = None,
) -> str | None:
    """A one-time URL for a frame a result names, or None if ``path`` is neither a PNG in
    ``frame_root`` nor a file in ``workspace``.

    ``frame_root`` is outside every workspace, so its grants are marked: only this function
    writes ``frame``, and :func:`claim_download` serves such a grant from ``frame_root`` alone.
    """
    target = frame_file(frame_root, path)
    if target is not None:
        return _grant_download(download_root, target, public_url, now, frame=True)
    target = workspace_file(workspace, path)
    return None if target is None else _grant_download(download_root, target, public_url, now)


def _grant_download(
    download_root: Path, target: Path, public_url: str, now: float | None, *, frame: bool = False
) -> str:
    now = time.time() if now is None else now
    _prune(download_root, now, UPLOAD_LINK_SECONDS)
    grant_id = uuid.uuid4().hex
    secret = secrets.token_urlsafe(24)
    grant: dict[str, Any] = {
        "digest": _digest(secret),
        "path": str(target),
        "name": target.name,
        "expires_at": now + UPLOAD_LINK_SECONDS,
    }
    if frame:
        grant["frame"] = True
    _write_private_json(download_root / f"{grant_id}.json", grant)
    return f"{public_url.rstrip('/')}/files/{grant_id}/{secret}/{quote(target.name)}"


def claim_download(
    download_root: Path,
    workspace_root: Path,
    grant_id: str,
    secret: str,
    name: str,
    *,
    frame_root: Path | None = None,
    now: float | None = None,
) -> Path | None:
    """Use up a link: the file to send if ``secret`` matches an unexpired, unused grant.

    The path is checked again here: a workspace grant serves only a file under
    ``workspace_root``, a frame grant only a PNG under ``frame_root``.
    """
    if not re.fullmatch(r"[0-9a-f]{32}", grant_id):
        return None
    grant = _use_grant(download_root / f"{grant_id}.json", secret, name, now)
    if grant is None:
        return None
    path = str(grant.get("path", ""))
    if grant.get("frame"):
        return frame_file(frame_root, path) if frame_root is not None else None
    return workspace_file(workspace_root, path)


def clear_workspace(workspace: Path, changed_before: float) -> None:
    """Delete files in ``workspace`` last changed before ``changed_before``, then emptied folders.

    Links are removed, never followed. The folder itself stays: it is the process's cwd.
    """
    for current, dirs, files in os.walk(workspace, topdown=False):
        here = Path(current)
        for name in [*files, *(d for d in dirs if (here / d).is_symlink())]:
            with contextlib.suppress(OSError):
                if (here / name).lstat().st_mtime <= changed_before:
                    (here / name).unlink()
        for name in dirs:
            with contextlib.suppress(OSError):
                (here / name).rmdir()


# ------------------------------------------------------------------------ child server


class _StdioChildApp:
    """Stands in for the MCP ``Server`` the session manager runs once per session.

    Instead of serving tools in this process it starts ``command`` (``aua mcp``) and relays
    JSON-RPC messages between the HTTP session and the child's stdin/stdout. The child runs in
    a fresh workspace folder under ``workspace_root``, deleted once the child has stopped.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        workspace_root: Path,
        env: dict[str, str] | None = None,
        exit_grace: float = CHILD_EXIT_GRACE_SECONDS,
    ):
        self.command = list(command)
        self.workspace_root = workspace_root
        self.env = env
        self.exit_grace = exit_grace

    def create_initialization_options(self) -> None:
        return None

    async def run(
        self, read_stream: Any, write_stream: Any, _options: Any, stateless: bool = False
    ) -> None:
        workspace = self.workspace_root / uuid.uuid4().hex
        workspace.mkdir(mode=0o700, parents=True)
        try:
            await self._relay(read_stream, write_stream, workspace)
        finally:
            shutil.rmtree(workspace, ignore_errors=True)

    async def _relay(self, read_stream: Any, write_stream: Any, workspace: Path) -> None:
        import anyio
        from anyio.streams.text import TextReceiveStream
        from mcp import types
        from mcp.shared.message import SessionMessage

        env = {**os.environ, **(self.env or {}), WORKSPACE_ENV: str(workspace)}
        process = await anyio.open_process(self.command, cwd=workspace, env=env, stderr=sys.stderr)
        assert process.stdin is not None and process.stdout is not None
        stdin, stdout = process.stdin, process.stdout
        try:
            async with anyio.create_task_group() as group:

                async def to_child() -> None:
                    while True:
                        try:
                            message = await read_stream.receive()
                        except (anyio.EndOfStream, anyio.ClosedResourceError):
                            # The SDK may close both ends on DELETE or idle expiry.
                            # A child pipe error must still propagate to the caller.
                            break
                        if isinstance(message, Exception):
                            continue
                        line = message.message.model_dump_json(by_alias=True, exclude_none=True)
                        await stdin.send((line + "\n").encode("utf-8"))
                    group.cancel_scope.cancel()

                async def from_child() -> None:
                    buffer = ""
                    async for chunk in TextReceiveStream(stdout):
                        buffer += chunk
                        *lines, buffer = buffer.split("\n")
                        for line in lines:
                            if not line.strip():
                                continue
                            try:
                                message = types.JSONRPCMessage.model_validate_json(line)
                            except ValueError:
                                print(
                                    f"aua mcp --http: dropped a non-JSON line: {line[:200]}",
                                    file=sys.stderr,
                                )
                                continue
                            try:
                                await write_stream.send(SessionMessage(message))
                            except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                                # The client disconnected with a reply in flight.
                                group.cancel_scope.cancel()
                                return
                    group.cancel_scope.cancel()

                group.start_soon(to_child)
                group.start_soon(from_child)
        finally:
            with anyio.CancelScope(shield=True):
                await _stop_child(process, self.exit_grace)


async def _stop_child(process: Any, grace: float) -> None:
    """Close the child's stdin so `aua mcp` cleans up and exits; force it only if it hangs."""
    import contextlib

    import anyio

    with contextlib.suppress(Exception):
        await process.stdin.aclose()
    with anyio.move_on_after(grace):
        await process.wait()
        return
    with contextlib.suppress(ProcessLookupError):
        process.terminate()
    with anyio.move_on_after(5):
        await process.wait()
        return
    with contextlib.suppress(ProcessLookupError):
        process.kill()


def default_child_command(global_args: Sequence[str], tool_profile: str) -> list[str]:
    """``aua [global args] mcp --tool-profile X`` from this interpreter's environment."""
    script = Path(sys.executable).with_name("aua")
    aua = str(script) if script.exists() else (shutil.which("aua") or "aua")
    return [aua, *global_args, "mcp", "--tool-profile", tool_profile]


# ---------------------------------------------------------------------------------- app


class _StaticTokenVerifier:
    """Machine tokens only (no Google sign-in configured)."""

    def __init__(self, token_path: Path | None):
        self.token_path = token_path

    async def verify_token(self, token: str) -> Any:
        return machine_access_token(token, self.token_path)


def machine_access_token(token: str, token_path: Path | None) -> Any:
    from mcp.server.auth.provider import AccessToken

    name = token_owner(token, load_tokens(token_path))
    if name is None:
        return None
    return AccessToken(
        token=token, client_id="aua-machine-token", scopes=[], subject=f"token:{name}"
    )


class _McpEndpoint:
    """Raw ASGI endpoint, so Starlette routes ``/mcp`` without a trailing-slash redirect."""

    def __init__(self, manager: Any):
        self.manager = manager

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self.manager.handle_request(scope, receive, send)


def build_app(
    *,
    child_command: Sequence[str],
    upload_root: Path,
    download_root: Path,
    workspace_root: Path,
    public_url: str,
    frame_root: Path | None = None,
    token_path: Path | None = None,
    google: Any | None = None,
    idle_timeout: float | None = 3600.0,
    child_exit_grace: float = CHILD_EXIT_GRACE_SECONDS,
) -> Any:
    """The ASGI app: ``/mcp``, OAuth routes when ``google`` is set, file links and ``/healthz``.

    ``google`` is a :class:`mcp_http_auth.GoogleSettings`; without it only machine tokens work.
    """
    import anyio
    from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
    from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
    from mcp.server.auth.routes import build_resource_metadata_url, create_protected_resource_routes
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from pydantic import AnyHttpUrl
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.authentication import AuthenticationMiddleware
    from starlette.requests import Request
    from starlette.responses import FileResponse, JSONResponse, Response
    from starlette.routing import Route

    public_url = public_url.rstrip("/")
    manager = StreamableHTTPSessionManager(
        app=_StdioChildApp(  # type: ignore[arg-type]
            child_command,
            workspace_root=workspace_root,
            env={PUBLIC_URL_ENV: public_url},
            exit_grace=child_exit_grace,
        ),
        session_idle_timeout=idle_timeout,
    )
    routes: list[Any] = []
    resource_metadata_url = None
    if google is not None:
        from .mcp_http_auth import GoogleAuthProvider, auth_routes

        provider = GoogleAuthProvider(google, public_url=public_url, token_path=token_path)
        verifier: Any = provider.token_verifier()
        resource_url = AnyHttpUrl(f"{public_url}/mcp")
        resource_metadata_url = build_resource_metadata_url(resource_url)
        routes += auth_routes(provider)
        routes += create_protected_resource_routes(
            resource_url=resource_url,
            authorization_servers=[AnyHttpUrl(public_url)],
            resource_name="AuA",
        )
    else:
        verifier = _StaticTokenVerifier(token_path)

    async def upload(request: Request) -> Response:
        params = request.path_params
        claimed = claim_upload(
            upload_root, workspace_root, params["grant"], params["secret"], params["name"]
        )
        if claimed is None:
            return JSONResponse(
                {
                    "error": "invalid or expired upload link",
                    "hint": "Ask the upload_url tool for a new one.",
                },
                status_code=404,
            )
        target, unzip = claimed
        target.parent.mkdir(parents=True, exist_ok=True)
        size = 0
        with target.open("wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > UPLOAD_MAX_BYTES:
                    break
                out.write(chunk)
        if size > UPLOAD_MAX_BYTES:
            target.unlink(missing_ok=True)
            return JSONResponse({"error": "file too large"}, status_code=413)
        arrived: dict[str, Any] = {"path": str(target), "bytes": size}
        if unzip:
            try:
                arrived["extracted"] = await anyio.to_thread.run_sync(unzip_next_to, target)
            except ValueError as err:
                return JSONResponse({"error": str(err)}, status_code=400)
        return JSONResponse(arrived)

    async def download(request: Request) -> Response:
        params = request.path_params
        source = claim_download(
            download_root,
            workspace_root,
            params["grant"],
            params["secret"],
            params["name"],
            frame_root=frame_root,
        )
        if source is None:
            return JSONResponse(
                {
                    "error": "invalid or expired download link",
                    "hint": "Ask the download_url tool for a new one.",
                },
                status_code=404,
            )
        # A proxy in front (Cloudflare caches .png, .mp4, .zip …) must not keep the file and
        # serve the one-time link again.
        return FileResponse(source, filename=source.name, headers={"Cache-Control": "no-store"})

    async def healthz(_request: Request) -> JSONResponse:
        from . import __version__

        return JSONResponse({"status": "ok", "version": __version__})

    @asynccontextmanager
    async def lifespan(_app: Any) -> AsyncIterator[None]:
        async with manager.run():
            yield

    routes += [
        Route("/healthz", healthz, methods=["GET"]),
        Route("/files/{grant}/{secret}/{name}", upload, methods=["PUT"]),
        Route("/files/{grant}/{secret}/{name}", download, methods=["GET"]),
        Route(
            "/mcp",
            RequireAuthMiddleware(_McpEndpoint(manager), [], resource_metadata_url),
            methods=["GET", "POST", "DELETE"],
        ),
    ]
    return Starlette(
        routes=routes,
        middleware=[
            Middleware(AuthenticationMiddleware, backend=BearerAuthBackend(verifier)),
            Middleware(AuthContextMiddleware),
        ],
        lifespan=lifespan,
    )


def serve(
    config: Config,
    *,
    host: str,
    port: int,
    tool_profile: str,
    public_url: str | None = None,
    allowed_domains: Sequence[str] = (),
    global_args: Sequence[str] = (),
    idle_timeout: float | None = 3600.0,
) -> None:
    """Run the HTTP server until interrupted (``aua mcp --http``)."""
    import uvicorn

    from .errors import ConfigError
    from .mcp_http_auth import GoogleSettings

    google_id = os.environ.get(GOOGLE_CLIENT_ID_ENV, "").strip()
    google_secret = os.environ.get(GOOGLE_CLIENT_SECRET_ENV, "").strip()
    google = None
    if google_id or google_secret:
        if not (google_id and google_secret):
            raise ConfigError(
                "Google sign-in needs both a client id and a secret",
                hint=f"Set {GOOGLE_CLIENT_ID_ENV} and {GOOGLE_CLIENT_SECRET_ENV}.",
            )
        if not allowed_domains:
            raise ConfigError(
                "Google sign-in needs at least one allowed domain",
                hint="Pass --allow-domain example.com; other Google accounts are refused.",
            )
        google = GoogleSettings(
            client_id=google_id,
            client_secret=google_secret,
            allowed_domains=tuple(d.lower() for d in allowed_domains),
        )
    elif not load_tokens():
        raise ConfigError(
            "nobody could connect: no Google sign-in and no machine tokens",
            hint=(
                f"Set {GOOGLE_CLIENT_ID_ENV}/{GOOGLE_CLIENT_SECRET_ENV} with --allow-domain, "
                "or create a token with `aua mcp-token add <name>`."
            ),
        )
    _prune(workspaces_dir(config), time.time(), WORKSPACE_KEEP_SECONDS)
    app = build_app(
        child_command=default_child_command(global_args, tool_profile),
        upload_root=uploads_dir(config),
        download_root=downloads_dir(config),
        workspace_root=workspaces_dir(config),
        frame_root=frames_dir(config),
        public_url=public_url or f"http://{host}:{port}",
        google=google,
        idle_timeout=idle_timeout,
    )
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="warning",
        proxy_headers=True,
        timeout_keep_alive=KEEP_ALIVE_SECONDS,
    )
