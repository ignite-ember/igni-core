"""MCP client manager — orchestrates connections to external MCP servers.

Reference subsystem manager (cited in ``CODE_STANDARDS.md``).
Owns the lifecycle: config lookup → gate checks →
transport-specific open → tool-filter application → cache the
live handle. Every previously-inlined concern lives in a
focused collaborator now:

* :class:`~igni_core.core.mcp.config.MCPConfigLoader` — loads
  ``.mcp.json`` / managed-settings config.
* :class:`~igni_core.core.mcp.approval.MCPApprovalManager` —
  first-use user-approval prompt.
* :class:`~igni_core.core.mcp.tool_filter.MCPToolFilter` —
  per-tool enable/disable (composed as :attr:`_tool_filter`).
* :class:`~igni_core.core.mcp.stdio_binding.StdioMCPBinding` —
  the stdio adapter that encapsulates every Agno
  :class:`MCPTools` private-attr write behind one named seam.
* :class:`~igni_core.core.mcp.schemas.MCPConnectResult` —
  the explicit Result type :meth:`connect` returns; callers
  branch on ``result.ok`` and read ``result.reason`` for the
  failure explanation.

Wire shapes returned by :meth:`get_resources` /
:meth:`get_prompts` / :meth:`list_tool_info` are the Pydantic
models in :mod:`igni_core.core.mcp.schemas` — raw ``dict``
returns no longer cross the RPC boundary.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Optional deps — ``agno[mcp]`` isn't a hard requirement of the base
# install. The module still loads without them; ``connect`` reports
# a clean "not installed" error when the manager tries to use them.
# Matches the ``pwd`` pattern in ``frontend/tui/app.py`` (iter 22).
try:
    from agno.tools.mcp import MCPTools as _MCPTools
except ImportError:  # pragma: no cover — exercised by test_connect_import_error
    _MCPTools = None  # type: ignore[assignment,misc]

from igni_core.core.mcp.approval import MCPApprovalManager
from igni_core.core.mcp.client_credentials_auth import ClientCredentialsAuth, TokenRefused
from igni_core.core.mcp.config import (
    MCP_FILE_SOURCES,
    MCPConfigLoader,
    MCPPolicy,
    MCPServerConfig,
)
from igni_core.core.mcp.header_values import ResolvedHeaders
from igni_core.core.mcp.http_binding import HttpMCPBinding
from igni_core.core.mcp.notification_tap import McpNotificationRouter
from igni_core.core.mcp.schemas import (
    MCPConnectResult,
    MCPPrompt,
    MCPResource,
    MCPToolInfo,
)
from igni_core.core.mcp.stdio_binding import StdioMCPBinding
from igni_core.core.mcp.tool_filter import MCPToolFilter
from igni_core.core.mcp.tool_state import MCPToolStateStore
from igni_core.core.network_policy import NetworkPolicy
from igni_core.core.shell_secrets.holder import ShellSecrets

if TYPE_CHECKING:
    from agno.tools.mcp import MCPTools

    from igni_core.core.mcp.request_meta import RequestMeta

logger = logging.getLogger(__name__)


def _with_stderr(reason: str, stderr_tail: str) -> str:
    if not stderr_tail:
        return reason
    return f"{reason.rstrip('. ')}. Its process said on stderr: {stderr_tail}"


def _no_tools_reason(name: str, *, stderr_tail: str) -> str:
    """Why a connection that listed no tools failed.

    Nearly always a process that exited before it answered, and then
    its stderr is the reason, so it comes first. The IDE hint is for
    the IDE's own MCP server (the one connection where "no tools" means
    a setting is off) and is wrong for anything else — an extension's
    developer was told to check an IDE they were not using.
    """
    if name.startswith("ext:"):
        said = (
            f"Its last lines on stderr: {stderr_tail}"
            if stderr_tail
            else "It wrote nothing to stderr; run its command by hand to see what it does."
        )
        return f"its MCP server returned no tools, or its process exited first. {said}"
    generic = "MCP server connected but returned no tools. Ensure the IDE has MCP support enabled."
    return _with_stderr(generic, stderr_tail)


class MCPClientManager:
    """Manages connections to external MCP servers.

    Focused surface after the extraction refactor: connection
    lifecycle (:meth:`connect`, :meth:`disconnect_all`,
    :meth:`disconnect_one`), client lookup
    (:meth:`get_client`, :meth:`all_clients`, :meth:`get_tool`),
    server enumeration (:meth:`list_servers`, :meth:`list_connected`,
    :meth:`list_required`), and per-tool state delegation to
    the composed :class:`MCPToolFilter`.
    """

    def __init__(
        self,
        project_dir: Path | str | None = None,
        *,
        policy: MCPPolicy | None = None,
        stdio_binding: StdioMCPBinding | None = None,
        group_mcps_dir: Path | None = None,
        network_policy: NetworkPolicy | None = None,
        http_binding: HttpMCPBinding | None = None,
        oauth_transport: Any = None,
    ):
        # ``group_mcps_dir`` is the org's, from the policy cache. It has
        # to arrive here: this is the loader whose result becomes
        # ``configs``. The session also hands a loader to
        # ``PluginLoader.apply_to_mcp``, but that one only ever calls
        # ``load_plugin_servers`` — a group directory passed there was
        # read by nothing.
        #
        # The loader is kept, not thrown away. Its result used to be a
        # one-shot snapshot, so a ``.mcp.json`` added or edited after
        # the backend started was not seen until a restart (campaign
        # R209/R669). :meth:`reload_configs` re-reads it.
        self._loader = MCPConfigLoader(project_dir, group_mcps_dir=group_mcps_dir)
        self.configs = self._loader.load()
        self._clients: dict[str, MCPTools] = {}
        self._approval = MCPApprovalManager()
        self._policy: MCPPolicy = (
            policy if policy is not None else MCPPolicy.from_managed_settings()
        )
        self._project_dir: Path | None = Path(project_dir) if project_dir else None
        #: Which URLs a server reached over the network may be at. The
        #: session passes ``NetworkPolicy.from_settings``; without one
        #: every URL is allowed, as on an install that is not air-gapped.
        self._network_policy = network_policy or NetworkPolicy()
        # Disabled-tools persistence extracted to ``MCPToolStateStore``
        # so this manager stays focused on connection lifecycle.
        # The store is composed by ``MCPToolFilter`` below.
        tool_state = MCPToolStateStore(self._project_dir)
        self._tool_filter = MCPToolFilter(tool_state)
        # Stdio adapter — every ``mcp_tools._*`` private-attr
        # write lives inside :meth:`StdioMCPBinding.open`.
        self._stdio_binding = stdio_binding or StdioMCPBinding(
            StdioMCPBinding.default_errlog_path()
        )
        self._http_binding = http_binding or HttpMCPBinding()
        #: Headers this session adds to a server's own, by server: held in
        #: memory only, and masked wherever a tool's output would show them.
        self._session_headers: dict[str, dict[str, str]] = {}
        #: Each connected server's OAuth auth, by name, closed on its disconnect.
        self._auths: dict[str, ClientCredentialsAuth] = {}
        #: The transport token requests go over; ``None`` for the network (a test hands one).
        self._oauth_transport = oauth_transport
        #: Notification methods outside the MCP specification, and who
        #: takes them — ``notifications/igni/notify`` from an extension
        #: is the first. Applied to every stdio connection opened here.
        self.notifications = McpNotificationRouter()
        #: Asked on every tool call to a server whose config says
        #: ``source == "extension"``, and sent as the call's ``_meta``
        #: (:mod:`igni_core.core.mcp.request_meta`). The extensions layer
        #: sets it: it is how an extension learns whom a call is for.
        self.extension_request_meta: RequestMeta | None = None
        #: The manager the backend's extensions are connected on, when
        #: this is another session's (:meth:`share_extensions_of`).
        self._extensions_owner: MCPClientManager | None = None

    def share_extensions_of(self, owner: MCPClientManager) -> None:
        """Offer this session the extensions connected on ``owner``.

        An extension runs once per backend, connected on the boot
        session's manager; a session a window created had its own manager
        and so none of their tools (EXTENSION_ROUTING_AND_CONCURRENCY.md).
        Its clients are offered here as they are there — connected and
        disconnected by ``owner``, never by this manager.
        """
        if owner is not self:
            self._extensions_owner = owner

    def _shared(self) -> dict[str, MCPTools]:
        """The extension clients connected on the owner, by name."""
        owner = self._extensions_owner
        if owner is None:
            return {}
        return {
            name: client
            for name, client in owner._clients.items()
            if name not in self._clients
            and getattr(owner.configs.get(name), "source", None) == "extension"
        }

    # ── Connection gate ───────────────────────────────────────────

    def _check_connect_gate(self, name: str, config: MCPServerConfig) -> str | None:
        """Run every "should this connect proceed" check.

        Returns ``None`` on green-light or the reason string if
        any gate rejects. Gates fire in order: managed-policy
        deny, managed-policy not-allowed, the air gap (a URL
        server outside the network), user first-use approval,
        MCP SDK availability. Callers wrap the
        returned reason in an :class:`MCPConnectResult.failure`
        and short-circuit.
        """
        if self._policy.is_denied(name):
            logger.warning("MCP '%s' blocked by managed policy (denied)", name)
            return f"Server '{name}' is blocked by admin policy"

        if not self._policy.is_allowed(name):
            logger.warning("MCP '%s' blocked by managed policy (not allowed)", name)
            return f"Server '{name}' is not in the allowed list"

        # Before the approval prompt, so nobody is asked to approve a
        # connection that will not be made. Every transport but stdio
        # is igni opening a socket to ``url``; a stdio server is a local
        # process, and what it reaches is the network's to stop.
        transport = str(getattr(config.type, "value", config.type))
        if transport != "stdio" and config.url and not self._network_policy.allows(config.url):
            logger.warning(
                "MCP '%s' blocked: %s is outside the network (air-gapped)", name, config.url
            )
            return self._network_policy.refusal(config.url, what=f"MCP server '{name}'")
        token_url = config.oauth.token_url if config.oauth is not None else ""
        if transport != "stdio" and token_url and not self._network_policy.allows(token_url):
            logger.warning("MCP '%s' blocked: its token endpoint is outside the network", name)
            return self._network_policy.refusal(
                token_url, what=f"MCP server '{name}'s token endpoint"
            )

        # An extension's own service is approved by the install, not
        # by this prompt. The prompt exists for a threat this is not:
        # ``.mcp.json`` is a file anyone can commit to a public repo
        # or ship in a plugin, so cloning a repo must not be enough to
        # spawn a command. An extension arrives through
        # ``ExtensionInstaller``, which is an explicit administrative
        # act against a validated manifest.
        #
        # Asking twice would also mean extensions could never start
        # anywhere without a terminal: ``check_approval`` fails closed
        # when there is nobody to ask, and a shared backend is exactly
        # that. Managed policy above still applies, so an
        # administrator can still block one by name.
        if config.source != "extension" and not self._approval.check_approval(
            name, config.source_path
        ):
            logger.info("MCP '%s' denied by user approval prompt", name)
            return "User denied MCP server connection"

        if _MCPTools is None:
            logger.warning("MCP connect '%s' failed: missing dependencies", name)
            return "MCP dependencies not installed (pip install agno[mcp])"
        return None

    # ── Connection lifecycle ──────────────────────────────────────

    def register_server(self, config: MCPServerConfig) -> None:
        """Add a server igni configures itself, to connect it by name.

        The extension layer configures an extension's service at
        install time — it is in nobody's ``.mcp.json`` and in no
        managed settings — and then connects to it. Registering it
        here rather than writing into :attr:`configs` keeps the
        manager's own map an implementation detail of the manager.

        Args:
            config: The server to add, under ``config.name``.
        """
        self.configs[config.name] = config

    def unregister_server(self, name: str) -> None:
        """Forget a server :meth:`register_server` added. A no-op when absent."""
        self.configs.pop(name, None)

    async def reload_configs(self) -> list[str]:
        """Re-read the ``.mcp.json`` files and apply what changed.

        The configured servers used to be a one-shot snapshot taken when
        the manager was built, so a ``.mcp.json`` added or edited after
        the backend started was not seen until a restart (campaign
        R209/R669).

        Returns the names whose configuration changed, plus the names
        that are no longer configured at all. Their connections are
        dropped, so the next connect starts the server the file now
        describes instead of reusing the old process.

        Only the file tiers are replaced: the user's own config, the
        project's and the group's. A plugin's bundled servers and an
        extension's own service belong to other layers and stay.
        """
        try:
            fresh = dict(self._loader.load())
        except Exception as exc:  # a broken file must not break a chat
            logger.warning("MCP: could not re-read the MCP config files: %s", exc)
            return []

        previous = {
            name: config
            for name, config in self.configs.items()
            if getattr(config, "source", "") in MCP_FILE_SOURCES
        }
        # A file that is there but cannot be read is treated as absent by
        # the loader. On a reload that would drop every server the file
        # declared, so a half-written file is not taken for a withdrawn
        # one: what that file declared stays as it was.
        unreadable = {str(path) for path in getattr(self._loader, "unreadable_files", set())}
        for name, config in previous.items():
            if config.source_path in unreadable:
                fresh[name] = config
        changed = [
            name
            for name, config in fresh.items()
            if name not in previous or previous[name] != config
        ]
        changed.extend(name for name in previous if name not in fresh)
        if not changed:
            return []

        for name in changed:
            await self.disconnect_one(name)

        kept = {
            name: config
            for name, config in self.configs.items()
            if getattr(config, "source", "") not in MCP_FILE_SOURCES
        }
        # Mutated in place: the session's plugin wiring holds this very
        # dict, and replacing it would leave that wiring behind.
        self.configs.clear()
        self.configs.update(fresh)
        # A plugin or an extension keeps its name even if a config file
        # declares the same one: they were merged in after the file
        # tiers, and that order still holds.
        self.configs.update(kept)
        logger.info(
            "MCP: config re-read; %d server(s) changed: %s",
            len(changed),
            sorted(changed),
        )
        return changed

    async def connect(self, name: str) -> MCPConnectResult:
        """Connect to an MCP server by name.

        Returns an :class:`MCPConnectResult`: on success,
        ``result.ok is True`` and ``result.client`` is the live
        :class:`MCPTools` handle; on failure, ``result.ok is
        False`` and ``result.reason`` is the human-readable
        explanation. Callers should cache the Result at
        connect time — there's no post-hoc ``get_error``
        accessor.
        """
        cached = self._clients.get(name)
        if cached is not None:
            return MCPConnectResult.success(cached)

        config = self.configs.get(name)
        if not config:
            return MCPConnectResult.failure("No config found")

        gate_error = self._check_connect_gate(name, config)
        if gate_error is not None:
            return MCPConnectResult.failure(gate_error)

        try:
            mcp_tools = await self._open_transport(name, config)
        except MCPConnectError as exc:
            return MCPConnectResult.failure(str(exc))
        except Exception as exc:
            logger.warning("MCP connect '%s' failed: %s", name, exc)
            return MCPConnectResult.failure(_with_stderr(str(exc), self._stderr_tail(name, config)))

        if mcp_tools is None:
            # _open_transport already logged and reported via the
            # exception path; this branch keeps the type-checker
            # happy for the "unsupported transport" case where we
            # return None instead of raising.
            return MCPConnectResult.failure(f"Unsupported MCP type: {config.type}")

        # Verify the MCP server actually provides tools.
        functions = getattr(mcp_tools, "functions", None) or {}
        if not functions:
            logger.warning("MCP '%s' connected but has no tools — closing", name)
            try:
                await mcp_tools.__aexit__(None, None, None)
            except Exception as exc:  # pragma: no cover — cleanup best-effort
                logger.debug("MCP '%s' cleanup after empty-tools failed: %s", name, exc)
            return MCPConnectResult.failure(
                _no_tools_reason(name, stderr_tail=self._stderr_tail(name, config))
            )

        # Cache the full functions dict so we can restore an
        # individually-disabled tool without reconnecting later.
        self._tool_filter.snapshot(name, mcp_tools)
        self._clients[name] = mcp_tools
        self._tool_filter.apply(name, mcp_tools)
        return MCPConnectResult.success(mcp_tools)

    def _stdio_tail(self, name: str) -> str:
        tail = getattr(self._stdio_binding, "stderr_tail", None)
        if tail is None:
            return ""
        try:
            result = tail(name)
        except Exception:  # pragma: no cover — a diagnostic must not fail a connect
            return ""
        return result if isinstance(result, str) else ""

    def _stderr_tail(self, name: str, config: MCPServerConfig) -> str:
        """What a stdio server's process last said on stderr, or ``""``."""
        transport = str(getattr(config.type, "value", config.type))
        return self._stdio_tail(name) if transport == "stdio" else ""

    async def _open_transport(self, name: str, config: MCPServerConfig) -> MCPTools | None:
        """Dispatch to the transport-specific opener.

        Raises :class:`MCPConnectError` with a caller-facing
        reason string for config-level failures (missing
        ``url``, empty tool set). Returns ``None`` for the
        unsupported-type case so :meth:`connect` can build the
        Result with the transport type interpolated.
        """
        transport = str(getattr(config.type, "value", config.type))
        if transport in ("sse", "http"):
            if not config.url:
                raise MCPConnectError(f"{transport.upper()} transport requires a 'url' field")
            headers = self._headers_for(name, config)
            auth = await self._oauth_for(name, config, headers)
            # Prefixed as the stdio path is: unprefixed, a server's ``read_file``
            # would shadow — or be shadowed by — the built-in of that name.
            return await self._http_binding.open(name, config, headers, auth=auth)
        if transport == "stdio":
            request_meta = self.extension_request_meta if config.source == "extension" else None
            return await self._stdio_binding.open(
                name, config, notifications=self.notifications, request_meta=request_meta
            )
        return None

    async def disconnect_all(self) -> None:
        """Disconnect from all MCP servers, each closed by the task that owns it."""
        for name, client in list(self._clients.items()):
            # Every connection lives in a task of its own (``OwnedConnection``),
            # so it is closed from here whatever its transport.
            try:
                await client.__aexit__(None, None, None)
            except BaseException as exc:
                logger.debug("MCP '%s' disconnect error (safe to ignore): %s", name, exc)
        # Drop per-server tool-filter snapshots — a subsequent reconnect
        # must re-snapshot the live functions dict, not reuse the stale
        # pre-disconnect one.
        for name in list(self._clients.keys()):
            self._tool_filter.forget(name)
            ShellSecrets.unmask(self._mask_owner(name))
            self._drop_oauth(name)
        self._clients.clear()

    async def disconnect_one(self, name: str) -> bool:
        """Disconnect a single MCP server by name.

        Returns ``True`` if the server was previously connected
        and its connection closed, ``False`` if the server was
        never in the connected set. Every connection is closed by
        the task that owns it, so closing it from here is safe.
        """
        client = self._clients.pop(name, None)
        if client is None:
            return False
        self._tool_filter.forget(name)
        self._drop_oauth(name)
        # Every connection lives in a task of its own (``owned_connection``),
        # so it is closed from any task. Dropped instead, its transport
        # would outlive it and hold the event loop open on exit.
        try:
            await client.__aexit__(None, None, None)
        except BaseException as exc:  # noqa: BLE001 — a close never fails a disconnect
            logger.debug("MCP '%s' disconnect error (safe to ignore): %s", name, exc)
        return True

    # ── Headers ───────────────────────────────────────────────────

    def _headers_for(self, name: str, config: MCPServerConfig) -> dict[str, str]:
        """The headers ``name`` connects with: its own, filled in, then this session's."""
        resolved = ResolvedHeaders.of(config.headers)
        if resolved.refusal:
            raise MCPConnectError(f"MCP server '{name}': {resolved.refusal}")
        headers = {**resolved.values, **self._session_headers.get(name, {})}
        ShellSecrets.mask_also(
            self._mask_owner(name),
            {f"header:{name}/{key}": value for key, value in headers.items()},
        )
        return headers

    def _mask_owner(self, name: str) -> str:
        return f"mcp-headers:{id(self):x}:{name}"

    async def _oauth_for(
        self, name: str, config: MCPServerConfig, headers: dict[str, str]
    ) -> ClientCredentialsAuth | None:
        """The client-credentials auth ``name`` connects with, its first token fetched.

        ``None`` without ``oauth``, or when this session sends its own
        ``Authorization`` (the person's token wins).
        """
        self._drop_oauth(name)
        if config.oauth is None or any(key.lower() == "authorization" for key in headers):
            return None
        filled = ResolvedHeaders.of(
            {"client_id": config.oauth.client_id, "client_secret": config.oauth.client_secret}
        )
        if filled.refusal:
            raise MCPConnectError(f"MCP server '{name}': its oauth settings name {filled.missing}")
        auth = ClientCredentialsAuth(
            name,
            config.oauth,
            filled.values["client_id"],
            filled.values["client_secret"],
            transport=self._oauth_transport,
        )
        try:
            await auth.token()
        except TokenRefused as exc:
            auth.close()
            raise MCPConnectError(f"MCP server '{name}': no OAuth token: {exc}") from None
        self._auths[name] = auth
        return auth

    def _drop_oauth(self, name: str) -> None:
        auth = self._auths.pop(name, None)
        if auth is not None:
            auth.close()

    async def set_session_headers(
        self, name: str, headers: dict[str, str]
    ) -> MCPConnectResult | None:
        """Send ``headers`` to ``name`` from now on, in this session only; ``{}`` drops them.

        Held in memory, never written. A connected server is reconnected
        with them, and that connect's result comes back; ``None`` when the
        server was not connected and takes them on its next connect.
        """
        config = self.configs.get(name)
        if config is None:
            raise ValueError(f"no MCP server {name!r}")
        transport = str(getattr(config.type, "value", config.type))
        if transport == "stdio":
            raise ValueError(f"MCP server {name!r} runs over stdio, which carries no headers")
        if headers:
            self._session_headers[name] = dict(headers)
        else:
            self._session_headers.pop(name, None)
            ShellSecrets.unmask(self._mask_owner(name))
        if not await self.disconnect_one(name):
            return None
        return await self.connect(name)

    def session_header_names(self, name: str) -> list[str]:
        """The names of the headers this session adds to ``name``, never their values."""
        return sorted(self._session_headers.get(name, {}))

    # ── Client lookup ─────────────────────────────────────────────

    def get_client(self, name: str) -> MCPTools | None:
        """Return the connected MCP client for ``name``, or
        ``None``.

        Public accessor for the internal ``_clients`` dict —
        lets callers (the main-agent builder, plugin wiring
        code) look up an active client without reaching into a
        private attribute. Returns ``None`` for both "never
        connected" and "disconnected" so callers get a single
        missing-client idiom.
        """
        client = self._clients.get(name)
        return client if client is not None else self._shared().get(name)

    def all_clients(self) -> dict[str, MCPTools]:
        """Return a shallow copy of the ``name → client``
        mapping.

        Public accessor over the internal ``_clients`` dict —
        lets collaborators walk every
        live client without reaching into a private
        attribute. The returned dict is a copy so external
        mutations don't leak into the manager's own state.
        """
        return {**self._shared(), **self._clients}

    def get_tool(self, name: str, tool: str) -> Callable[..., Any] | None:
        """Return the invoker of the registered tool ``tool`` of server ``name``.

        ``tool`` is the name the tool is registered under — the same
        names :meth:`get_tools` hands out, not the server's own name
        for it (see
        :func:`~igni_core.core.mcp.naming.registered_tool_name`).

        Agno holds every MCP tool as a :class:`Function` model whose
        ``entrypoint`` is the callable that talks to the server; the
        model itself is not callable, so the entrypoint is what comes
        back here. ``None`` means "no invoker": the server is not
        connected, the tool is not registered (a disabled tool is
        removed from the live table), or it carries no callable
        entrypoint.
        """
        client = self._clients.get(name)
        if client is None:
            return None
        function = client.functions.get(tool)
        if function is None:
            return None
        entrypoint = function.entrypoint
        return entrypoint if callable(entrypoint) else None

    # ── Server enumeration ────────────────────────────────────────

    @property
    def approvals(self) -> MCPApprovalManager:
        """The first-use approvals this manager connects by."""
        return self._approval

    def list_servers(self) -> list[str]:
        """List available MCP server names."""
        return list(self.configs.keys())

    def list_connected(self) -> list[str]:
        """List currently connected MCP server names, the shared
        extensions' included."""
        return [*self._clients.keys(), *self._shared().keys()]

    def list_required(self) -> list[str]:
        """List servers required by admin policy that are not
        yet connected."""
        connected = set(self._clients.keys())
        return [s for s in self._policy.required if s not in connected]

    def is_policy_denied(self, name: str) -> bool:
        """Whether the managed policy explicitly denies this
        server. Public wrapper around ``self._policy.is_denied``
        so panel controllers don't have to reach into the
        manager's private ``_policy`` attribute."""
        return self._policy.is_denied(name)

    # ── Per-tool enable/disable (thin delegates) ─────────────────
    # In-memory + on-disk state lives on ``self._tool_filter``.
    # These delegates keep :class:`MCPServerSnapshot` and the
    # ``/mcp`` command path stable without needing to know
    # about the filter type.

    def get_tools(self, name: str) -> list[str]:
        """Return tool names provided by a connected MCP server.

        Returns the full set including individually-disabled
        tools so the panel can show them with a disabled state.
        Use :meth:`get_disabled_tools` for the per-tool toggle
        state.
        """
        return self._tool_filter.list_tools(name, self._clients.get(name))

    def get_disabled_tools(self, name: str) -> list[str]:
        """Tools the user has individually disabled on this
        server."""
        return self._tool_filter.list_disabled(name)

    def get_tool_descriptions(self, name: str) -> dict[str, str]:
        """Return ``{tool_name: description}`` for a connected
        MCP server."""
        return self._tool_filter.tool_descriptions(name, self._clients.get(name))

    def list_tool_info(self, name: str) -> list[MCPToolInfo]:
        """Return the packaged name+description+enabled rows
        for every tool on server ``name``.

        One typed call replaces the pre-refactor three-way
        stitch (``get_tools`` + ``get_tool_descriptions`` +
        ``get_disabled_tools``) in
        :class:`~igni_core.backend.schemas_mcp.MCPServerSnapshot`.
        """
        return self._tool_filter.list_tool_info(name, self._clients.get(name))

    def set_tool_enabled(self, server: str, tool: str, enabled: bool) -> None:
        """Toggle a single tool on a server. Persists state and
        re-applies the filter so the change is visible to the
        next agent run."""
        self._tool_filter.set_enabled(server, tool, enabled, self._clients.get(server))

    def require_confirmation(self, server: str, tools: set[str]) -> None:
        """Pause the agent before each of ``tools`` (registered names), for the permission mode to decide."""
        self._tool_filter.require_confirmation(server, tools, self._clients.get(server))

    async def tool_annotations(self, name: str) -> dict[str, Any]:
        """``{server's own tool name: the annotations it reports}``, asked of the server now.

        Empty when the server is not connected or will not say. Agno
        drops the annotations when it builds its functions, so they
        are read from the session rather than from the toolkit.
        """
        client = self._clients.get(name)
        session = getattr(client, "session", None) if client is not None else None
        if session is None:
            return {}
        try:
            listed = await session.list_tools()
        except Exception as exc:  # noqa: BLE001 — reported as "said nothing", not raised
            logger.info("MCP '%s' did not list its tools' annotations: %s", name, exc)
            return {}
        return {tool.name: tool.annotations for tool in self._listed(listed, "tools")}

    # ── Resources / prompts (typed wire shapes) ─────────────────

    async def get_resources(self, name: str) -> list[MCPResource]:
        """Resources exposed by a connected MCP server.

        Servers that don't implement the resources capability
        raise "Method not found" — treated as an empty list.
        Return shape is documented by :class:`MCPResource`.
        """
        session = getattr(self._clients.get(name), "session", None)
        if session is None:
            return []
        try:
            result = await session.list_resources()
        except Exception as exc:
            logger.debug("MCP '%s' list_resources failed: %s", name, exc)
            return []
        return [MCPResource.from_sdk(r) for r in self._listed(result, "resources")]

    async def get_prompts(self, name: str) -> list[MCPPrompt]:
        """Prompts exposed by a connected MCP server.

        Return shape is documented by :class:`MCPPrompt`.
        """
        session = getattr(self._clients.get(name), "session", None)
        if session is None:
            return []
        try:
            result = await session.list_prompts()
        except Exception as exc:
            logger.debug("MCP '%s' list_prompts failed: %s", name, exc)
            return []
        return [MCPPrompt.from_sdk(p) for p in self._listed(result, "prompts")]

    @staticmethod
    def _listed(result: Any, field: str) -> list[Any]:
        """The items of a ``list_*`` answer, from either session Agno may hold.

        A stdio server's session is igni's own ``ClientSession``, which
        answers with a result object (``result.tools``); Agno 3 connects
        an SSE server through ``fastmcp.Client``, which answers with the
        list itself.
        """
        if isinstance(result, list):
            return result
        return list(getattr(result, field, None) or [])


class MCPConnectError(Exception):
    """Raised by :meth:`MCPClientManager._open_transport` when a
    transport-level configuration error should surface as an
    :class:`MCPConnectResult.failure` reason (rather than as an
    uncaught exception in the ``except`` path). Kept private to
    this module — external callers branch on
    :attr:`MCPConnectResult.ok` instead."""
