"""Plugin-agent security envelope (CC parity, row 37).

Plugin-shipped agents are not allowed to declare their own hooks,
mcpServers, or permissionMode — they'd let a plugin escalate its
own privileges. This module encapsulates the enforcement layer as
:class:`PluginRestrictionPolicy`, taking over from the old free
function ``_apply_plugin_restrictions``.
"""

from __future__ import annotations

import logging
from typing import ClassVar

from igni_core.core.agents.schemas import AgentDefinition
from igni_core.core.tools.tool_spec import ToolSpecCatalog

logger = logging.getLogger(__name__)


class PluginRestrictionPolicy:
    """Strip restricted fields from a plugin-shipped agent definition, and keep the files it can change apart.

    An agent whose tools can change files (write, edit, run commands) is forced into a fresh git worktree, so what
    it changes is a branch somebody reviews. One whose tools cannot — an extension's archivist, which reaches its
    documents over MCP — runs where it is: a worktree would protect nothing, and it would refuse to start in a
    folder that is not a git repository.

    ``RESTRICTED_KEYS`` is the frontmatter a plugin-shipped agent may
    not declare: each would let a plugin escalate its own privileges.
    """

    RESTRICTED_KEYS: ClassVar[frozenset[str]] = frozenset(
        {
            "hooks",
            "mcpServers",
            "mcp_servers",
            "permissionMode",
            "permission_mode",
            "permissions",
        }
    )

    @classmethod
    def strict(cls) -> PluginRestrictionPolicy:
        """Default constructor for the enforcing policy."""
        return cls()

    def apply(
        self,
        definition: AgentDefinition,
        raw_keys: set[str],
        plugin_name: str = "",
    ) -> AgentDefinition:
        """Return a restricted copy of ``definition``.

        Restricted keys present in ``raw_keys`` (typically obtained
        from :meth:`AgentMarkdownFile.raw_frontmatter_keys`) trigger
        a single warning per agent so plugin authors can fix their
        manifests and a security audit can see the attempted
        escalation in the logs.
        """
        declared_restricted = raw_keys & self.RESTRICTED_KEYS
        if declared_restricted:
            agent_id = f"{plugin_name}:{definition.name}" if plugin_name else definition.name
            logger.warning(
                "Plugin agent %s declared restricted frontmatter keys %s — "
                "these are stripped (CC parity, row 37). Plugin-shipped "
                "agents cannot declare their own hooks, mcpServers, or "
                "permissionMode.",
                agent_id,
                sorted(declared_restricted),
            )
        changes_files = ToolSpecCatalog.default().may_change_files(definition.tools)
        return definition.model_copy(
            update={
                "mcp_servers": [],
                "force_isolation": "worktree" if changes_files else None,
                "shipped_by_plugin": True,
            }
        )


__all__ = ["PluginRestrictionPolicy"]
