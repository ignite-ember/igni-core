"""A session whose pool holds real Agno agents, for the workflow ``agent()`` tests.

Not a test module: no ``test_`` prefix, so pytest collects nothing.

The agents are real, and so is the orchestration toolkit the bridge builds
them through; only the model answers from a script, recording what it was
sent: the messages and the response format.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from agno.agent import Agent
from agno.db.in_memory import InMemoryDb
from agno.models.base import Model
from agno.models.openai.like import OpenAILike
from agno.models.response import ModelResponse

from igni_core.backend.schemas_workflow_events import AgentRequestEvent, AgentRequestPayload
from igni_core.core.agents.schemas import AgentDefinition
from igni_core.core.tools.orchestrate import OrchestrateTools


class ScriptedOpenAI(OpenAILike):
    """An OpenAI-compatible model whose replies come from a list, in order."""

    def __init__(self, replies: list[str], **kwargs: Any) -> None:
        super().__init__(id=kwargs.pop("id", "scripted"), api_key="k", **kwargs)
        self.replies = list(replies)
        #: The keyword arguments of every call, in order.
        self.calls: list[dict[str, Any]] = []

    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        self.calls.append(kwargs)
        return ModelResponse(role="assistant", content=self.replies.pop(0))


class PlainModel(Model):
    """A model class with no native structured output, which must never be called."""

    def __init__(self) -> None:
        super().__init__(id="plain-model", provider="test")
        self.calls = 0

    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        self.calls += 1
        return ModelResponse(role="assistant", content="{}")

    async def ainvoke_stream(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    def invoke(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response  # pragma: no cover

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response  # pragma: no cover


def system_text(call: dict[str, Any]) -> str:
    """The system message one model call carried."""
    return "\n".join(str(m.content) for m in call["messages"] if getattr(m, "role", "") == "system")


def user_text(call: dict[str, Any]) -> str:
    """The user messages one model call carried."""
    return "\n".join(str(m.content) for m in call["messages"] if getattr(m, "role", "") == "user")


def pool_agent(name: str, model: Model, instructions: str) -> Agent:
    """A pool agent that keeps its sessions and reads its history back, as igni's do."""
    return Agent(
        name=name,
        model=model,
        instructions=instructions,
        retries=0,
        db=InMemoryDb(),
        add_history_to_context=True,
    )


def session_with(settings: Any, tmp_path: Path, agents: dict[str, Agent]) -> MagicMock:
    """A session whose main team carries a real toolkit over a pool of ``agents``."""
    definitions = {
        name: AgentDefinition(name=name, description=f"{name} agent", can_orchestrate=False)
        for name in agents
    }
    pool = MagicMock()
    pool.get.side_effect = agents.get
    pool.get_entry.side_effect = lambda name: (
        SimpleNamespace(definition=definitions[name]) if name in definitions else None
    )
    pool.list_agents.return_value = list(definitions.values())
    toolkit = OrchestrateTools(pool=pool, settings=settings, session_id="s-1", project_dir=tmp_path)
    session = MagicMock()
    session.session_id = "s-1"
    session.permission_evaluator = None
    session.main_team.tools = [toolkit]
    session.main_team.arun = AsyncMock(return_value="main team answered")
    return session


def request(payload: dict[str, Any], run_id: str = "wf_1") -> AgentRequestEvent:
    return AgentRequestEvent(
        ts=1, run_id=run_id, seq=0, payload=AgentRequestPayload.model_validate(payload)
    )
