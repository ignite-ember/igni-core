"""An agent file can give its agent no MCP server at all.

``mcp_servers: []`` (or leaving it out) gives an agent every connected
server, and each server's tool schemas go out on every model call. An
agent that needs none had no way to say so: ``mcp_servers: none`` now
means exactly that, while an empty list keeps meaning every server.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from igni_core.core.agents.builder import AgentBuilder
from igni_core.core.agents.markdown import AgentMarkdownFile
from igni_core.core.agents.schemas import AgentBuildContext, AgentDefinition
from igni_core.core.prompts.fragments import PromptFragments
from igni_core.core.prompts.loader import PromptLoader
from igni_core.core.tools.process_supervisor import ProcessSupervisor


class _Mcp:
    """Stands in for a connected MCP server's client."""

    initialized = True

    async def connect(self, *args: Any, **kwargs: Any) -> None: ...

    async def close(self) -> None: ...


class _Recorder:
    """Keeps the keyword arguments the builder constructed an agent with."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs


@pytest.fixture(autouse=True)
def _record_the_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(AgentBuilder, "_agent_cls", _Recorder)


def _parsed(tmp_path: Path, mcp_line: str) -> AgentDefinition:
    path = tmp_path / "worker.md"
    path.write_text(
        f"---\nname: worker\ndescription: Does work\ntools: [Bash]\n{mcp_line}---\nWork.\n",
        encoding="utf-8",
    )
    return AgentMarkdownFile(path, prompt_loader=PromptLoader(PromptFragments())).parse()


def _tools(settings: Any, definition: AgentDefinition, servers: dict[str, _Mcp]) -> list[Any]:
    context = AgentBuildContext(
        settings=settings, mcp_clients=servers, supervisor=ProcessSupervisor()
    )
    built = AgentBuilder(context).build(definition)
    return list(built.kwargs["tools"])


@pytest.mark.parametrize("value", ["none", "None", " none "])
def test_none_gives_the_agent_no_server(settings: Any, tmp_path: Path, value: str) -> None:
    a, b = _Mcp(), _Mcp()

    definition = _parsed(tmp_path, f"mcp_servers: '{value}'\n")
    tools = _tools(settings, definition, {"a": a, "b": b})

    assert definition.no_mcp_servers is True
    assert definition.mcp_servers == []
    assert a not in tools and b not in tools


@pytest.mark.parametrize("line", ["mcp_servers: []\n", ""])
def test_an_empty_list_or_no_line_still_means_every_server(
    settings: Any, tmp_path: Path, line: str
) -> None:
    a, b = _Mcp(), _Mcp()

    definition = _parsed(tmp_path, line)
    tools = _tools(settings, definition, {"a": a, "b": b})

    assert definition.no_mcp_servers is False
    assert a in tools and b in tools


def test_a_list_still_names_the_servers_the_agent_gets(settings: Any, tmp_path: Path) -> None:
    a, b = _Mcp(), _Mcp()

    definition = _parsed(tmp_path, "mcp_servers: [b]\n")
    tools = _tools(settings, definition, {"a": a, "b": b})

    assert a not in tools and b in tools
