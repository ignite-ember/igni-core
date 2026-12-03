"""igni in a VM asks Laya through igni server, at the address and with the token it already has.

The VM starts no decisions service and was given no ``IGNI_DECISIONS_URL``
(Fleet has no way to pass one), so its Bypass guard decided nothing.
Now it asks igni server's relay, ``{api_url}/v1/decisions``, which
forwards to the service the operator runs beside the server; a server
with none answers ``503`` with ``Retry-After``, kept until it is worth
asking again. The desktop is unchanged.
"""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
from igni_cloud.layer import CloudLayer
from igni_cloud.server_decisions import ServerDecisions

from igni_core.core.decisions import Laya
from igni_core.core.decisions.endpoints import (
    URL_ENV,
    DecisionsEndpoints,
    LocalDecisions,
    RemoteDecisions,
)
from igni_core.core.decisions.known_unavailable import KnownUnavailable
from igni_core.core.decisions.schemas import (
    DecisionQuestion,
    DecisionRequest,
    DecisionsUnavailable,
)
from igni_core.core.hooks.bypass_fallback import RulesOnlyFallback
from igni_core.core.layer import Layer, layers

QUESTIONS = [
    DecisionQuestion.model_validate(
        {"id": "urgent", "kind": "noul", "question": "Is `text` urgent?"}
    )
]
GOOD = {"result": {"answers": {"urgent": {"noul": 0.8}}, "routing": {"model": "typed-decisions"}}}
NOT_CONFIGURED = {"error": "unavailable", "detail": "igni server runs no decisions service"}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Server:
    """igni server's relay: records what it was sent and answers ``answer``."""

    def __init__(self, answer: httpx.Response) -> None:
        self.answer = answer
        self.sent: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        return self.answer


def server_decisions(server: Server, *, token: str | None = "vm-token") -> ServerDecisions:  # noqa: S107 — a test token
    return ServerDecisions(
        api_url=lambda: "https://igni.example/",
        token=lambda: token,
        transport=httpx.MockTransport(server),
    )


async def predict(laya: Laya) -> None:
    await laya.predict({"tool_call": "ls"}, QUESTIONS, model="typed-decisions")


@pytest.fixture
def cloud(monkeypatch) -> Iterator[None]:
    monkeypatch.delenv(URL_ENV, raising=False)
    layers.install(CloudLayer())
    try:
        yield
    finally:
        layers.reset()


class TestTheCloudLayerPicksTheServer:
    def test_with_no_url_the_vm_asks_igni_server(self, cloud) -> None:
        assert isinstance(DecisionsEndpoints.configured(), ServerDecisions)

    def test_a_url_still_wins(self, cloud, monkeypatch) -> None:
        monkeypatch.setenv(URL_ENV, "http://decisions.node:8730")
        assert isinstance(DecisionsEndpoints.configured(), RemoteDecisions)

    def test_the_desktop_still_starts_its_own(self, monkeypatch) -> None:
        monkeypatch.delenv(URL_ENV, raising=False)
        layers.install(Layer())
        try:
            assert Layer().decisions_endpoint() is None
            assert isinstance(DecisionsEndpoints.configured(), LocalDecisions)
        finally:
            layers.reset()

    def test_the_warning_names_the_servers_setting(self, cloud) -> None:
        notice = RulesOnlyFallback.notice(DecisionsUnavailable("no service"))
        assert "beside igni server" in notice
        assert "DECISIONS_URL" in notice


class TestTheVmAsksTheRelay:
    async def test_it_posts_to_the_servers_relay_with_the_vms_token(self) -> None:
        server = Server(httpx.Response(200, json=GOOD))
        decision = await Laya(server_decisions(server)).predict(
            {"tool_call": "ls"}, QUESTIONS, model="typed-decisions"
        )
        assert decision.answers["urgent"].answer == "yes"
        (request,) = server.sent
        assert str(request.url) == "https://igni.example/v1/decisions/predict"
        assert request.headers["authorization"] == "Bearer vm-token"

    async def test_an_extensions_decide_goes_to_the_relay_too(self) -> None:
        server = Server(httpx.Response(200, json={"results": []}))
        laya = Laya(server_decisions(server))
        request = {"contexts": [{"text": "a"}], "questions": [QUESTIONS[0].model_dump()]}
        await laya.decide(DecisionRequest.model_validate(request))
        assert str(server.sent[0].url) == "https://igni.example/v1/decisions/decide"

    async def test_a_server_with_no_service_is_asked_once_until_the_wait_is_over(self) -> None:
        clock = Clock()
        server = Server(httpx.Response(503, json=NOT_CONFIGURED, headers={"retry-after": "300"}))
        laya = Laya(server_decisions(server), KnownUnavailable(clock))
        for _ in range(4):
            with pytest.raises(DecisionsUnavailable, match="runs no decisions service"):
                await predict(laya)
        assert len(server.sent) == 1
        clock.now += 300
        with pytest.raises(DecisionsUnavailable):
            await predict(laya)
        assert len(server.sent) == 2

    async def test_no_token_asks_nobody(self) -> None:
        server = Server(httpx.Response(200, json=GOOD))
        with pytest.raises(DecisionsUnavailable, match="not signed in"):
            await predict(Laya(server_decisions(server, token=None)))
        assert server.sent == []

    def test_no_address_says_so(self) -> None:
        with pytest.raises(DecisionsUnavailable, match="address"):
            ServerDecisions(api_url=lambda: None, token=lambda: "t").connection()


async def test_a_shared_service_is_still_asked_at_its_own_paths() -> None:
    sent: list[httpx.Request] = []

    def serve(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=GOOD)

    await predict(
        Laya(RemoteDecisions("http://decisions:8730/", "s", transport=httpx.MockTransport(serve)))
    )
    assert str(sent[0].url) == "http://decisions:8730/v1/predict"
