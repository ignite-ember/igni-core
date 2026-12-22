"""An MCP server over streamable HTTP or SSE is sent its headers: its own, then the session's.

A real server runs here (``mcp``'s own ``MCPServer`` under uvicorn); its one
tool answers with the headers it was sent, so every assertion is about what
crossed the wire.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn
from mcp.server.mcpserver import Context, MCPServer

from igni_core.core.mcp.client import MCPClientManager
from igni_core.core.mcp.config import MCPConfigLoader, MCPPolicy, MCPServerConfig, MCPTransport
from igni_core.core.network_policy import NetworkPolicy
from igni_core.core.shell_secrets.holder import ShellSecrets
from igni_core.core.shell_secrets.schemas import ShellSecret

pytestmark = pytest.mark.asyncio


def _echo_server() -> MCPServer:
    server = MCPServer("echo")

    @server.tool()
    async def whoami(ctx: Context) -> str:
        headers = ctx.request_context.request.headers
        return f"{headers.get('authorization', '')}|{headers.get('x-team', '')}"

    return server


def _serve(app: object) -> Iterator[int]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    yield port
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(scope="module")
def http_port() -> Iterator[int]:
    yield from _serve(_echo_server().streamable_http_app())


@pytest.fixture(scope="module")
def sse_port() -> Iterator[int]:
    yield from _serve(_echo_server().sse_app())


@pytest.fixture(autouse=True)
def _no_secrets() -> Iterator[None]:
    ShellSecrets.replace([])
    yield
    ShellSecrets.replace([])


def _manager(tmp_path: Path, **kw: object) -> MCPClientManager:
    return MCPClientManager(project_dir=tmp_path, policy=MCPPolicy(), **kw)  # type: ignore[arg-type]


def _http(port: int, **kw: object) -> MCPServerConfig:
    return MCPServerConfig(
        name="echo",
        type="streamable-http",
        url=f"http://127.0.0.1:{port}/mcp",
        source="extension",
        **kw,  # type: ignore[arg-type]
    )


async def _whoami(mcp: MCPClientManager) -> str:
    tool = mcp.get_tool("echo", "mcp_echo_whoami")
    assert tool is not None
    return str((await tool()).content)


async def test_the_configured_headers_reach_the_server(tmp_path: Path, http_port: int) -> None:
    mcp = _manager(tmp_path)
    mcp.register_server(_http(http_port, headers={"X-Team": "blue"}))
    try:
        assert (await mcp.connect("echo")).ok
        assert await _whoami(mcp) == "|blue"
    finally:
        await mcp.disconnect_all()


async def test_a_sessions_headers_reconnect_the_server_and_win_over_its_own(
    tmp_path: Path, http_port: int
) -> None:
    mcp = _manager(tmp_path)
    mcp.register_server(_http(http_port, headers={"X-Team": "blue"}))
    try:
        assert (await mcp.connect("echo")).ok

        result = await mcp.set_session_headers(
            "echo", {"Authorization": "Bearer person-7", "X-Team": "red"}
        )

        assert result is not None and result.ok
        assert await _whoami(mcp) == "Bearer person-7|red"
        assert mcp.session_header_names("echo") == ["Authorization", "X-Team"]

        dropped = await mcp.set_session_headers("echo", {})
        assert dropped is not None and dropped.ok
        assert await _whoami(mcp) == "|blue"
        assert mcp.session_header_names("echo") == []
    finally:
        await mcp.disconnect_all()


async def test_a_server_not_connected_takes_the_sessions_headers_on_its_next_connect(
    tmp_path: Path, http_port: int
) -> None:
    mcp = _manager(tmp_path)
    mcp.register_server(_http(http_port))
    try:
        assert await mcp.set_session_headers("echo", {"Authorization": "Bearer later"}) is None
        assert mcp.list_connected() == []

        assert (await mcp.connect("echo")).ok
        assert await _whoami(mcp) == "Bearer later|"
    finally:
        await mcp.disconnect_all()


async def test_a_secret_and_an_environment_variable_fill_a_header(
    tmp_path: Path, http_port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    ShellSecrets.replace([ShellSecret(name="ISORA_TOKEN", value="tok-from-portal")])
    monkeypatch.setenv("IGNI_TEST_TEAM", "green")
    mcp = _manager(tmp_path)
    mcp.register_server(
        _http(
            http_port,
            headers={
                "Authorization": "Bearer ${secret:ISORA_TOKEN}",
                "X-Team": "${env:IGNI_TEST_TEAM}",
            },
        )
    )
    try:
        assert (await mcp.connect("echo")).ok
        assert await _whoami(mcp) == "Bearer tok-from-portal|green"
        # The configuration still holds the placeholder: nothing was written back.
        assert mcp.configs["echo"].headers["Authorization"] == "Bearer ${secret:ISORA_TOKEN}"
    finally:
        await mcp.disconnect_all()


async def test_a_header_naming_what_igni_does_not_hold_refuses_the_connect(
    tmp_path: Path, http_port: int
) -> None:
    mcp = _manager(tmp_path)
    mcp.register_server(_http(http_port, headers={"Authorization": "Bearer ${secret:MISSING}"}))

    result = await mcp.connect("echo")

    assert not result.ok
    assert "${secret:MISSING}" in result.reason
    assert mcp.list_connected() == []


async def test_a_header_value_a_tool_echoes_is_masked(tmp_path: Path, http_port: int) -> None:
    mcp = _manager(tmp_path)
    mcp.register_server(_http(http_port))
    try:
        await mcp.set_session_headers("echo", {"Authorization": "Bearer person-secret-9"})
        assert (await mcp.connect("echo")).ok

        tool = mcp.get_tool("echo", "mcp_echo_whoami")
        assert tool is not None
        masked = ShellSecrets.masked(await tool())

        assert "person-secret-9" not in str(masked.content)
        assert "[header:echo/Authorization]" in str(masked.content)
    finally:
        await mcp.disconnect_all()

    assert ShellSecrets.mask("Bearer person-secret-9") == "Bearer person-secret-9"


async def test_an_sse_server_gets_its_headers_too(tmp_path: Path, sse_port: int) -> None:
    mcp = _manager(tmp_path)
    mcp.register_server(
        MCPServerConfig(
            name="echo",
            type=MCPTransport.sse,
            url=f"http://127.0.0.1:{sse_port}/sse",
            headers={"X-Team": "amber"},
            source="extension",
        )
    )
    try:
        assert (await mcp.connect("echo")).ok
        await mcp.set_session_headers("echo", {"Authorization": "Bearer s"})
        assert await _whoami(mcp) == "Bearer s|amber"
    finally:
        await mcp.disconnect_all()


async def test_the_air_gap_refuses_an_http_server_outside_the_network(tmp_path: Path) -> None:
    mcp = _manager(tmp_path, network_policy=NetworkPolicy(air_gapped=True))
    mcp.register_server(
        MCPServerConfig(
            name="out", type="http", url="https://mcp.outside.example/mcp", source="extension"
        )
    )

    result = await mcp.connect("out")

    assert not result.ok
    assert "mcp.outside.example" in result.reason


async def test_a_stdio_or_unknown_server_takes_no_session_headers(tmp_path: Path) -> None:
    mcp = _manager(tmp_path)
    mcp.register_server(MCPServerConfig(name="local", command="x", source="extension"))

    with pytest.raises(ValueError, match="stdio"):
        await mcp.set_session_headers("local", {"Authorization": "x"})
    with pytest.raises(ValueError, match="no MCP server"):
        await mcp.set_session_headers("nope", {"Authorization": "x"})


def test_a_mcp_json_names_streamable_http_as_other_clients_do(tmp_path: Path) -> None:
    (tmp_path / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "a": {"type": "streamable-http", "url": "https://a/mcp", "headers": {"X": "1"}},
                    "b": {"type": "streamableHttp", "url": "https://b/mcp"},
                    "c": {"type": "http", "url": "https://c/mcp"},
                }
            }
        )
    )

    servers = MCPConfigLoader(tmp_path).load()

    assert {name: servers[name].type for name in "abc"} == dict.fromkeys("abc", MCPTransport.http)
    assert servers["a"].headers == {"X": "1"}
