"""The pool agent a workflow ``agent()`` call names, built as ``spawn_agent`` builds it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from igni_core.core.tools.orchestrate import OrchestrateTools
from igni_core.core.tools.orchestrate_spawn_agent import AgentSpawn
from igni_core.core.tools.orchestrate_spawn_types import AgentBuildResult

if TYPE_CHECKING:
    from igni_core.core.session.core import Session


class WorkflowSpecialist:
    """Builds the named agent's per-call copy: its own prompt, tools, model and hooks."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def build(self, name: str, task: str) -> AgentBuildResult:
        """The agent ``name`` set up for ``task``, or why it cannot be."""
        toolkit = self._toolkit()
        if toolkit is None:
            return AgentBuildResult(error="this session has no agent pool to run named agents from")
        pool = toolkit.pool
        if pool.get(name) is None:
            available = ", ".join(sorted(d.name for d in pool.list_agents())) or "none"
            return AgentBuildResult(error=f"unknown agent '{name}'; available agents: {available}")
        return AgentSpawn(
            context=toolkit.spawn_context(task), agent_name=name, isolation=""
        ).build_agent()

    def _toolkit(self) -> OrchestrateTools | None:
        """The main team's orchestration toolkit, which holds the pool and the spawn wiring."""
        team = self._session.main_team
        for tool in getattr(team, "tools", None) or []:
            if isinstance(tool, OrchestrateTools):
                return tool
        return None


__all__ = ["WorkflowSpecialist"]
