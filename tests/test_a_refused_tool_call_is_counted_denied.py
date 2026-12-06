"""A tool call the person refuses in the approval dialog is a ``denied`` tool call in the telemetry.

It never runs, so the instrumentation made no span for it and
``igni.tool.calls`` never counted it: on the KVM proof of 2026-12-06 the
Agents & tools dashboard's denials stayed empty while calls were refused.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from igni_core.backend.hitl_controller import HitlController
from igni_core.backend.pending_requirements_store import PendingRequirementsStore
from igni_core.backend.schemas_pause import PendingRequirement
from igni_core.core.config.schemas.telemetry import OtlpConfig, TelemetryConfig
from igni_core.core.config.settings import Settings
from igni_core.core.observability import OtelRuntime
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.otlp.sinks import OtelSinks
from igni_core.protocol import messages as msg


class Sinks:
    def __init__(self) -> None:
        self.spans = InMemorySpanExporter()
        self.metrics = InMemoryMetricReader()

    def start(self) -> None:
        settings = Settings(
            telemetry=TelemetryConfig(otlp=OtlpConfig(endpoint="http://127.0.0.1:4318"))
        )
        sinks = OtelSinks(
            span_exporter=self.spans,
            metric_reader=self.metrics,
            log_exporter=InMemoryLogRecordExporter(),
        )
        assert OtelRuntime.start(settings, sinks=sinks).ok

    def tool_calls(self) -> list[tuple[dict[str, object], int]]:
        OtelRuntime.flush()
        data = self.metrics.get_metrics_data()
        if data is None:
            return []
        return [
            (dict(point.attributes), point.value)
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == "igni.tool.calls"
            for point in metric.data.data_points
        ]


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    OtelRuntime.stop()
    yield
    OtelRuntime.stop()


async def _nothing():
    if False:
        yield  # pragma: no cover


async def _resolve(action: str) -> None:
    session = MagicMock()
    session.session_id = "s"
    session.main_team.acontinue_run = AsyncMock(return_value=_nothing())
    session.hook_executor.execute = AsyncMock(
        return_value=SimpleNamespace(should_continue=True, message="")
    )
    session.sub_agent_hitl = SubAgentHITLCoordinator()
    store = PendingRequirementsStore()
    req = MagicMock()
    req.tool_execution = SimpleNamespace(
        tool_name="run_shell_command", tool_args={"command": "rm -rf /tmp/x"}
    )
    await store.register("req-1", PendingRequirement(req=req, run_id="run-1"))
    decision = msg.HITLDecision(requirement_id="req-1", action=action, choice="once")
    [m async for m in HitlController(session, store).resolve_batch([decision])]


async def test_a_refusal_is_a_denied_call_and_a_span_that_says_deny() -> None:
    sinks = Sinks()
    sinks.start()
    await _resolve("reject")

    assert sinks.tool_calls() == [
        (
            {
                "tool.name": "run_shell_command",
                "igni.outcome": "denied",
                "igni.permission.decision": "deny",
            },
            1,
        )
    ]
    [span] = [s for s in sinks.spans.get_finished_spans() if s.name == "run_shell_command"]
    assert span.attributes["igni.permission.decision"] == "deny"


async def test_an_approval_counts_nothing_before_the_tool_runs() -> None:
    sinks = Sinks()
    sinks.start()
    await _resolve("confirm")
    assert sinks.tool_calls() == []


async def test_nothing_is_recorded_while_nothing_is_exported() -> None:
    await _resolve("reject")
    assert OtelRuntime.current() is None
