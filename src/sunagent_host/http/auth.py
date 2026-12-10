"""Access control strategies for the host HTTP binding.

Authentication is a strategy object, not a boolean: a browser wants Basic
auth (it shows its own prompt and caches the credentials), a native shell or a
sidecar wants a bearer token, and a local-only process may want none at all.
``create_app(auth=...)`` installs whichever one the domain App chose.

Authentication is off by default: the host is a local tool, and a tool that
asks for a password on every start is a tool people leave running without one.
When it is off, the launcher says so, because the host can run shell commands
and "only on localhost" is not a property a server keeps by itself.
"""

from __future__ import annotations

import base64
import binascii
import os
import secrets
from typing import NamedTuple

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send


USER_ENV = "SUNAGENT_HOST_AUTH_USER"
PASSWORD_ENV = "SUNAGENT_HOST_AUTH_PASSWORD"
TOKEN_ENV = "SUNAGENT_HOST_AUTH_TOKEN"
# The web console predates the host package; keep reading its variables so an
# existing deployment boots with the same password.
_LEGACY_USER_ENV = "AGENT_RUNTIME_WEBUI_AUTH_USER"
_LEGACY_PASSWORD_ENV = "AGENT_RUNTIME_WEBUI_AUTH_PASSWORD"
DEFAULT_USER = "admin"
REALM = "SunAgent"


class Credentials(NamedTuple):
    """The one pair of credentials Basic auth accepts."""

    username: str
    password: str


def _env(name: str, legacy: str | None = None) -> str | None:
    value = os.getenv(name)
    if value is None and legacy is not None:
        value = os.getenv(legacy)
    return value


def credentials_from_env() -> Credentials | None:
    """Read Basic credentials from the environment.

    Both variables are needed; the user name is the switch. The
    password is read verbatim: no trimming, no defaults, and a
    password that is only whitespace still counts as a password.
    """
    user = (_env(USER_ENV, _LEGACY_USER_ENV) or "").strip()
    password = _env(PASSWORD_ENV, _LEGACY_PASSWORD_ENV)
    if not user or not password:
        return None
    return Credentials(username=user, password=password)


def token_from_env() -> str | None:
    """Read a bearer token from the environment, if one is set."""
    token = (os.getenv(TOKEN_ENV) or "").strip()
    return token or None


def auth_warning() -> str | None:
    """Why the host is served without a password, or ``None``."""
    if credentials_from_env() is not None or token_from_env() is not None:
        return None
    raw_user = (_env(USER_ENV, _LEGACY_USER_ENV) or "").strip()
    raw_password = _env(PASSWORD_ENV, _LEGACY_PASSWORD_ENV)
    if raw_user and not raw_password:
        return f"{USER_ENV} is set but {PASSWORD_ENV} is not"
    if raw_password and not raw_user:
        return f"{PASSWORD_ENV} is set but {USER_ENV} is not"
    return "neither a user name, a password, nor a token is configured"


class BasicAuthMiddleware:
    """Require the right credentials on every request.

    Written as plain ASGI so it also covers mounted static files, and so it
    does not wrap the event stream: the SSE response must reach the browser as
    one long-lived response, not a buffered one.
    """

    def __init__(self, app: ASGIApp, credentials: Credentials,
                 realm: str = REALM) -> None:
        self.app = app
        self.credentials = credentials
        self.realm = realm
        self._expected = (f"{credentials.username}:"
                          f"{credentials.password}").encode("utf-8")

    async def __call__(self, scope: Scope, receive: Receive,
                       send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if not self._authorized(scope):
            await self._challenge(send)
            return
        await self.app(scope, receive, send)

    def _authorized(self, scope: Scope) -> bool:
        """Check the ``Authorization`` header of one request."""
        raw = Headers(scope=scope).get("authorization", "")
        scheme, _, payload = raw.partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            decoded = base64.b64decode(payload.strip(), validate=True)
        except (binascii.Error, ValueError):
            return False
        return secrets.compare_digest(decoded, self._expected)

    async def _challenge(self, send: Send) -> None:
        """Answer with ``401`` and ask the browser for credentials."""
        body = b"authentication required\n"
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"www-authenticate",
                 f'Basic realm="{self.realm}"'.encode("utf-8")),
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        })
        await send({"type": "http.response.body", "body": body})


class BearerTokenMiddleware:
    """Require ``Authorization: Bearer <token>`` on every request.

    A native shell or sidecar has no browser prompt to fall back on, so it
    sends the token itself; the token exists only in memory and the
    environment, never on disk.
    """

    def __init__(self, app: ASGIApp, token: str,
                 realm: str = REALM) -> None:
        self.app = app
        self._expected = token.encode("utf-8")
        self.realm = realm

    async def __call__(self, scope: Scope, receive: Receive,
                       send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if not self._authorized(scope):
            await self._challenge(send)
            return
        await self.app(scope, receive, send)

    def _authorized(self, scope: Scope) -> bool:
        raw = Headers(scope=scope).get("authorization", "")
        scheme, _, payload = raw.partition(" ")
        if scheme.lower() != "bearer":
            return False
        return secrets.compare_digest(payload.strip().encode("utf-8"),
                                      self._expected)

    async def _challenge(self, send: Send) -> None:
        body = b"authentication required\n"
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"www-authenticate",
                 f'Bearer realm="{self.realm}"'.encode("utf-8")),
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        })
        await send({"type": "http.response.body", "body": body})


class BasicAuth:
    """Strategy: HTTP Basic authentication with one credential pair."""

    def __init__(self, username: str, password: str, realm: str = REALM) -> None:
        self.credentials = Credentials(username=username, password=password)
        self.realm = realm

    @classmethod
    def from_env(cls) -> "BasicAuth | None":
        """Basic auth from the environment, or ``None`` when unconfigured."""
        credentials = credentials_from_env()
        if credentials is None:
            return None
        return cls(credentials.username, credentials.password)

    def install(self, app: object) -> None:
        app.add_middleware(BasicAuthMiddleware,  # type: ignore[attr-defined]
                           credentials=self.credentials, realm=self.realm)


class BearerToken:
    """Strategy: a single bearer token."""

    def __init__(self, token: str, realm: str = REALM) -> None:
        self.token = token
        self.realm = realm

    @classmethod
    def from_env(cls) -> "BearerToken | None":
        token = token_from_env()
        return cls(token) if token is not None else None

    def install(self, app: object) -> None:
        app.add_middleware(BearerTokenMiddleware,  # type: ignore[attr-defined]
                           token=self.token, realm=self.realm)


__all__ = [
    "PASSWORD_ENV",
    "REALM",
    "TOKEN_ENV",
    "USER_ENV",
    "BasicAuth",
    "BasicAuthMiddleware",
    "BearerToken",
    "BearerTokenMiddleware",
    "Credentials",
    "auth_warning",
    "credentials_from_env",
    "token_from_env",
]
