"""MCP (Model Context Protocol) RPCs.

Single-class controller — :class:`McpController` — bound to the
:class:`Session` it drives. Every panel operation and every
lifecycle hook lives as a method here; ``BackendServer`` reaches
it via the ``.mcp`` cached-controller property and forwards its
own wire delegates one-liner-style.

Methods:

* :meth:`McpController.ensure` — initialise MCP connections on
  startup.
* :meth:`McpController.toggle` — connect/disconnect one server
  and rebuild the team's MCP tools so the change is live for the
  next agent turn.
* :meth:`McpController.connect` / :meth:`McpController.disconnect`
  — single-server wrappers split for panel ergonomics.
* :meth:`McpController.status` — typed :class:`McpServerStatus`
  rows for every configured server.
* :meth:`McpController.servers` — :class:`MCPServerSummary` rows
  (cheap ``(name, connected)`` projection).
* :meth:`McpController.server_details` — :class:`MCPServerSnapshot`
  rows for the fully-expanded panel row (tools + resources +
  prompts + error + policy state).
* :meth:`McpController.set_tool_enabled` — enable/disable a
  single tool on a server; state persists to
  ``<project>/.igni/mcp-tool-state.json``.

Wire shapes live in :mod:`igni_core.backend.schemas_mcp` and
are re-exported here so existing ``from
igni_core.backend.server_mcp import MCPToolToggleResult``
imports keep working.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from igni_core.backend.schemas_mcp import (
    McpApproval,
    MCPServerSnapshot,
    MCPServerSummary,
    McpSessionHeaders,
    MCPToolToggleResult,
)
from igni_core.protocol import messages as msg

if TYPE_CHECKING:
    from igni_core.core.session import Session
    from igni_core.core.session.schemas import McpInitResult, McpServerStatus


__all__ = [
    "McpApproval",
    "MCPServerSnapshot",
    "MCPServerSummary",
    "MCPToolToggleResult",
    "McpController",
]


class McpController:
    """MCP lifecycle + panel RPCs for a single :class:`Session`."""

    def __init__(self, session: Session) -> None:
        self._session = session

    async def ensure(self) -> McpInitResult:
        """Initialize MCP connections.

        Returns the Pattern-3 :class:`McpInitResult` envelope
        (``connected`` / ``failed`` / ``rebuilt`` / ``skipped_reason``)
        surfaced by :meth:`McpLifecycleCoordinator.ensure_mcp` — the RPC layer
        serialises via ``.model_dump()`` so the wire payload stays
        dict-shaped for legacy consumers that used to see ``None``."""
        return await self._session.startup.ensure_mcp()

    async def toggle(self, server_name: str, connect: bool) -> msg.Info | msg.Error:
        """Connect or disconnect an MCP server.

        A connect that failed answers with the reason, as :meth:`connect`
        does, and rebuilds nothing; it used to answer "MCP connected".
        """
        mgr = self._session.mcp_manager
        if connect:
            result = await mgr.connect(server_name)
            self._session.mcp_failures.record(server_name, result)
            if not result.ok:
                return msg.Error(text=f"Could not connect MCP {server_name}: {result.reason}")
        else:
            await mgr.disconnect_one(server_name)
            self._session.mcp_failures.record(server_name, None)
        self._session.startup.rebuild_mcp()
        return msg.Info(text=f"MCP {'connected' if connect else 'disconnected'}: {server_name}")

    def status(self) -> list[McpServerStatus]:
        """Get MCP server connection status."""
        return self._session.mcp_lifecycle.status()

    def set_tool_enabled(self, server: str, tool: str, enabled: bool) -> MCPToolToggleResult:
        """Enable or disable a single tool on an MCP server.

        Disabled tools are still listed by :meth:`server_details`
        with ``disabled: true`` so the panel can render them muted,
        but they're removed from the live ``MCPTools.functions``
        dict so the next agent run won't see them. State persists
        to ``<project>/.igni/mcp-tool-state.json``.
        """
        self._session.mcp_manager.set_tool_enabled(server, tool, enabled)
        return MCPToolToggleResult(server=server, tool=tool, enabled=enabled)

    async def server_details(self) -> list[MCPServerSnapshot]:
        """Full MCP server info for the panel UI."""
        mgr = self._session.mcp_manager
        failures = self._session.mcp_failures
        return [
            await MCPServerSnapshot.from_manager(mgr, name, failures=failures)
            for name in mgr.list_servers()
        ]

    def servers(self) -> list[MCPServerSummary]:
        """MCP server info for the panel — cheaper subset of
        :meth:`server_details` used when the panel just needs the
        connected-flag column, not the tools/resources per-row
        payload."""
        mgr = self._session.mcp_manager
        return [MCPServerSummary.from_manager(mgr, name) for name in mgr.list_servers()]

    async def connect(self, server_name: str) -> msg.Info:
        """Connect a single MCP server.

        A server that did not connect — not configured, refused by policy,
        no tools, denied — fails the call with the reason, which is also
        kept for ``get_mcp_server_details``. It used to answer "Connected"
        whatever happened.
        """
        result = await self._session.mcp_manager.connect(server_name)
        self._session.mcp_failures.record(server_name, result)
        if not result.ok:
            raise ValueError(f"Could not connect MCP {server_name}: {result.reason}")
        self._session.startup.rebuild_mcp()
        return msg.Info(text=f"Connected MCP: {server_name}")

    def approvals(self) -> list[McpApproval]:
        """Every configured server that needs a first-use approval, and whether it has one.

        An extension's own service is approved by its install and is not
        listed.
        """
        mgr = self._session.mcp_manager
        return [
            McpApproval(
                name=name,
                source=config.source,
                source_path=config.source_path,
                approved=mgr.approvals.is_approved(name, config.source_path),
            )
            for name, config in mgr.configs.items()
            if config.source != "extension"
        ]

    async def set_approval(self, server_name: str, approved: bool) -> McpApproval:
        """Approve a configured server, or withdraw its approval.

        Approving only records it: the server connects on the next connect
        (``mcp_connect``) or start. Withdrawing disconnects it if it is
        connected. Raises :class:`ValueError` for a server not configured,
        an extension's, or an approval that cannot be withdrawn here.
        """
        mgr = self._session.mcp_manager
        config = mgr.configs.get(server_name)
        if config is None:
            raise ValueError(f"No MCP server named {server_name!r} is configured")
        if config.source == "extension":
            raise ValueError(f"{server_name!r} is an extension's service, approved by its install")
        if approved:
            mgr.approvals.approve(server_name, config.source_path)
        else:
            if not mgr.approvals.revoke(server_name, config.source_path):
                raise ValueError(
                    f"The approval of {server_name!r} from {config.source_path} cannot be "
                    "withdrawn here"
                )
            if server_name in mgr.list_connected():
                await self.disconnect(server_name)
        return McpApproval(
            name=server_name,
            source=config.source,
            source_path=config.source_path,
            approved=mgr.approvals.is_approved(server_name, config.source_path),
        )

    async def set_session_headers(
        self, server_name: str, headers: dict[str, str]
    ) -> McpSessionHeaders:
        """Send ``headers`` to the server from now on, in this session; a connected one reconnects."""
        mgr = self._session.mcp_manager
        result = await mgr.set_session_headers(server_name, headers)
        error = ""
        if result is not None:
            self._session.mcp_failures.record(server_name, result)
            if result.ok:
                self._session.startup.rebuild_mcp()
            else:
                error = result.reason
        return McpSessionHeaders(
            name=server_name,
            header_names=mgr.session_header_names(server_name),
            connected=server_name in mgr.list_connected(),
            error=error,
        )

    async def disconnect(self, server_name: str) -> msg.Info:
        """Disconnect a single MCP server."""
        await self._session.mcp_manager.disconnect_one(server_name)
        self._session.mcp_failures.record(server_name, None)
        self._session.startup.rebuild_mcp()
        return msg.Info(text=f"Disconnected MCP: {server_name}")
