"""One call to the decisions service as a server span, continuing the caller's trace, and its metrics."""

from __future__ import annotations

import time
from collections.abc import Mapping
from types import TracebackType
from typing import ClassVar

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode, Tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.util.types import AttributeValue

from igni_core.decisions_server.call_record import CallRecord
from igni_core.decisions_server.decisions_meters import DecisionsMeters


class TracedCall(CallRecord):
    """A ``traceparent`` sent by igni server's relay is this span's parent: one trace, igni to Laya."""

    OUTCOMES: ClassVar[dict[int, str]] = {
        200: "ok",
        401: "unauthorized",
        422: "invalid",
        503: "unavailable",
    }

    def __init__(
        self, tracer: Tracer, meters: DecisionsMeters, route: str, headers: Mapping[str, str]
    ) -> None:
        super().__init__()
        self._tracer = tracer
        self._meters = meters
        self._route = route
        self._headers = {k.lower(): v for k, v in headers.items()}
        self._span: trace.Span | None = None
        self._token: object | None = None
        self._started = 0.0

    def __enter__(self) -> TracedCall:
        super().__enter__()
        parent = TraceContextTextMapPropagator().extract(carrier=self._headers)
        self._span = self._tracer.start_span(
            f"POST /v1/{self._route}",
            context=parent,
            kind=SpanKind.SERVER,
            attributes={
                "http.request.method": "POST",
                "http.route": f"/v1/{self._route}",
                "igni.decisions.route": self._route,
            },
        )
        self._token = otel_context.attach(trace.set_span_in_context(self._span, parent))
        self._meters.active.add(1, {"igni.decisions.route": self._route})
        self._started = time.perf_counter()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        seconds = time.perf_counter() - self._started
        status = self.status or (500 if kind is not None else 0)
        outcome = "error" if kind is not None else self.OUTCOMES.get(status, str(status))
        attributes = self.metric_attributes(status, outcome)
        self._meters.active.add(-1, {"igni.decisions.route": self._route})
        self._meters.record(attributes, self.facts, self.timing, seconds)
        span, token = self._span, self._token
        self._span = self._token = None
        if span is None:
            return
        span.set_attributes(
            attributes
            | {
                "igni.decisions.questions": self.facts.questions,
                "igni.decisions.contexts": self.facts.contexts,
                "igni.decisions.truncated": self.facts.truncated,
                "igni.decisions.queue_time_s": round(self.timing.queued_s, 6),
                "igni.decisions.inference_time_s": round(self.timing.inference_s, 6),
                "igni.decisions.load_time_s": round(self.timing.loading_s, 6),
            }
        )
        if kind is not None:
            span.set_attribute("error.type", kind.__name__)
        if kind is not None or status >= 500:
            span.set_status(Status(StatusCode.ERROR))
        span.end()
        if token is not None:
            otel_context.detach(token)  # type: ignore[arg-type]

    def metric_attributes(self, status: int, outcome: str) -> dict[str, AttributeValue]:
        """Route, checkpoint, priority, status and outcome: few values each, so fit for a metric."""
        attributes: dict[str, AttributeValue] = {
            "igni.decisions.route": self._route,
            "igni.decisions.outcome": outcome,
            "http.response.status_code": status,
        }
        if self.facts.checkpoints:
            attributes["igni.decisions.checkpoint"] = self.facts.checkpoint
        if self.facts.priority:
            attributes["igni.decisions.priority"] = self.facts.priority
        return attributes


__all__ = ["TracedCall"]
