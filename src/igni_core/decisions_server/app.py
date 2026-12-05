"""The decisions service's HTTP surface: predict, decide, health — behind one shared secret.

``POST /v1/predict`` (:class:`PredictCall` → :class:`PredictAnswer`)
is the Bypass guard's raw question set on one checkpoint;
``POST /v1/decide`` (:class:`DecideCall` → :class:`DecideAnswer`) is an
extension's ``host.decide``. A model that cannot load or run answers
``503`` with a :class:`DecisionsFailure`, and with ``Retry-After`` when
asking again soon will not help; a request without the secret
answers ``401``. ``GET /v1/health`` says whether the model is loaded.

The model runs off the event loop; the gate inside
:class:`~igni_core.decisions_server.model.LayaModel` orders callers.
With :class:`~igni_core.decisions_server.telemetry.DecisionsTelemetry`,
each predict and decide call is traced and counted for the operator's
collector.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import time
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from igni_core.core.decisions.laya_wire import LayaQuestions, LayaResult
from igni_core.core.decisions.schemas import (
    DecisionRequest,
    DecisionsUnavailable,
    ModelUnavailable,
    Priority,
)
from igni_core.core.decisions.service_wire import (
    DecideAnswer,
    DecideCall,
    DecisionsFailure,
    PredictAnswer,
    PredictCall,
)
from igni_core.decisions_server.call_facts import CallFacts
from igni_core.decisions_server.call_record import CallRecord
from igni_core.decisions_server.telemetry import DecisionsTelemetry


class DecisionModel(Protocol):
    @property
    def loaded(self) -> bool: ...

    def predict(
        self, state: dict[str, str], questions: LayaQuestions, model: str, priority: Priority
    ) -> LayaResult: ...

    def decide(self, request: DecisionRequest) -> list[LayaResult]: ...


class Activity:
    """When the service last answered, and how many calls are in flight — for idling out."""

    def __init__(self) -> None:
        self.in_flight = 0
        self.last = time.monotonic()

    def idle_for(self) -> float:
        return 0.0 if self.in_flight else time.monotonic() - self.last


class DecisionsApp:
    """The Starlette app, over a model and a secret."""

    #: How long a caller should leave a model that would not load alone.
    RETRY_AFTER_S = 300

    def __init__(
        self, model: DecisionModel, secret: str, *, telemetry: DecisionsTelemetry | None = None
    ) -> None:
        if not secret:
            raise ValueError("the decisions service needs a secret")
        self._model = model
        self._expected = f"Bearer {secret}".encode()
        self.activity = Activity()
        self.telemetry = telemetry
        self.asgi = Starlette(
            routes=[
                Route("/v1/predict", self._predict, methods=["POST"]),
                Route("/v1/decide", self._decide, methods=["POST"]),
                Route("/v1/health", self._health, methods=["GET"]),
            ]
        )

    async def _predict(self, request: Request) -> Response:
        return await self._recorded("predict", request, PredictCall, self._run_predict)

    async def _decide(self, request: Request) -> Response:
        return await self._recorded("decide", request, DecideCall, self._run_decide)

    async def _recorded(
        self, route: str, request: Request, shape: type[BaseModel], run: Any
    ) -> Response:
        """:meth:`_answer`, as one call the telemetry traces and counts, when there is telemetry."""
        record = self.telemetry.call(route, request.headers) if self.telemetry else CallRecord()
        with record:
            response = await self._answer(request, shape, run, record)
            if not record.status:
                record.answered(response.status_code)
            return response

    async def _health(self, request: Request) -> Response:
        if not self._authorised(request):
            return self._refuse()
        return JSONResponse({"ok": True, "loaded": self._model.loaded})

    async def _run_predict(self, call: PredictCall, record: CallRecord) -> BaseModel:
        record.asked(
            CallFacts(
                checkpoints=[call.model],
                priority=call.priority.name.lower(),
                questions=len(call.questions),
                contexts=1,
            )
        )
        result = await asyncio.to_thread(
            self._model.predict, call.state, call.laya_questions(), call.model, call.priority
        )
        record.answered(200, truncated=result.usage.cut)
        return PredictAnswer(result=result)

    async def _run_decide(self, call: DecideCall, record: CallRecord) -> BaseModel:
        record.asked(
            CallFacts(
                priority=Priority.EXTENSION.name.lower(),
                questions=len(call.request.questions),
                contexts=len(call.request.contexts),
            )
        )
        results = await asyncio.to_thread(self._model.decide, call.request)
        routed = sorted({r.routing.model for r in results if r.routing.model})
        record.answered(200, truncated=any(r.usage.cut for r in results), checkpoints=routed)
        return DecideAnswer(results=results)

    async def _answer(
        self, request: Request, shape: type[BaseModel], run: Any, record: CallRecord
    ) -> Response:
        if not self._authorised(request):
            return self._refuse()
        try:
            call = shape.model_validate_json(await request.body())
        except ValidationError as exc:
            # ``exc.json`` renders what ``errors()`` cannot (the body's bytes, a
            # validator's exception); the body itself is not echoed back.
            detail = json.loads(exc.json(include_url=False, include_input=False))
            return JSONResponse({"detail": detail}, status_code=422)
        self.activity.in_flight += 1
        try:
            answer = await run(call, record)
        except DecisionsUnavailable as exc:
            failure = DecisionsFailure(error="unavailable", detail=str(exc))
            headers = (
                {"retry-after": str(self.RETRY_AFTER_S)}
                if isinstance(exc, ModelUnavailable)
                else None
            )
            record.answered(503)
            return JSONResponse(failure.model_dump(), status_code=503, headers=headers)
        finally:
            self.activity.in_flight -= 1
            self.activity.last = time.monotonic()
        return JSONResponse(answer.model_dump(mode="json"))

    def _authorised(self, request: Request) -> bool:
        # Starlette reads header bytes as latin-1; encode back the same way.
        given = request.headers.get("authorization", "").encode("latin-1")
        return hmac.compare_digest(given, self._expected)

    @staticmethod
    def _refuse() -> Response:
        failure = DecisionsFailure(error="unauthorized", detail="the decisions secret is required")
        return JSONResponse(failure.model_dump(), status_code=401)


__all__ = ["Activity", "DecisionModel", "DecisionsApp"]
