"""A window's ``traceparent``, continued by igni: the run or the call it asked for joins its trace.

The igni app times what a person waits for and sends the span's
``traceparent`` (W3C Trace Context) on the message that starts it — a
message, a command, an approval, an RPC. While igni exports to the
organisation's collector, that context is the parent of igni's own work
for it: the run's spans (Agno's, through OpenInference) and a server span
for each RPC (``rpc <method>``). Everything igni calls from there —
igni server over httpx, an MCP server's ``tools/call`` — carries the same
trace on. With nothing exported, a ``traceparent`` is ignored — and
without the ``otel`` extra nothing is ever exported, so the OpenTelemetry
API is imported behind the same guard as the runtime's.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import ClassVar

from igni_core.core.observability.runtime import OtelRuntime

try:
    from opentelemetry import context as otel_context
    from opentelemetry import trace
    from opentelemetry.trace import SpanKind, Status, StatusCode
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
except ImportError:  # the ``otel`` extra is not installed: OtelRuntime.current() is always None
    pass


class MessageTrace:
    """Continues the trace a window's message names, while igni exports."""

    TRACER: ClassVar[str] = "igni_core.backend"
    #: The window's own batches: a span for each would be exported in the next batch, and so on.
    UNTRACED: ClassVar[frozenset[str]] = frozenset({"telemetry_export"})

    @classmethod
    @contextlib.contextmanager
    def continued(cls, traceparent: str) -> Iterator[None]:
        """The work inside runs as a child of ``traceparent``; as it is with none or nothing exported."""
        parent = cls._parent(traceparent)
        if parent is None:
            yield
            return
        token = otel_context.attach(parent)
        try:
            yield
        finally:
            otel_context.detach(token)

    @classmethod
    @contextlib.contextmanager
    def rpc(cls, method: str, traceparent: str) -> Iterator[None]:
        """A server span for one RPC, under ``traceparent`` when there is one."""
        pipeline = OtelRuntime.current()
        if pipeline is None or method in cls.UNTRACED:
            yield
            return
        parent = cls._parent(traceparent)
        tracer = pipeline.tracer_provider.get_tracer(cls.TRACER)
        with tracer.start_as_current_span(
            f"rpc {method}",
            context=parent,
            kind=SpanKind.SERVER,
            attributes={"rpc.system": "igni", "rpc.method": method},
            record_exception=False,
            set_status_on_exception=False,
        ):
            yield

    @staticmethod
    def failed(code: str) -> None:
        """The current RPC answered with an error: its code is the span's ``error.type``."""
        if OtelRuntime.current() is None:
            return
        span = trace.get_current_span()
        if span.is_recording():
            span.set_attribute("error.type", code or "error")
            span.set_status(Status(StatusCode.ERROR))

    @staticmethod
    def _parent(traceparent: str) -> otel_context.Context | None:  # type: ignore[name-defined]
        if not traceparent or OtelRuntime.current() is None:
            return None
        parent = TraceContextTextMapPropagator().extract({"traceparent": traceparent})
        if not trace.get_current_span(parent).get_span_context().is_valid:
            return None
        return parent


__all__ = ["MessageTrace"]
