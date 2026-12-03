"""A broadcast team on Claude with signed thinking, against ``StubMessagesApi``.

Each member is built as ``TeamSpawn.build_team`` builds one: a pooled
agent's shallow copy with the sub-agent tool hooks. Every model is a real
``LoggingClaude`` from ``AnthropicBuilder``, so the requests are the SDK's.
"""

from __future__ import annotations

import copy
import tempfile
from pathlib import Path
from typing import Any

from agno.agent import Agent
from agno.db.sqlite import AsyncSqliteDb

from igni_core.core.config.llm_call_logger import LlmCallLogger
from igni_core.core.config.model_entry import ModelRegistryEntry
from igni_core.core.config.provider_builders import AnthropicBuilder
from igni_core.core.hooks.subagent_tool_hook import SubAgentToolHook
from igni_core.core.hooks.untrusted import UntrustedOutputHook
from igni_core.core.tools.orchestrate import _build_agno_team
from igni_core.core.tools.orchestrate_modes import TeamMode
from igni_core.core.tools.orchestrate_spawn_types import TeamSpec
from tests.anthropic_stub import ToolUse

MODEL_ID = "claude-sonnet-5-5"


class ShellLog:
    """A ``run_shell_command`` that records each command it is asked to run."""

    def __init__(self) -> None:
        self.ran: list[str] = []

    def tool(self) -> Any:
        log = self.ran

        def run_shell_command(command: str) -> str:
            """Run a shell command."""
            log.append(command)
            return f"$ {command}\nok"

        return run_shell_command


def shell(call_id: str, command: str) -> ToolUse:
    """A ``run_shell_command`` call."""
    return ToolUse(id=call_id, name="run_shell_command", input={"command": command})


def delegate(call_id: str = "d1") -> ToolUse:
    """The broadcast leader's one call to every member."""
    return ToolUse(id=call_id, name="delegate_task_to_members", input={"task": "review"})


def model(url: str) -> Any:
    """A Claude model with adaptive thinking that retries a dropped stream once."""
    entry = ModelRegistryEntry.model_validate(
        {
            "provider": "anthropic",
            "model_id": MODEL_ID,
            "url": url,
            "api_key": "sk-test",
            "thinking": {"type": "adaptive"},
        }
    )
    built = AnthropicBuilder().build(entry, cloud_token=None, llm_logger=LlmCallLogger())
    built.retries = 1
    built.delay_between_retries = 0
    return built


def database() -> Any:
    """A fresh session store for one team run."""
    return AsyncSqliteDb(db_file=str(Path(tempfile.mkdtemp()) / "t.db"), session_table="s")


def member(name: str, url: str, db: Any, shell_log: ShellLog) -> Any:
    """A pooled agent as a team spawn copies it."""
    pooled = Agent(
        name=name,
        model=model(url),
        tools=[shell_log.tool()],
        db=db,
        retries=0,
        markdown=True,
        telemetry=False,
    )
    pooled.tool_hooks = UntrustedOutputHook.on(None)
    copied = copy.copy(pooled)
    copied.tool_hooks = SubAgentToolHook.on(
        UntrustedOutputHook.on(copied.tool_hooks), None, "session", None, None
    )
    return copied


def broadcast_team(lead_url: str, members: list[Any], db: Any) -> Any:
    """The Agno team a broadcast ``spawn_team`` runs."""
    return _build_agno_team(
        TeamSpec(
            name="review", mode=TeamMode.BROADCAST, members=members, model=model(lead_url), db=db
        )
    )
