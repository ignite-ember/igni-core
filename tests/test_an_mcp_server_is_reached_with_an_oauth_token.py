"""An MCP server over HTTP or SSE is reached with an OAuth token igni fetches itself.

A server's ``oauth`` settings give igni the client-credentials grant: igni asks
the token endpoint, sends ``Authorization: Bearer <token>``, keeps the token
until shortly before it expires, and fetches a new one when the server answers
``401``. A session's own ``Authorization`` (the person's token) wins over it.
The client secret and the token never appear in a tool's output or the log.

A real MCP server and a real token endpoint run here, each under uvicorn.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from igni_core.core.mcp.client import MCPClientManager
from igni_core.core.mcp.client_credentials_auth import ClientCredentialsAuth, TokenRefused
from igni_core.core.mcp.config import MCPConfigLoader, MCPPolicy, MCPServerConfig, MCPTransport
from igni_core.core.mcp.oauth_schemas import MCPClientCredentials
from igni_core.core.network_policy import NetworkPolicy
from igni_core.core.shell_secrets.holder import ShellSecrets
from igni_core.core.shell_secrets.schemas import ShellSecret

SECRET = "client-secret-7f3a"


class Issuer:
    """The token endpoint: ``tok-1``, ``tok-2``… and the token the server accepts now."""

    def __init__(self) -> None:
        self.issued = 0
        self.forms: list[dict[str, str]] = []
        self.valid: set[str] = set()
        self.expires_in = 3600

    async def token(self, request: Request) -> Response:
        form = dict(await request.form())
        self.forms.append({k: str(v) for k, v in form.items()})
        if form.get("client_secret") != SECRET:
            return JSONResponse({"error": "invalid_client"}, status_code=401)
        self.issued += 1
        token = f"tok-{self.issued}"
        self.valid.add(token)
        return JSONResponse(
            {"access_token": token, "token_type": "Bearer", "expires_in": self.expires_in}
        )


ISSUER = Issuer()


def _guarded(app: Any) -> Any:
    """The MCP app, refusing a request whose bearer the issuer does not accept now."""

    async def guarded(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            bearer = headers.get(b"authorization", b"").decode().removeprefix("Bearer ")
            if bearer not in ISSUER.valid and bearer != "person-9":
                await Response("no", status_code=401)(scope, receive, send)
                return
        await app(scope, receive, send)

    return guarded


def _echo() -> MCPServer:
    server = MCPServer("echo")

    @server.tool()
    async def whoami(ctx: Context) -> str:
        return ctx.request_context.request.headers.get("authorization", "")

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
def issuer_port() -> Iterator[int]:
    yield from _serve(Starlette(routes=[Route("/token", ISSUER.token, methods=["POST"])]))


@pytest.fixture(scope="module")
def http_port() -> Iterator[int]:
    yield from _serve(_guarded(_echo().streamable_http_app()))


@pytest.fixture(scope="module")
def sse_port() -> Iterator[int]:
    yield from _serve(_guarded(_echo().sse_app()))


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    ShellSecrets.replace([ShellSecret(name="ISORA_CLIENT_SECRET", value=SECRET)])
    ISSUER.issued, ISSUER.forms, ISSUER.valid, ISSUER.expires_in = 0, [], set(), 3600
    yield
    ShellSecrets.replace([])


def _oauth(issuer_port: int, **kw: Any) -> MCPClientCredentials:
    fields: dict[str, Any] = {
        "token_url": f"http://127.0.0.1:{issuer_port}/token",
        "client_id": "isora-app",
        "client_secret": "${secret:ISORA_CLIENT_SECRET}",
        "scopes": ["mcp.read", "mcp.write"],
        "audience": "https://isora.example/mcp",
    }
    fields.update(kw)
    return MCPClientCredentials(**fields)


def _server(url: str, oauth: MCPClientCredentials, transport: str = "http") -> MCPServerConfig:
    return MCPServerConfig(name="echo", type=transport, url=url, oauth=oauth, source="extension")


def _manager(tmp_path: Path, **kw: Any) -> MCPClientManager:
    return MCPClientManager(project_dir=tmp_path, policy=MCPPolicy(), **kw)


async def _whoami(mcp: MCPClientManager) -> str:
    tool = mcp.get_tool("echo", "mcp_echo_whoami")
    assert tool is not None
    return str((await tool()).content)


async def test_an_http_server_is_sent_the_token_the_grant_gives(
    tmp_path: Path, http_port: int, issuer_port: int
) -> None:
    mcp = _manager(tmp_path)
    mcp.register_server(_server(f"http://127.0.0.1:{http_port}/mcp", _oauth(issuer_port)))
    try:
        assert (await mcp.connect("echo")).ok
        assert await _whoami(mcp) == "Bearer tok-1"
        assert await _whoami(mcp) == "Bearer tok-1", "the token is kept, not fetched per call"
    finally:
        await mcp.disconnect_all()

    (form,) = ISSUER.forms
    assert form == {
        "grant_type": "client_credentials",
        "client_id": "isora-app",
        "client_secret": SECRET,
        "scope": "mcp.read mcp.write",
        "audience": "https://isora.example/mcp",
    }


async def test_an_sse_server_is_sent_the_token_too(
    tmp_path: Path, sse_port: int, issuer_port: int
) -> None:
    mcp = _manager(tmp_path)
    mcp.register_server(
        _server(f"http://127.0.0.1:{sse_port}/sse", _oauth(issuer_port), MCPTransport.sse.value)
    )
    try:
        assert (await mcp.connect("echo")).ok
        assert await _whoami(mcp) == "Bearer tok-1"
    finally:
        await mcp.disconnect_all()


async def test_a_401_fetches_a_new_token_and_the_call_goes_through(
    tmp_path: Path, http_port: int, issuer_port: int
) -> None:
    mcp = _manager(tmp_path)
    mcp.register_server(_server(f"http://127.0.0.1:{http_port}/mcp", _oauth(issuer_port)))
    try:
        assert (await mcp.connect("echo")).ok
        ISSUER.valid.discard("tok-1")  # the server revokes it

        assert await _whoami(mcp) == "Bearer tok-2"
        assert ISSUER.issued == 2
    finally:
        await mcp.disconnect_all()


async def test_the_persons_own_authorization_wins_over_the_grant(
    tmp_path: Path, http_port: int, issuer_port: int
) -> None:
    mcp = _manager(tmp_path)
    mcp.register_server(_server(f"http://127.0.0.1:{http_port}/mcp", _oauth(issuer_port)))
    try:
        await mcp.set_session_headers("echo", {"Authorization": "Bearer person-9"})
        assert (await mcp.connect("echo")).ok
        assert await _whoami(mcp) == "Bearer person-9"
        assert ISSUER.issued == 0, "no token is fetched for a session that brings its own"
    finally:
        await mcp.disconnect_all()


async def test_a_refused_grant_refuses_the_connect_without_quoting_the_secret(
    tmp_path: Path, http_port: int, issuer_port: int, caplog: pytest.LogCaptureFixture
) -> None:
    ShellSecrets.replace([ShellSecret(name="ISORA_CLIENT_SECRET", value="wrong-secret-xyz")])
    mcp = _manager(tmp_path)
    mcp.register_server(_server(f"http://127.0.0.1:{http_port}/mcp", _oauth(issuer_port)))

    with caplog.at_level(logging.DEBUG):
        result = await mcp.connect("echo")

    assert not result.ok
    assert "no OAuth token" in result.reason and "answered 401" in result.reason
    assert "wrong-secret-xyz" not in result.reason
    assert "wrong-secret-xyz" not in caplog.text
    assert mcp.list_connected() == []


async def test_settings_naming_a_secret_igni_does_not_hold_refuse_the_connect(
    tmp_path: Path, http_port: int, issuer_port: int
) -> None:
    mcp = _manager(tmp_path)
    mcp.register_server(
        _server(
            f"http://127.0.0.1:{http_port}/mcp",
            _oauth(issuer_port, client_secret="${secret:NOT_HELD}"),
        )
    )

    result = await mcp.connect("echo")

    assert not result.ok and "${secret:NOT_HELD}" in result.reason
    assert ISSUER.issued == 0


async def test_the_air_gap_refuses_a_token_endpoint_outside_the_network(tmp_path: Path) -> None:
    mcp = _manager(
        tmp_path, network_policy=NetworkPolicy(air_gapped=True, internal_hosts=["127.0.0.1"])
    )
    mcp.register_server(
        _server(
            "http://127.0.0.1:1/mcp",
            _oauth(1, token_url="https://login.outside.example/token"),
        )
    )

    result = await mcp.connect("echo")

    assert not result.ok and "login.outside.example" in result.reason


async def test_the_token_and_the_secret_are_masked_in_a_tools_output(
    tmp_path: Path, http_port: int, issuer_port: int
) -> None:
    mcp = _manager(tmp_path)
    mcp.register_server(_server(f"http://127.0.0.1:{http_port}/mcp", _oauth(issuer_port)))
    try:
        assert (await mcp.connect("echo")).ok
        tool = mcp.get_tool("echo", "mcp_echo_whoami")
        assert tool is not None
        masked = str(ShellSecrets.masked(await tool()).content)
        assert "tok-1" not in masked and "[oauth:echo/token]" in masked
        assert ShellSecrets.mask(f"x {SECRET}") == "x [secret:ISORA_CLIENT_SECRET]"
    finally:
        await mcp.disconnect_all()
    assert ShellSecrets.mask("tok-1") == "tok-1", "a closed connection stops masking its token"


def test_a_mcp_json_server_takes_oauth_settings(tmp_path: Path) -> None:
    (tmp_path / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "isora": {
                        "type": "http",
                        "url": "https://isora.example/mcp",
                        "oauth": {
                            "token_url": "https://login.example/token",
                            "client_id": "isora-app",
                            "client_secret": "${secret:ISORA_CLIENT_SECRET}",
                            "scopes": ["mcp.read"],
                        },
                    }
                }
            }
        )
    )

    server = MCPConfigLoader(tmp_path).load()["isora"]

    assert server.oauth is not None
    assert server.oauth.client_secret == "${secret:ISORA_CLIENT_SECRET}"
    assert server.oauth.scopes == ["mcp.read"] and server.oauth.audience == ""


# ── The token's life, without a network ──────────────────────────


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _auth(handler: Any, clock: Clock, **kw: Any) -> ClientCredentialsAuth:
    return ClientCredentialsAuth(
        "svc",
        MCPClientCredentials(
            token_url="https://login.example/token", client_id="c", client_secret="s", **kw
        ),
        "c",
        "s",
        transport=httpx2.MockTransport(handler),
        clock=clock,
    )


def _issuing(lifetime: float | None = 300) -> tuple[Any, list[int]]:
    count = [0]

    def handler(request: httpx2.Request) -> httpx2.Response:
        count[0] += 1
        body: dict[str, Any] = {"access_token": f"t{count[0]}"}
        if lifetime is not None:
            body["expires_in"] = lifetime
        return httpx2.Response(200, json=body)

    return handler, count


async def test_a_token_is_kept_until_shortly_before_it_expires() -> None:
    handler, count = _issuing(300)
    clock = Clock()
    auth = _auth(handler, clock)

    assert await auth.token() == "t1"
    clock.now += 300 - ClientCredentialsAuth.REFRESH_BEFORE - 1
    assert await auth.token() == "t1"
    clock.now += 2
    assert await auth.token() == "t2"
    assert count[0] == 2
    auth.close()


async def test_a_token_without_a_lifetime_lasts_an_hour() -> None:
    handler, _ = _issuing(None)
    clock = Clock()
    auth = _auth(handler, clock)

    assert await auth.token() == "t1"
    clock.now += ClientCredentialsAuth.DEFAULT_LIFETIME - ClientCredentialsAuth.REFRESH_BEFORE - 1
    assert await auth.token() == "t1"
    auth.close()


async def test_a_stale_token_is_replaced_even_with_time_left() -> None:
    handler, _ = _issuing(3600)
    auth = _auth(handler, Clock())

    assert await auth.token() == "t1"
    assert await auth.token(stale="t1") == "t2"
    assert await auth.token(stale="t1") == "t2", "a second 401 for the old token fetches no more"
    auth.close()


async def test_a_request_answered_401_is_sent_once_more_with_a_new_token() -> None:
    handler, _ = _issuing(3600)
    auth = _auth(handler, Clock())
    seen: list[str] = []

    def resource(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers["authorization"])
        return httpx2.Response(401 if len(seen) == 1 else 200)

    async with httpx2.AsyncClient(auth=auth, transport=httpx2.MockTransport(resource)) as http:
        response = await http.get("https://isora.example/mcp")

    assert response.status_code == 200
    assert seen == ["Bearer t1", "Bearer t2"]
    auth.close()


async def test_a_request_still_refused_after_the_new_token_is_not_tried_again() -> None:
    handler, count = _issuing(3600)
    auth = _auth(handler, Clock())
    seen: list[str] = []

    def resource(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers["authorization"])
        return httpx2.Response(401)

    async with httpx2.AsyncClient(auth=auth, transport=httpx2.MockTransport(resource)) as http:
        response = await http.get("https://isora.example/mcp")

    assert response.status_code == 401
    assert seen == ["Bearer t1", "Bearer t2"] and count[0] == 2
    auth.close()


@pytest.mark.parametrize(
    ("response", "why"),
    [
        (httpx2.Response(500, text="boom s"), "answered 500"),
        (httpx2.Response(200, json={"token_type": "Bearer"}), "without a token"),
        (httpx2.Response(200, text="not json"), "without a token"),
    ],
)
async def test_a_token_endpoint_that_gives_no_token_is_refused_saying_how(
    response: httpx2.Response, why: str
) -> None:
    auth = _auth(lambda request: response, Clock())

    with pytest.raises(TokenRefused, match=why) as caught:
        await auth.token()
    assert "boom" not in str(caught.value), "the body is never quoted"
    auth.close()


async def test_an_unreachable_token_endpoint_is_refused() -> None:
    def down(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    auth = _auth(down, Clock())
    with pytest.raises(TokenRefused, match="could not be reached"):
        await auth.token()
    auth.close()


def test_the_sync_flow_is_refused() -> None:
    handler, _ = _issuing()
    auth = _auth(handler, Clock())
    with pytest.raises(RuntimeError, match="async"):
        next(auth.sync_auth_flow(httpx2.Request("GET", "https://x")))
    auth.close()


async def test_scope_and_audience_are_left_out_when_empty() -> None:
    forms: list[bytes] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        forms.append(request.content)
        return httpx2.Response(200, json={"access_token": "t"})

    auth = _auth(handler, Clock())
    await auth.token()
    assert forms == [b"grant_type=client_credentials&client_id=c&client_secret=s"]
    auth.close()
