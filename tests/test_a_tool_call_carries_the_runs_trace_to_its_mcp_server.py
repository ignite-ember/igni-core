"""A tool call carries the run's trace to its MCP server, in ``_meta``, and only while igni exports.

A real :class:`RequestMetaSession` against a real in-memory MCP server
whose tool reports the ``_meta`` it received (SEP-414: ``traceparent``).
The run continues the window's trace (``MessageTrace``), so the server's
spans join the turn's; with nothing exported no ``traceparent`` is sent.
"""

from __future__ import annotations

import pytest
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from igni_core.core.config.schemas.telemetry import OtlpConfig, TelemetryConfig
from igni_core.core.config.settings import Settings
from igni_core.core.observability import OtelRuntime
from igni_core.core.observability.message_trace import MessageTrace
from igni_core.otlp.sinks import OtelSinks
from tests.test_the_mcp_request_meta_session_adds_the_providers_meta import _meta, _session

pytestmark = pytest.mark.asyncio

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"


@pytest.fixture(autouse=True)
def _stopped():
    yield
    OtelRuntime.stop()


def _export() -> InMemorySpanExporter:
    spans = InMemorySpanExporter()
    settings = Settings(
        telemetry=TelemetryConfig(otlp=OtlpConfig(endpoint="http://127.0.0.1:4318"))
    )
    sinks = OtelSinks(span_exporter=spans, metric_reader=InMemoryMetricReader())
    assert OtelRuntime.start(settings, sinks=sinks).ok
    return spans


async def test_the_tool_call_carries_the_current_span_as_its_traceparent():
    _export()
    tracer = OtelRuntime.current().tracer_provider.get_tracer("run")
    async with _session() as (session, _):
        with (
            MessageTrace.continued(TRACEPARENT),
            tracer.start_as_current_span("TOOL notebook_read") as tool,
        ):
            got = await _meta(session)
    context = tool.get_span_context()
    assert got["traceparent"] == f"00-{TRACE_ID}-{context.span_id:016x}-01"


async def test_the_provider_s_meta_and_the_trace_travel_together():
    _export()
    tracer = OtelRuntime.current().tracer_provider.get_tracer("run")
    async with _session(request_meta=lambda: {"igni/caller": "acme.reviewer"}) as (session, _):
        with tracer.start_as_current_span("TOOL review"):
            got = await _meta(session)
    assert got["igni/caller"] == "acme.reviewer"
    assert got["traceparent"].split("-")[1] != "0" * 32


async def test_nothing_is_added_while_nothing_is_exported():
    async with _session() as (session, _):
        with MessageTrace.continued(TRACEPARENT):
            got = await _meta(session)
    assert got is None or "traceparent" not in got
