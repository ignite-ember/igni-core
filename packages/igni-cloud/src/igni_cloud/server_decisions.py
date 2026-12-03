"""The decisions service as igni server relays it: ``{api_url}/v1/decisions``, with the VM's own token.

The operator runs the service beside igni server; a VM needs only the
server's address it already has. A server with none answers ``503`` with
``Retry-After``, which :class:`~igni_core.core.decisions.laya.Laya` keeps
until it is worth asking again.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import ClassVar

import httpx

from igni_cloud.mcp_approvals import ConfiguredApiUrl, SessionToken
from igni_core.core.decisions.endpoints import Connection
from igni_core.core.decisions.schemas import DecisionsUnavailable


class ServerDecisions:
    """igni server's relay to the decisions service, asked with the token the VM holds."""

    ROOT: ClassVar[str] = "/v1/decisions"

    def __init__(
        self,
        *,
        api_url: Callable[[], str | None] | None = None,
        token: Callable[[], str | None] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_url = api_url or ConfiguredApiUrl()
        self._token = token or SessionToken()
        self._transport = transport

    def connection(self) -> Connection:
        api_url = self._api_url()
        if not api_url:
            raise DecisionsUnavailable("igni server's address is not configured")
        token = self._token()
        if not token:
            raise DecisionsUnavailable("this workspace is not signed in to igni server yet")
        return Connection(
            base_url=api_url.rstrip("/"), token=token, root=self.ROOT, transport=self._transport
        )

    def lost(self) -> None:
        return None


__all__ = ["ServerDecisions"]
