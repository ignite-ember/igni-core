"""The tool list and system prompt Claude is sent are the same bytes however igni got there.

Claude's prompt cache keys every entry on the exact prefix, and ``tools``
then ``system`` come first: a tool listed in another place, or a system
prompt that differs by a byte, and nothing after it is ever read from the
cache. So the same agent must send the same bytes whether it is built
again, in another session, as a sub-agent, after an MCP server reconnects,
or with its servers connected in another order.

Each case runs a real agent — the main one through :class:`Session`, a
sub-agent through :class:`AgentBuilder` — with real stdio MCP servers,
against :class:`~tests.anthropic_stub.StubMessagesApi`, and compares what
the model was sent.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from igni_core.cli.options import CliOptions
from igni_core.cli.run_settings import CliSettingsLoader
from igni_core.core.agents.builder import AgentBuilder
from igni_core.core.agents.schemas import AgentBuildContext, AgentDefinition
from igni_core.core.mcp.approval import MCPApprovalManager
from igni_core.core.mcp.client import MCPClientManager
from igni_core.core.mcp.config import MCPPolicy
from igni_core.core.paths import CONFIG_DIR
from igni_core.core.session.agent_builder.tools_builder import ToolsBuilder
from igni_core.core.session.core import Session
from igni_core.core.tools.process_supervisor import ProcessSupervisor
from tests.anthropic_stub import Reply, StubMessagesApi

MODEL_ID = "claude-opus-5-5"

SERVER = r"""
import sys
from mcp.server.mcpserver import MCPServer

name = sys.argv[1]
server = MCPServer(name)

@server.tool()
def look(query: str) -> str:
    "Look something up."
    return f"{name}: {query}"

@server.tool()
def write(text: str) -> str:
    "Write something down."
    return f"{name} wrote {text}"

server.run()
"""

SERVERS = ("alpha", "beta")


@pytest.fixture(autouse=True)
def _no_ambient_anthropic_config(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def _project(tmp_path: Path) -> Path:
    """A project whose ``.mcp.json`` declares two stdio servers, each approved once."""
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    (project / "server.py").write_text(SERVER)
    config = project / ".mcp.json"
    servers = {
        name: {"command": sys.executable, "args": [str(project / "server.py"), name]}
        for name in SERVERS
    }
    config.write_text(json.dumps({"mcpServers": servers}))
    for name in SERVERS:
        MCPApprovalManager().approve(name, str(config))
    return project


def _write_config(url: str) -> None:
    config = Path.home() / CONFIG_DIR / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        "air_gapped: true\n"
        "update_check_ttl: 0\n"
        "plugins:\n"
        "  default_marketplace: false\n"
        "models:\n"
        "  default: claude\n"
        "  registry:\n"
        "    claude:\n"
        "      provider: anthropic\n"
        f"      model_id: {MODEL_ID}\n"
        f"      url: {url}\n"
        "      api_key: stub-key\n"
    )


def _prefix(body: dict[str, Any]) -> tuple[str, str]:
    """The tools and the system prompt as sent, byte for byte."""
    return json.dumps(body.get("tools")), json.dumps(body.get("system"))


async def _manager(project: Path, order: tuple[str, ...]) -> MCPClientManager:
    manager = MCPClientManager(project_dir=project, policy=MCPPolicy())
    for name in order:
        assert (await manager.connect(name)).ok, name
    return manager


async def _sent_by(tools: list[Any], instructions: list[str]) -> tuple[str, str]:
    """What an agent with *tools* and *instructions* sends Claude on its first request."""
    from agno.agent import Agent

    from igni_core.core.agents.schemas import AgentConstructorArgs
    from igni_core.core.config.llm_call_logger import LlmCallLogger
    from igni_core.core.config.model_entry import ModelRegistryEntry
    from igni_core.core.config.provider_builders import AnthropicBuilder

    with StubMessagesApi(Reply(text="ok")) as stub:
        row = ModelRegistryEntry.model_validate(
            {"provider": "anthropic", "model_id": MODEL_ID, "url": stub.url, "api_key": "k"}
        )
        model = AnthropicBuilder().build(row, cloud_token=None, llm_logger=LlmCallLogger())
        args = AgentConstructorArgs(
            name="igni",
            model=model,
            description="",
            instructions=instructions,
            tools=tools,
            num_history_runs=1,
            retries=0,
        )
        await Agent(**args.to_agno_kwargs()).arun("hi")
    return _prefix(stub.messages[0].body)


# ── The main agent ────────────────────────────────────────────────


async def test_the_main_agent_sends_the_same_prefix_in_two_sessions_and_two_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("IGNI_AIR_GAPPED", raising=False)
    project = _project(tmp_path)
    with StubMessagesApi(Reply(text="ok")) as stub:
        _write_config(stub.url)
        settings = CliSettingsLoader(CliOptions(no_web=True)).load()
        for _ in range(2):
            session = Session(settings, project_dir=project)
            await session.handle_message("Say something.")
            await session.handle_message("And again.")
    prefixes = {_prefix(record.body) for record in stub.messages}
    assert len(stub.messages) == 4
    assert len(prefixes) == 1, "the tools or the system prompt changed between builds"


# ── MCP servers ───────────────────────────────────────────────────


def _main_agent_mcp(manager: MCPClientManager) -> list[Any]:
    """The MCP toolkits the main agent is given (``ToolsBuilder.mcp``)."""
    return ToolsBuilder(SimpleNamespace(mcp_manager=manager)).mcp([])  # type: ignore[arg-type]


async def test_two_servers_connected_in_either_order_give_the_main_agent_the_same_tools(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    first = await _manager(project, ("alpha", "beta"))
    second = await _manager(project, ("beta", "alpha"))
    try:
        assert await _sent_by(_main_agent_mcp(first), ["x"]) == await _sent_by(
            _main_agent_mcp(second), ["x"]
        )
    finally:
        await first.disconnect_all()
        await second.disconnect_all()


async def test_a_server_that_reconnects_keeps_its_place(tmp_path: Path) -> None:
    project = _project(tmp_path)
    manager = await _manager(project, SERVERS)
    try:
        before = await _sent_by(_main_agent_mcp(manager), ["x"])
        assert await manager.disconnect_one("alpha")
        assert (await manager.connect("alpha")).ok
        after = await _sent_by(_main_agent_mcp(manager), ["x"])
    finally:
        await manager.disconnect_all()
    assert after == before


# ── A sub-agent ───────────────────────────────────────────────────


def _sub_agent(settings: Any, project: Path, clients: dict[str, Any]) -> Any:
    context = AgentBuildContext(
        settings=settings,
        base_dir=str(project),
        mcp_clients=clients,
        supervisor=ProcessSupervisor(),
    )
    definition = AgentDefinition(
        name="reviewer",
        description="Reviews a change.",
        system_prompt="You review changes.",
        tools=["Edit"],
    )
    return AgentBuilder(context).build(definition)


async def test_a_sub_agent_built_twice_with_its_servers_in_either_order_sends_the_same_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("IGNI_AIR_GAPPED", raising=False)
    project = _project(tmp_path)
    first = await _manager(project, ("alpha", "beta"))
    second = await _manager(project, ("beta", "alpha"))
    try:
        with StubMessagesApi(Reply(text="ok")) as stub:
            _write_config(stub.url)
            settings = CliSettingsLoader(CliOptions(no_web=True)).load()
            # The clients in the order each manager connected them, as a startup's bundle holds them.
            for manager, order in (
                (first, ("alpha", "beta")),
                (first, ("alpha", "beta")),
                (second, ("beta", "alpha")),
            ):
                clients = {name: manager.get_client(name) for name in order}
                await _sub_agent(settings, project, clients).arun("review it")
    finally:
        await first.disconnect_all()
        await second.disconnect_all()
    prefixes = [_prefix(record.body) for record in stub.messages]
    assert len(prefixes) == 3
    assert len(set(prefixes)) == 1, "the sub-agent's tools or system prompt depend on connect order"
