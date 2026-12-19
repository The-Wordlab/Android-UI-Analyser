"""Google sign-in for ``aua mcp --http``: an MCP OAuth server that lets in allowed domains only.

MCP clients (Claude Code, claude.ai connectors) register themselves and run the standard MCP
OAuth flow against this server. Its ``/authorize`` sends the person on to Google; Google's
answer comes back to ``/oauth/google/callback``, where only a verified account of an allowed
Google Workspace domain gets an authorization code. Issued tokens are stored as hashes, so
sign-ins survive a restart; machine tokens from ``aua mcp-token`` keep working alongside.
"""

from __future__ import annotations

import html
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from .config import user_config_path
from .mcp_http import _digest, _write_private_json, machine_access_token

GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
CALLBACK_PATH = "/oauth/google/callback"
STATE_FILE_NAME = "mcp-oauth.json"
ACCESS_TOKEN_SECONDS = 24 * 3600
REFRESH_TOKEN_SECONDS = 30 * 24 * 3600
CODE_SECONDS = 5 * 60
PENDING_SECONDS = 10 * 60


@dataclass(frozen=True)
class GoogleSettings:
    client_id: str
    client_secret: str
    allowed_domains: tuple[str, ...]


class SignInRefused(Exception):
    """Shown to the person in the browser; never contains anything they sent."""


class GoogleAuthProvider:
    """``OAuthAuthorizationServerProvider`` for the MCP SDK, with Google as the identity check."""

    def __init__(
        self,
        google: GoogleSettings,
        *,
        public_url: str,
        token_path: Path | None = None,
        state_path: Path | None = None,
        http_client: Callable[[], Any] | None = None,
    ):
        self.google = google
        self.public_url = public_url.rstrip("/")
        self.token_path = token_path
        self.state_path = state_path or user_config_path().parent / STATE_FILE_NAME
        self._pending: dict[str, tuple[str, Any, float]] = {}
        self._codes: dict[str, Any] = {}
        self._http_client = http_client or _default_http_client

    # -- stored clients and tokens ---------------------------------------------------

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {}
        for key in ("clients", "access", "refresh"):
            state.setdefault(key, {})
        return state

    def _save(self, state: dict[str, dict[str, Any]]) -> None:
        now = time.time()
        for key in ("access", "refresh"):
            state[key] = {d: entry for d, entry in state[key].items() if entry["expires_at"] > now}
        _write_private_json(self.state_path, state)

    def token_verifier(self) -> Any:
        from mcp.server.auth.provider import ProviderTokenVerifier

        return ProviderTokenVerifier(self)

    # -- client registration ----------------------------------------------------------

    async def get_client(self, client_id: str) -> Any:
        from mcp.shared.auth import OAuthClientInformationFull

        data = self._load()["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(data) if data else None

    async def register_client(self, client_info: Any) -> None:
        state = self._load()
        state["clients"][client_info.client_id] = client_info.model_dump(
            mode="json", exclude_none=True
        )
        self._save(state)

    # -- the sign-in round trip ---------------------------------------------------------

    async def authorize(self, client: Any, params: Any) -> str:
        now = time.time()
        self._pending = {k: v for k, v in self._pending.items() if v[2] > now}
        state = secrets.token_urlsafe(32)
        self._pending[state] = (client.client_id, params, now + PENDING_SECONDS)
        query = {
            "client_id": self.google.client_id,
            "redirect_uri": self.public_url + CALLBACK_PATH,
            "response_type": "code",
            "scope": "openid email",
            "state": state,
            "prompt": "select_account",
        }
        if len(self.google.allowed_domains) == 1:
            query["hd"] = self.google.allowed_domains[0]
        return f"{GOOGLE_AUTHORIZE_URL}?{urlencode(query)}"

    async def complete_google_login(self, state: str, google_code: str) -> str:
        """Check the Google account and return the redirect back to the MCP client."""
        from mcp.server.auth.provider import AuthorizationCode, construct_redirect_uri

        pending = self._pending.pop(state, None)
        if pending is None or pending[2] < time.time():
            raise SignInRefused(
                "This sign-in link expired. Start the connection again from your MCP client."
            )
        client_id, params, _ = pending
        email = await self._google_account(google_code)
        code = AuthorizationCode(
            code=secrets.token_urlsafe(32),
            scopes=params.scopes or [],
            expires_at=time.time() + CODE_SECONDS,
            client_id=client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
            subject=email,
        )
        self._codes[code.code] = code
        return construct_redirect_uri(str(params.redirect_uri), code=code.code, state=params.state)

    async def _google_account(self, google_code: str) -> str:
        """The verified email of an allowed-domain account, or :class:`SignInRefused`."""
        async with self._http_client() as http:
            token = await http.post(
                GOOGLE_TOKEN_URL,
                data={
                    "code": google_code,
                    "client_id": self.google.client_id,
                    "client_secret": self.google.client_secret,
                    "redirect_uri": self.public_url + CALLBACK_PATH,
                    "grant_type": "authorization_code",
                },
            )
            if token.status_code != 200:
                raise SignInRefused("Google did not confirm the sign-in. Try again.")
            info = await http.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {token.json()['access_token']}"},
            )
            if info.status_code != 200:
                raise SignInRefused("Google did not return the account. Try again.")
        account = info.json()
        email = str(account.get("email", "")).lower()
        domain = str(account.get("hd", "")).lower()
        if not account.get("email_verified") or domain not in self.google.allowed_domains:
            allowed = ", ".join(self.google.allowed_domains)
            raise SignInRefused(f"Only Google Workspace accounts of {allowed} can use this server.")
        if not email.endswith("@" + domain):
            raise SignInRefused(
                "This Google account's email does not belong to its Workspace domain."
            )
        return email

    # -- codes and tokens -------------------------------------------------------------------

    async def load_authorization_code(self, client: Any, authorization_code: str) -> Any:
        code = self._codes.get(authorization_code)
        if code is None or code.client_id != client.client_id or code.expires_at < time.time():
            return None
        return code

    async def exchange_authorization_code(self, client: Any, authorization_code: Any) -> Any:
        self._codes.pop(authorization_code.code, None)
        return self._issue(
            client.client_id,
            authorization_code.scopes,
            authorization_code.subject,
            authorization_code.resource,
        )

    async def load_refresh_token(self, client: Any, refresh_token: str) -> Any:
        from mcp.server.auth.provider import RefreshToken

        entry = self._load()["refresh"].get(_digest(refresh_token))
        if (
            entry is None
            or entry["client_id"] != client.client_id
            or entry["expires_at"] < time.time()
        ):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=entry["client_id"],
            scopes=entry["scopes"],
            expires_at=entry["expires_at"],
            subject=entry["subject"],
        )

    async def exchange_refresh_token(
        self, client: Any, refresh_token: Any, scopes: list[str]
    ) -> Any:
        state = self._load()
        entry = state["refresh"].pop(_digest(refresh_token.token), None) or {}
        self._save(state)
        return self._issue(
            client.client_id,
            scopes or refresh_token.scopes,
            refresh_token.subject,
            entry.get("resource"),
        )

    def _issue(
        self, client_id: str, scopes: list[str], subject: str | None, resource: str | None
    ) -> Any:
        from mcp.shared.auth import OAuthToken

        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        grant = {"client_id": client_id, "scopes": scopes, "subject": subject, "resource": resource}
        state = self._load()
        state["access"][_digest(access)] = {**grant, "expires_at": now + ACCESS_TOKEN_SECONDS}
        state["refresh"][_digest(refresh)] = {**grant, "expires_at": now + REFRESH_TOKEN_SECONDS}
        self._save(state)
        return OAuthToken(
            access_token=access,
            expires_in=ACCESS_TOKEN_SECONDS,
            refresh_token=refresh,
            scope=" ".join(scopes) or None,
        )

    async def load_access_token(self, token: str) -> Any:
        from mcp.server.auth.provider import AccessToken

        entry = self._load()["access"].get(_digest(token))
        if entry is not None and entry["expires_at"] > time.time():
            return AccessToken(
                token=token,
                client_id=entry["client_id"],
                scopes=entry["scopes"],
                expires_at=entry["expires_at"],
                subject=entry["subject"],
                resource=entry.get("resource"),
            )
        return machine_access_token(token, self.token_path)

    async def revoke_token(self, token: Any) -> None:
        state = self._load()
        digest = _digest(token.token)
        state["access"].pop(digest, None)
        state["refresh"].pop(digest, None)
        self._save(state)


def _default_http_client() -> Any:
    import httpx

    return httpx.AsyncClient(timeout=15)


def _page(message: str) -> str:
    return f"<!doctype html><title>AuA sign-in</title><p>{html.escape(message)}</p>"


def auth_routes(provider: GoogleAuthProvider) -> list[Any]:
    """The SDK's OAuth endpoints plus the Google callback."""
    from mcp.server.auth.routes import create_auth_routes
    from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
    from pydantic import AnyHttpUrl
    from starlette.requests import Request
    from starlette.responses import HTMLResponse, RedirectResponse, Response
    from starlette.routing import Route

    async def google_callback(request: Request) -> Response:
        state = request.query_params.get("state", "")
        code = request.query_params.get("code", "")
        if request.query_params.get("error") or not state or not code:
            return HTMLResponse(_page("Sign-in was cancelled."), status_code=400)
        try:
            redirect = await provider.complete_google_login(state, code)
        except SignInRefused as refused:
            return HTMLResponse(_page(str(refused)), status_code=403)
        return RedirectResponse(redirect, status_code=302)

    routes = create_auth_routes(
        provider,
        issuer_url=AnyHttpUrl(provider.public_url),
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    )
    return [*routes, Route(CALLBACK_PATH, google_callback, methods=["GET"])]
