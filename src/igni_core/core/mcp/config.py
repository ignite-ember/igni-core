"""MCP configuration — loads MCP server definitions and managed policies."""

import fnmatch
import json
import logging
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

from igni_core.core.agent_user.file_rights import AgentFileRights
from igni_core.core.mcp.oauth_schemas import MCPClientCredentials
from igni_core.core.paths import CONFIG_DIR, managed_policy_dir

logger = logging.getLogger(__name__)


class MCPTransport(str, Enum):
    """Supported MCP transport types."""

    stdio = "stdio"
    sse = "sse"
    http = "http"

    @classmethod
    def of(cls, raw: object) -> object:
        """``raw`` as a transport, taking the other clients' spellings of streamable HTTP."""
        if isinstance(raw, str) and raw.replace("_", "-").lower() in _HTTP_SPELLINGS:
            return cls.http
        return raw


#: How other clients' ``.mcp.json`` files name the streamable HTTP transport.
_HTTP_SPELLINGS: frozenset[str] = frozenset({"http", "streamable-http", "streamablehttp"})


# Stored file extension for per-server group policy MCP configs.
_GROUP_MCP_SUFFIX = ".json"

#: The loader tiers whose entries come from a file igni re-reads on its
#: own: the user's home config, the project's, the group's. A reload
#: replaces exactly these — a plugin's bundled servers and an
#: extension's own service belong to other layers and stay put.
MCP_FILE_SOURCES: frozenset[str] = frozenset({"user", "project", "group-policy"})


class MCPServerConfig(BaseModel):
    """Configuration for a single MCP server."""

    name: str
    type: MCPTransport = MCPTransport.stdio
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    """HTTP headers sent to an ``sse`` or ``http`` server.

    A value may name a held secret as ``${secret:NAME}`` or a variable of
    igni's environment as ``${env:NAME}``; either is filled in when the
    server connects and never written back."""
    oauth: MCPClientCredentials | None = None
    """An ``sse`` or ``http`` server's OAuth client-credentials grant: igni fetches
    the token and sends it as ``Authorization``, refreshing it before it expires.
    A session's own ``Authorization`` header (the person's token) wins over it."""
    cwd: str = ""
    """Working directory for a stdio server.

    Empty means igni's own, which is what a ``.mcp.json`` server has
    always got. An extension needs it: its command is relative to the
    bundle it was installed from, and that is not where the backend
    happens to be running."""
    source_path: str = ""
    """Filesystem path of the .mcp.json file that defined this server."""
    source: str = "user"
    """Loader tier — ``"user"``, ``"project"``, ``"group-policy"``,
    ``"plugin"``, or ``"extension"``.

    It says where the server was configured, so a surface can tell a
    person's own server from one a folder, a group or a plugin brought.
    The project tier used to say ``"user"``: the project's ``.mcp.json``
    was read through the same call as the home config, which took the
    default. A project's server then looked like the person's own, and
    an approval for it could not be withdrawn from the MCP page
    (campaign R209/R669).

    Group-policy servers sit above the user's home config and below
    anything the project declares, matching every other kind a group
    ships. Managed policy still outranks all of them."""

    @field_validator("type", mode="before")
    @classmethod
    def _transport(cls, raw: object) -> object:
        return MCPTransport.of(raw)


class MCPPolicy(BaseModel):
    """Admin-controlled MCP server restrictions from managed settings."""

    required: list[str] = Field(default_factory=list)
    """Servers that MUST be connected."""
    allowed: list[str] = Field(default_factory=list)
    """Servers that CAN be connected (empty = all allowed)."""
    denied: list[str] = Field(default_factory=list)
    """Servers that are BLOCKED (supports glob patterns)."""

    def is_denied(self, server_name: str) -> bool:
        """Check if a server name matches any denied pattern."""
        return any(fnmatch.fnmatch(server_name, pat) for pat in self.denied)

    def is_allowed(self, server_name: str) -> bool:
        """Check if a server is allowed by the policy.

        A server is allowed when:
        - It is not denied, AND
        - The allowed list is empty (all allowed) or it appears in the list.
        """
        if self.is_denied(server_name):
            return False
        return not (self.allowed and server_name not in self.allowed)

    @classmethod
    def from_managed_settings(cls) -> "MCPPolicy":
        """Load MCP policy from managed settings (admin-controlled).

        Checks platform-specific managed settings paths:
        The same directory every other managed tier reads — see
        :func:`igni_core.core.paths.managed_policy_dir`. It used to be a
        different one per platform, and no Windows path at all.
        """
        root = managed_policy_dir()
        if root is None:
            return cls()
        path = root / "managed-settings.json"

        if not path.exists():
            return cls()

        try:
            with AgentFileRights.reading(path), open(path) as f:
                data = json.load(f)
            mcp_data = data.get("mcp", {})
            return cls(**mcp_data)
        # ``ValueError`` covers bad JSON, a file that is not UTF-8 and a
        # field of the wrong type; ``AttributeError`` a top level that is
        # not an object. A policy file nobody can read is an empty policy.
        except (ValueError, OSError, TypeError, AttributeError):
            return cls()


class MCPConfigLoader:
    """Loads MCP server configurations from .mcp.json files."""

    def __init__(
        self,
        project_dir: Path | None = None,
        group_mcps_dir: Path | None = None,
    ):
        self.project_dir = project_dir or Path.cwd()
        # Optional: directory of per-server MCP overrides materialised by
        # :class:`GroupPolicyCache`. Read before the project's roots, so
        # a server the project declares under the same name wins — see
        # :meth:`load`.
        self.group_mcps_dir = group_mcps_dir
        #: The files that were there but could not be read, as their
        #: paths. A file that is missing is not in here: it was taken
        #: away on purpose. A file that is there and unreadable is,
        #: because a reader must not mistake a half-written file for a
        #: withdrawn one.
        self.unreadable_files: set[str] = set()

    def load(self) -> dict[str, MCPServerConfig]:
        """Load MCP server configurations from all locations.

        Later writes win by re-assignment, and the order is: the user's
        home config, then the group's, then the project's. So a server
        the project declares under the same name overrides the group's,
        which overrides the user's — the same ranking agents, skills,
        commands, output styles and workflows use.

        The group's used to be layered last and win outright. It was
        moved for consistency: an org sets the baseline and a repository
        can override one server by name. Managed policy is unaffected
        and still outranks everything here.

        Every entry says which tier it came from, in ``source``. The
        project's own ``.mcp.json`` used to be read through the same
        call as the home config and so took its ``"user"`` default: a
        repository's server looked like the person's own, the MCP page
        offered no way to withdraw it, and the project tier was
        invisible on the wire (campaign R209/R669).
        """
        servers: dict[str, MCPServerConfig] = {}
        self.unreadable_files = set()

        self._load_from_file(Path.home() / CONFIG_DIR / ".mcp.json", servers, source="user")

        if self.group_mcps_dir is not None and self.group_mcps_dir.is_dir():
            for path in sorted(self.group_mcps_dir.glob(f"*{_GROUP_MCP_SUFFIX}")):
                self._load_from_file(path, servers, source="group-policy")

        for path in (
            self.project_dir / ".mcp.json",
            self.project_dir / CONFIG_DIR / ".mcp.json",
        ):
            self._load_from_file(path, servers, source="project")

        return servers

    def _load_from_file(
        self,
        path: Path,
        servers: dict[str, MCPServerConfig],
        source: str = "user",
    ) -> None:
        """Load config from a single .mcp.json file."""
        if not path.exists():
            return

        try:
            with AgentFileRights.reading(path), open(path) as f:
                data = json.load(f)
        except (ValueError, OSError) as exc:
            logger.debug("Failed to parse MCP config %s: %s", path, exc)
            self.unreadable_files.add(str(path))
            return

        mcp_servers = data.get("mcpServers", {}) if isinstance(data, dict) else {}
        if not isinstance(mcp_servers, dict):
            logger.warning("MCP config %s: 'mcpServers' is not an object — ignored", path)
            self.unreadable_files.add(str(path))
            return
        for name, config in mcp_servers.items():
            try:
                servers[name] = MCPServerConfig(
                    name=name,
                    type=config.get("type", "stdio"),
                    command=config.get("command", ""),
                    args=config.get("args", []),
                    env=config.get("env", {}),
                    url=config.get("url", ""),
                    headers=config.get("headers", {}),
                    oauth=config.get("oauth"),
                    source_path=str(path),
                    source=source,
                )
            except Exception as exc:
                logger.warning("MCP server '%s' in %s has invalid config: %s", name, path, exc)

    def load_plugin_servers(
        self,
        plugin_dir: Path,
        plugin_name: str,
        servers: dict[str, MCPServerConfig],
    ) -> None:
        """Merge a plugin's bundled ``.mcp.json`` into *servers*.

        Reads ``<plugin_dir>/.mcp.json`` (falling back to ``mcp.json``)
        and adds each bundled server with its name prefixed
        ``<plugin>:<server>`` so plugin servers can't collide with the
        user's own ``.mcp.json`` entries, and so the UI / status
        commands can attribute each connection back to its plugin.

        Collision policy: **first-wins**. If a server name already
        exists in *servers* (which would only happen for cross-plugin
        collisions on the prefixed name), the second occurrence is
        skipped and a warning logged. The user can resolve by
        disabling one of the plugins.
        """
        path = plugin_dir / ".mcp.json"
        if not path.is_file():
            path = plugin_dir / "mcp.json"
            if not path.is_file():
                return

        try:
            with AgentFileRights.reading(path), open(path) as f:
                data = json.load(f)
        except (ValueError, OSError) as exc:
            logger.warning("Failed to parse plugin MCP config %s: %s", path, exc)
            return

        mcp_servers = data.get("mcpServers", {}) if isinstance(data, dict) else {}
        if not isinstance(mcp_servers, dict):
            logger.warning("Plugin MCP config %s: 'mcpServers' is not an object — ignored", path)
            return
        for raw_name, config in mcp_servers.items():
            prefixed = f"{plugin_name}:{raw_name}"
            if prefixed in servers:
                logger.warning(
                    "Plugin '%s' tried to register MCP server '%s' but the "
                    "prefixed name '%s' is already in use — keeping the "
                    "existing entry (first-wins).",
                    plugin_name,
                    raw_name,
                    prefixed,
                )
                continue
            try:
                servers[prefixed] = MCPServerConfig(
                    name=prefixed,
                    type=config.get("type", "stdio"),
                    command=config.get("command", ""),
                    args=config.get("args", []),
                    env=config.get("env", {}),
                    url=config.get("url", ""),
                    headers=config.get("headers", {}),
                    oauth=config.get("oauth"),
                    source_path=str(path),
                    source="plugin",
                )
            except Exception as exc:
                logger.warning(
                    "Plugin '%s' MCP server '%s' has invalid config: %s",
                    plugin_name,
                    raw_name,
                    exc,
                )
