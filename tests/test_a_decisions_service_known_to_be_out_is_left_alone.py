"""A decisions service known to be out is not asked on every call, and the cloud starts none.

A cloud VM's Bypass guard and sentiment judge asked the VM's own
decisions service on every tool call and every message, and every one
answered 503: the image carries no Laya, so the model could never load.
Now a refusal that will hold — the model will not load (``Retry-After``),
the service will not start, or cannot be reached — is remembered and
answered without asking until it is worth asking again; and an igni
whose layer starts no service of its own, pointed at none, starts
nothing, downloads nothing and says so.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

import httpx
import pytest

from igni_core.core.decisions import Laya
from igni_core.core.decisions.endpoints import (
    NO_SERVICE,
    URL_ENV,
    Connection,
    DecisionsEndpoints,
    LocalDecisions,
    RemoteDecisions,
)
from igni_core.core.decisions.known_unavailable import KnownUnavailable
from igni_core.core.decisions.no_decisions import NoDecisions
from igni_core.core.decisions.schemas import (
    DecisionQuestion,
    DecisionsUnavailable,
    ModelUnavailable,
)
from igni_core.core.hooks.bypass_fallback import RulesOnlyFallback
from igni_core.core.layer import Layer, layers
from igni_core.decisions_server.app import DecisionsApp
from tests.test_the_decisions_service_edges import AUTH, PREDICT, StubModel, client_for

QUESTIONS = [DecisionQuestion.model_validate(PREDICT["questions"][0])]
GOOD = {"result": {"answers": {"urgent": {"noul": 0.8}}, "routing": {"model": "typed-decisions"}}}
REFUSAL = {"error": "unavailable", "detail": "igni's decision model could not be loaded"}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Endpoint:
    """Serves ``handler``; counts the connections asked for and the requests sent."""

    def __init__(self, handler, *, start_error: Exception | None = None) -> None:
        self.handler = handler
        self.start_error = start_error
        self.connections = 0
        self.requests = 0

    def _serve(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        return self.handler(request)

    def connection(self) -> Connection:
        self.connections += 1
        if self.start_error is not None:
            raise self.start_error
        return Connection(
            base_url="http://decisions", token="tok", transport=httpx.MockTransport(self._serve)
        )

    def lost(self) -> None:
        return None


def refusing(retry_after: str | None):
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    return lambda request: httpx.Response(503, json=REFUSAL, headers=headers)


async def predict(laya: Laya) -> None:
    await laya.predict({"tool_call": "ls"}, QUESTIONS, model="typed-decisions")


class TestARefusalThatWillHold:
    async def test_a_model_that_will_not_load_is_asked_once_until_the_wait_is_over(self) -> None:
        clock = Clock()
        endpoint = Endpoint(refusing("300"))
        laya = Laya(endpoint, KnownUnavailable(clock))
        for _ in range(5):
            with pytest.raises(DecisionsUnavailable, match="could not be loaded"):
                await predict(laya)
        assert endpoint.requests == 1
        clock.now += 299
        with pytest.raises(DecisionsUnavailable):
            await predict(laya)
        assert endpoint.requests == 1
        clock.now += 1
        with pytest.raises(DecisionsUnavailable):
            await predict(laya)
        assert endpoint.requests == 2, "asked again once the wait is over"

    async def test_a_service_s_wait_is_never_longer_than_the_client_s_own(self) -> None:
        clock = Clock()
        endpoint = Endpoint(refusing("999999"))
        laya = Laya(endpoint, KnownUnavailable(clock))
        with pytest.raises(DecisionsUnavailable):
            await predict(laya)
        clock.now += Laya.RECHECK_S
        with pytest.raises(DecisionsUnavailable):
            await predict(laya)
        assert endpoint.requests == 2

    @pytest.mark.parametrize("retry_after", [None, "soon", "0", "-5"])
    async def test_a_refusal_with_no_wait_is_asked_again_every_time(
        self, retry_after: str | None
    ) -> None:
        endpoint = Endpoint(refusing(retry_after))
        laya = Laya(endpoint, KnownUnavailable(Clock()))
        for _ in range(3):
            with pytest.raises(DecisionsUnavailable):
                await predict(laya)
        assert endpoint.requests == 3

    async def test_a_service_that_will_not_start_is_not_started_again_until_the_wait_is_over(
        self,
    ) -> None:
        clock = Clock()
        endpoint = Endpoint(None, start_error=DecisionsUnavailable("would not start"))
        laya = Laya(endpoint, KnownUnavailable(clock))
        for _ in range(4):
            with pytest.raises(DecisionsUnavailable, match="would not start"):
                await predict(laya)
        assert endpoint.connections == 1
        clock.now += Laya.RECHECK_S
        with pytest.raises(DecisionsUnavailable):
            await predict(laya)
        assert endpoint.connections == 2

    async def test_a_service_that_cannot_be_reached_is_left_alone_too(self) -> None:
        def refused(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        endpoint = Endpoint(refused)
        laya = Laya(endpoint, KnownUnavailable(Clock()))
        for _ in range(3):
            with pytest.raises(DecisionsUnavailable, match="could not be reached"):
                await predict(laya)
        assert endpoint.requests == 2, "the one retry of the first call, then nothing"

    async def test_an_answer_after_the_wait_is_answered_and_the_refusal_forgotten(self) -> None:
        clock = Clock()
        answers = iter([refusing("60"), lambda r: httpx.Response(200, json=GOOD)])
        current = [next(answers)]
        endpoint = Endpoint(lambda request: current[0](request))
        laya = Laya(endpoint, KnownUnavailable(clock))
        with pytest.raises(DecisionsUnavailable):
            await predict(laya)
        current[0] = next(answers)
        clock.now += 60
        await predict(laya)
        await predict(laya)
        assert endpoint.requests == 3


class TestTheServiceSaysWhichRefusalsHold:
    async def test_a_model_that_will_not_load_answers_503_with_retry_after(self) -> None:
        model = StubModel(fail=ModelUnavailable("igni's decision model could not be loaded"))
        async with client_for(DecisionsApp(model, "s3cret")) as http:
            reply = await http.post("/v1/predict", json=PREDICT, headers=AUTH)
        assert reply.status_code == 503
        assert reply.headers["retry-after"] == str(DecisionsApp.RETRY_AFTER_S)

    async def test_a_refusal_of_one_request_carries_no_wait(self) -> None:
        model = StubModel(fail=DecisionsUnavailable("Laya could not answer: too long"))
        async with client_for(DecisionsApp(model, "s3cret")) as http:
            reply = await http.post("/v1/predict", json=PREDICT, headers=AUTH)
        assert reply.status_code == 503
        assert "retry-after" not in reply.headers

    async def test_the_client_asks_a_service_whose_model_will_not_load_once(self) -> None:
        model = StubModel(fail=ModelUnavailable("igni's decision model could not be loaded"))
        app = DecisionsApp(model, "s3cret")

        class Served:
            def connection(self) -> Connection:
                return Connection(
                    base_url="http://decisions",
                    token="s3cret",
                    transport=httpx.ASGITransport(app=app.asgi),
                )

            def lost(self) -> None:
                return None

        laya = Laya(Served(), KnownUnavailable(Clock()))
        for _ in range(5):
            with pytest.raises(DecisionsUnavailable, match="could not be loaded"):
                await predict(laya)
        assert len(model.calls) == 1


class NoServiceLayer(Layer):
    name = "no-service"

    def starts_decisions_service(self) -> bool:
        return False


@pytest.fixture
def no_service_layer() -> Iterator[None]:
    layers.install(NoServiceLayer())
    try:
        yield
    finally:
        layers.reset()


class TestALayerThatStartsNoService:
    def test_with_no_url_nothing_is_started_and_the_refusal_says_why(
        self, no_service_layer, monkeypatch
    ) -> None:
        monkeypatch.delenv(URL_ENV, raising=False)
        started: list[object] = []
        monkeypatch.setattr(LocalDecisions, "_start", lambda self: started.append(self))
        endpoint = DecisionsEndpoints.configured()
        assert isinstance(endpoint, NoDecisions)
        with pytest.raises(DecisionsUnavailable) as raised:
            endpoint.connection()
        assert str(raised.value) == NO_SERVICE
        assert URL_ENV in NO_SERVICE
        assert started == []

    def test_a_url_still_points_it_at_a_shared_service(self, no_service_layer, monkeypatch) -> None:
        monkeypatch.setenv(URL_ENV, "http://decisions.node:8730")
        assert isinstance(DecisionsEndpoints.configured(), RemoteDecisions)

    def test_the_desktop_still_starts_its_own(self, monkeypatch) -> None:
        monkeypatch.delenv(URL_ENV, raising=False)
        layers.install(Layer())
        try:
            assert isinstance(DecisionsEndpoints.configured(), LocalDecisions)
        finally:
            layers.reset()

    async def test_the_guard_s_client_refuses_without_asking_anyone(
        self, no_service_layer, monkeypatch
    ) -> None:
        monkeypatch.delenv(URL_ENV, raising=False)
        laya = Laya()
        for _ in range(3):
            with pytest.raises(DecisionsUnavailable, match=URL_ENV):
                await predict(laya)

    def test_the_warning_names_the_url_not_an_install(self, no_service_layer, caplog) -> None:
        fallback = RulesOnlyFallback()
        with caplog.at_level(logging.WARNING, logger="igni_core.core.hooks.bypass_fallback"):
            fallback.note(DecisionsUnavailable(NO_SERVICE))
            fallback.note(DecisionsUnavailable(NO_SERVICE))
        [record] = caplog.records
        assert record.getMessage() == (
            f"Bypass safety check: the safety model is not available ({NO_SERVICE}), so only "
            f"its rules decide what to ask about. Point {URL_ENV} at a shared decisions service "
            "to turn it back on."
        )
