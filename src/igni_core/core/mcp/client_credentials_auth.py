"""Bearer tokens for an MCP server from the OAuth client-credentials grant, refreshed as they age."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, Callable, Generator
from typing import NoReturn

import httpx2
from pydantic import ValidationError

from igni_core.core.activity.http import busy_call
from igni_core.core.mcp.oauth_schemas import MCPClientCredentials, TokenAnswer
from igni_core.core.shell_secrets.holder import ShellSecrets

logger = logging.getLogger(__name__)


class TokenRefused(Exception):
    """The token endpoint did not give a token; the message never quotes its body."""


class ClientCredentialsAuth(httpx2.Auth):
    """Sends ``Authorization: Bearer <token>`` on every request to the server.

    The token is fetched once and kept until shortly before it expires; a
    ``401`` from the server fetches a new one and tries the request once more.
    The token and the client secret are masked in every tool output, and
    never logged.
    """

    #: How long before its expiry a token is replaced.
    REFRESH_BEFORE = 60.0
    #: How long a token is taken to last when the server does not say.
    DEFAULT_LIFETIME = 3600.0
    #: How long the token request may take.
    TIMEOUT = 15.0

    def __init__(
        self,
        server: str,
        credentials: MCPClientCredentials,
        client_id: str,
        client_secret: str,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._server = server
        self._credentials = credentials
        self._client_id = client_id
        self._client_secret = client_secret
        self._transport = transport
        self._clock = clock or time.monotonic
        self._token = ""
        self._expires_at = 0.0
        self._lock = asyncio.Lock()
        self.fetched = 0
        ShellSecrets.mask_also(self._mask_owner, {f"oauth:{server}/client_secret": client_secret})

    @property
    def _mask_owner(self) -> str:
        return f"mcp-oauth:{id(self):x}:{self._server}"

    def close(self) -> None:
        """Stop masking what this auth held."""
        ShellSecrets.unmask(self._mask_owner)

    def sync_auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response]:
        _sync_unsupported()
        yield request  # pragma: no cover — unreachable, keeps this a generator

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        token = await self.token()
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            token = await self.token(stale=token)
            request.headers["Authorization"] = f"Bearer {token}"
            yield request

    async def token(self, stale: str = "") -> str:
        """A token that is not ``stale`` and has time left, fetched when there is none."""
        async with self._lock:
            fresh = self._token and self._token != stale
            if fresh and self._clock() < self._expires_at - self.REFRESH_BEFORE:
                return self._token
            answer = await self._fetch()
            lifetime = answer.expires_in if answer.expires_in else self.DEFAULT_LIFETIME
            self._token = answer.access_token
            self._expires_at = self._clock() + lifetime
            ShellSecrets.mask_also(
                self._mask_owner,
                {
                    f"oauth:{self._server}/client_secret": self._client_secret,
                    f"oauth:{self._server}/token": self._token,
                },
            )
            return self._token

    async def _fetch(self) -> TokenAnswer:
        form = {
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "client_secret": self._client_secret,
        }
        if self._credentials.scopes:
            form["scope"] = " ".join(self._credentials.scopes)
        if self._credentials.audience:
            form["audience"] = self._credentials.audience
        url = self._credentials.token_url
        try:
            async with (
                busy_call(f"mcp-oauth:{self._server}", "fetching an MCP server's token"),
                httpx2.AsyncClient(timeout=self.TIMEOUT, transport=self._transport) as http,
            ):
                response = await http.post(url, data=form, headers={"Accept": "application/json"})
        except httpx2.HTTPError as exc:
            raise TokenRefused(
                f"the token endpoint {url} could not be reached ({type(exc).__name__})"
            ) from None
        self.fetched += 1
        if response.status_code != 200:
            # Never the body: an error answer can quote what was sent.
            raise TokenRefused(f"the token endpoint {url} answered {response.status_code}")
        try:
            return TokenAnswer.model_validate(response.json())
        except (ValueError, ValidationError):
            raise TokenRefused(f"the token endpoint {url} answered without a token") from None


def _sync_unsupported() -> NoReturn:
    raise RuntimeError("ClientCredentialsAuth is for igni's async MCP client only")


__all__ = ["ClientCredentialsAuth", "TokenRefused"]
