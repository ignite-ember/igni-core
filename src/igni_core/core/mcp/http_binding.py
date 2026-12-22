"""The ``sse`` and ``http`` (streamable HTTP) transports for Agno's :class:`MCPTools`.

Agno would open these itself, but its connection lives in whichever task
entered it, so a session closed from another task could only be dropped.
Here the transport is driven the way the stdio one is: an
:class:`OwnedConnection` enters it in a task of its own, with the server's
headers, and the session is spliced into the :class:`MCPTools` handle.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from igni_core.core.mcp.naming import tool_name_prefix
from igni_core.core.mcp.owned_connection import OwnedConnection
from igni_core.core.mcp.tool_errors import raise_on_failure

try:
    from agno.tools.mcp import MCPTools
    from mcp import ClientSession
    from mcp.client.sse import sse_client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    from igni_core.core.mcp.request_meta import RequestMetaSession
except ImportError:  # pragma: no cover — exercised by test_connect_import_error
    MCPTools = None  # type: ignore[assignment,misc]
    ClientSession = None  # type: ignore[assignment,misc]
    RequestMetaSession = None  # type: ignore[assignment,misc]

if TYPE_CHECKING:
    from igni_core.core.mcp.config import MCPServerConfig


class HttpMCPBinding:
    """Opens an ``sse`` or ``http`` server as an :class:`MCPTools` handle, with headers."""

    async def open(
        self, name: str, config: MCPServerConfig, headers: dict[str, str], *, auth: Any = None
    ) -> Any:
        """The connected handle; its connection is closed by ``close`` from any task.

        ``auth`` (an ``httpx2.Auth``) adds the server's OAuth token to every request.
        """
        transport = str(getattr(config.type, "value", config.type))
        agno_transport = "sse" if transport == "sse" else "streamable-http"
        mcp_tools = MCPTools(
            url=config.url, transport=agno_transport, tool_name_prefix=tool_name_prefix(name)
        )
        read_timeout = float(getattr(mcp_tools, "timeout_seconds", 30) or 30)

        def session_for(read: Any, write: Any) -> Any:
            if RequestMetaSession is not None:
                return RequestMetaSession(
                    read,
                    write,
                    read_timeout_seconds=read_timeout,
                    request_meta=None,
                    busy_holder=f"mcp:{name}",
                    person_wait_key=name,
                )
            return ClientSession(read, write, read_timeout_seconds=read_timeout)

        def open_streams() -> contextlib.AbstractAsyncContextManager[Any]:
            if transport == "sse":
                return sse_client(config.url, headers=headers or None, auth=auth)
            return _streamable(config.url, headers, auth)

        connection = OwnedConnection(open_streams, session_for=session_for, name=name)
        mcp_tools.session = await connection.open()
        mcp_tools._context = connection  # type: ignore[assignment]
        mcp_tools._active_contexts = [connection]
        try:
            await mcp_tools.initialize()
        except BaseException:
            await connection.aclose()
            raise
        raise_on_failure(mcp_tools)
        return mcp_tools


@contextlib.asynccontextmanager
async def _streamable(url: str, headers: dict[str, str], auth: Any) -> AsyncIterator[Any]:
    """The streamable HTTP streams, over an HTTP client that sends ``headers`` and ``auth``."""
    async with (
        create_mcp_http_client(headers=headers or None, auth=auth) as http_client,
        streamable_http_client(url, http_client=http_client) as streams,
    ):
        yield streams


__all__ = ["HttpMCPBinding"]
