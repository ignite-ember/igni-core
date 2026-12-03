"""Laya, asked over HTTP: the backend's client for igni's decisions service.

Laya answers typed questions — choice, score, yes/no — about a short
text. It brings torch and gigabytes of checkpoints, so it does not run in
the backend: it runs in the decisions service
(:mod:`igni_core.decisions_server`), and this client asks it. Two
callers share the process's one client, :data:`process_laya`:

* the Bypass guard (:mod:`igni_core.core.hooks.bypass_guard`), on the
  approval path, with the ``typed-decisions`` checkpoint it was
  measured on (:meth:`Laya.predict`);
* extensions, through ``host.decide``, with Laya's general checkpoints
  (:meth:`Laya.decide`).

The service puts approvals first, across every backend it serves. Where
it is, is :mod:`~igni_core.core.decisions.endpoints`'s to say.

Anything that keeps an answer from coming back — the service will not
start, cannot be reached, or cannot load the model — is
:class:`~.schemas.DecisionsUnavailable`: never a guess. Those three are
remembered (:class:`~.known_unavailable.KnownUnavailable`) and answered
without asking until it is worth asking again.
"""

from __future__ import annotations

import asyncio
import threading
from typing import TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from igni_core.core.activity.http import busy_call
from igni_core.core.decisions.endpoints import Connection, DecisionsEndpoint, DecisionsEndpoints
from igni_core.core.decisions.known_unavailable import KnownUnavailable
from igni_core.core.decisions.laya_wire import LayaResult
from igni_core.core.decisions.schemas import (
    Decision,
    DecisionQuestion,
    DecisionRequest,
    DecisionsUnavailable,
    Priority,
)
from igni_core.core.decisions.service_wire import (
    DecideAnswer,
    DecideCall,
    DecisionsFailure,
    PredictAnswer,
    PredictCall,
)

Answer = TypeVar("Answer", bound=BaseModel)


class Laya:
    """The backend's way to ask Laya: one per process, shared by the guard and extensions."""

    #: A first call may wait for the service to load a checkpoint.
    TIMEOUT = httpx.Timeout(300.0, connect=10.0)
    #: How long a service that would not start, or could not be reached, is left alone.
    RECHECK_S = 300.0

    def __init__(
        self, endpoint: DecisionsEndpoint | None = None, known: KnownUnavailable | None = None
    ) -> None:
        #: None until first asked: then the one the environment configures.
        self._endpoint = endpoint
        self._endpoint_lock = threading.Lock()
        self._known = known or KnownUnavailable()

    async def predict(
        self,
        state: dict[str, str],
        questions: list[DecisionQuestion],
        *,
        model: str,
        priority: Priority = Priority.APPROVAL,
    ) -> Decision:
        """Every question's answer from one checkpoint — for a caller that measured its questions on it.

        A context longer than Laya reads is answered on what it reads:
        that is how the caller measured it.
        """
        call = PredictCall(state=state, questions=questions, model=model, priority=priority)
        answer = await self._ask("/predict", call, PredictAnswer)
        return self._decision(answer.result, questions, allow_truncated=True)

    async def decide(self, request: DecisionRequest) -> list[Decision]:
        """Every context's decision, from Laya's general checkpoints, behind the approvals."""
        answer = await self._ask("/decide", DecideCall(request=request), DecideAnswer)
        return [self._decision(result, request.questions) for result in answer.results]

    @staticmethod
    def _decision(
        result: LayaResult, questions: list[DecisionQuestion], *, allow_truncated: bool = False
    ) -> Decision:
        try:
            return result.decision(questions, allow_truncated=allow_truncated)
        except KeyError as exc:
            # The service answered 200 but left a question out: never a guess.
            raise DecisionsUnavailable("igni's decisions service answered nonsense") from exc

    async def _ask(self, path: str, call: BaseModel, shape: type[Answer]) -> Answer:
        self._known.check()
        body = call.model_dump_json()
        for attempt in (1, 2):
            try:
                connection = await self._connection()
            except DecisionsUnavailable as exc:
                self._known.remember(exc, self.RECHECK_S)
                raise
            try:
                async with (
                    busy_call("decisions"),
                    httpx.AsyncClient(
                        base_url=connection.base_url,
                        transport=connection.transport,
                        timeout=self.TIMEOUT,
                        headers={
                            "authorization": f"Bearer {connection.token}",
                            "content-type": "application/json",
                        },
                    ) as client,
                ):
                    response = await client.post(f"{connection.root}{path}", content=body)
            except httpx.ConnectError as exc:
                # A local service that idled out between our check and the call.
                self._where().lost()
                if attempt == 2:
                    refusal = DecisionsUnavailable(
                        f"igni's decisions service could not be reached ({exc})"
                    )
                    self._known.remember(refusal, self.RECHECK_S)
                    raise refusal from exc
                continue
            except httpx.HTTPError as exc:
                raise DecisionsUnavailable(
                    f"igni's decisions service did not answer ({type(exc).__name__})"
                ) from exc
            return self._answered(response, shape)
        raise AssertionError("unreachable")

    def _answered(self, response: httpx.Response, shape: type[Answer]) -> Answer:
        """The answer; a refusal the service says will hold is remembered for as long as it says."""
        try:
            answer = self._read(response, shape)
        except DecisionsUnavailable as exc:
            wait = self._retry_after(response)
            if wait is not None:
                self._known.remember(exc, wait)
            raise
        self._known.forget()
        return answer

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        if response.status_code != 503:
            return None
        try:
            seconds = float(response.headers.get("retry-after", ""))
        except ValueError:
            return None
        return min(seconds, Laya.RECHECK_S) if seconds > 0 else None

    def _where(self) -> DecisionsEndpoint:
        with self._endpoint_lock:
            if self._endpoint is None:
                self._endpoint = DecisionsEndpoints.configured()
            return self._endpoint

    async def _connection(self) -> Connection:
        # Starting a local service blocks for up to a few seconds.
        return await asyncio.to_thread(lambda: self._where().connection())

    @staticmethod
    def _read(response: httpx.Response, shape: type[Answer]) -> Answer:
        if response.status_code == 200:
            try:
                return shape.model_validate_json(response.content)
            except ValidationError as exc:
                raise DecisionsUnavailable("igni's decisions service answered nonsense") from exc
        try:
            failure = DecisionsFailure.model_validate_json(response.content)
            detail = failure.detail
        except ValidationError:
            detail = f"HTTP {response.status_code}"
        raise DecisionsUnavailable(detail)


#: The process's one Laya, shared by the Bypass guard and extensions, so a
#: desktop backend starts one decisions service, not one per caller. It
#: finds the service on its first call.
process_laya = Laya()


__all__ = ["Laya", "process_laya"]
