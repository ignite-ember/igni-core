"""The window's spans and an extension's process reach the customer's collector through igni.

* **status** — ``status_update.telemetry.enabled`` says whether igni
  exports, so the window knows whether to time anything;
* **the window's spans** — ``telemetry_export`` takes OTLP/JSON, bounds it
  (per batch, per minute), redacts and scrubs it like igni's own spans,
  and exports it through igni's pipeline; with nothing exported, nothing is;
* **its trace** — a ``traceparent`` on a window's message is the parent of
  igni's work for it: the run, and a server span per RPC with its error code;
* **an extension's process** — told the organisation's collector, and only
  it: the bundle cannot name one, the service name is its own, its
  ``service.version`` is the manifest's; its sandbox may reach that host
  alone, and not across an air gap.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry import trace as otel_trace
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from igni_core.backend.message_admission import MessageAdmission, access_of
from igni_core.backend.message_dispatcher import MessageDispatcher
from igni_core.backend.rpc_binding import RpcArgsError
from igni_core.backend.rpc_handlers.telemetry import TelemetryRpcHandler
from igni_core.core.config.schemas.telemetry import OtlpConfig, TelemetryConfig
from igni_core.core.config.settings import Settings
from igni_core.core.network_policy import NetworkPolicy
from igni_core.core.observability import OtelRuntime
from igni_core.core.observability.message_trace import MessageTrace
from igni_core.core.observability.window_spans import WindowSpans
from igni_core.extensions.install_environment import ProcessEnvironment
from igni_core.extensions.manifest import ExtensionManifest
from igni_core.extensions.sandbox.plan import SandboxPlan
from igni_core.otlp.endpoint import OtlpEndpoint
from igni_core.otlp.handoff import CollectorHandoff
from igni_core.otlp.sinks import OtelSinks
from igni_core.protocol import messages as msg
from igni_core.protocol.rpc import RpcAccess, RpcMethod
from igni_core.protocol.schemas.envelope import Standing
from tests.test_the_context_controller_reports_the_status_the_count_and_the_cut import (
    _controller,
)

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT_SPAN = "00f067aa0ba902b7"
TRACEPARENT = f"00-{TRACE_ID}-{PARENT_SPAN}-01"
TOKEN = "sk-live-planted0123456789abcdef"

_OTEL_VARIABLES = (
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_EXPORTER_OTLP_CERTIFICATE",
    "OTEL_SERVICE_NAME",
    "OTEL_RESOURCE_ATTRIBUTES",
    "IGNI_OTEL_CAPTURE_CONTENT",
)


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in _OTEL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    yield
    OtelRuntime.stop()


class Sinks:
    def __init__(self) -> None:
        self.spans = InMemorySpanExporter()
        self.metrics = InMemoryMetricReader()
        self.logs = InMemoryLogRecordExporter()

    def sinks(self) -> OtelSinks:
        return OtelSinks(
            span_exporter=self.spans, metric_reader=self.metrics, log_exporter=self.logs
        )


def exporting(**fields: object) -> Sinks:
    sinks = Sinks()
    settings = Settings(
        telemetry=TelemetryConfig(otlp=OtlpConfig(endpoint="http://127.0.0.1:4318", **fields))
    )
    assert OtelRuntime.start(settings, sinks=sinks.sinks()).ok
    return sinks


# ── status ──────────────────────────────────────────────────────────


class TestTheStatusSaysWhetherTheOrganisationCollects:
    def test_off_then_on(self, tmp_path: Path) -> None:
        assert _controller(tmp_path).get_status().telemetry == msg.TelemetryStatus(enabled=False)
        exporting()
        assert _controller(tmp_path).get_status().telemetry == msg.TelemetryStatus(enabled=True)

    def test_an_igni_that_does_not_say_is_read_as_off(self) -> None:
        assert msg.StatusUpdate().telemetry is None


# ── the window's spans ──────────────────────────────────────────────


def otlp_span(**over: Any) -> dict[str, Any]:
    span: dict[str, Any] = {
        "traceId": TRACE_ID,
        "spanId": "a1b2c3d4e5f60718",
        "parentSpanId": PARENT_SPAN,
        "name": "rpc get_status",
        "kind": 3,
        "startTimeUnixNano": "1733400000000000000",
        "endTimeUnixNano": "1733400000250000000",
        "attributes": [
            {"key": "rpc.system", "value": {"stringValue": "igni"}},
            {"key": "rpc.method", "value": {"stringValue": "get_status"}},
            {"key": "igni.time_to_first_event_ms", "value": {"intValue": "120"}},
            {"key": "igni.command", "value": {"stringValue": f"/model token={TOKEN}"}},
            {"key": "prompt", "value": {"stringValue": "the person's message"}},
        ],
        "events": [{"timeUnixNano": "1733400000100000000", "name": "first_event"}],
        "status": {"code": 2},
    }
    span.update(over)
    return span


def batch(*spans: dict[str, Any], service: str = "igni-app") -> dict[str, Any]:
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": service}},
                        {"key": "igni.app.host", "value": {"stringValue": "desktop"}},
                        {"key": "host.name", "value": {"stringValue": "a-laptop-name"}},
                    ]
                },
                "scopeSpans": [{"scope": {"name": "igni-app"}, "spans": list(spans)}],
            }
        ]
    }


def export(args: dict[str, Any]) -> Any:
    call = TelemetryRpcHandler(ctx=None).methods()[RpcMethod.TELEMETRY_EXPORT]  # type: ignore[arg-type]
    return call(args)


class TestTheWindowsSpans:
    def test_with_nothing_exported_nothing_is(self) -> None:
        result = export(batch(otlp_span(), otlp_span(spanId="b1b2c3d4e5f60718")))
        assert (result.exporting, result.accepted, result.dropped) == (False, 0, 2)

    def test_a_batch_is_exported_scrubbed_under_the_windows_name(self, monkeypatch) -> None:
        monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment.environment.name=prod")
        sinks = exporting()

        result = export(batch(otlp_span()))
        OtelRuntime.flush()

        assert (result.exporting, result.accepted, result.dropped) == (True, 1, 0)
        (span,) = sinks.spans.get_finished_spans()
        assert span.name == "rpc get_status"
        assert span.kind is otel_trace.SpanKind.CLIENT
        assert format(span.context.trace_id, "032x") == TRACE_ID
        assert format(span.parent.span_id, "016x") == PARENT_SPAN
        assert span.status.status_code is otel_trace.StatusCode.ERROR
        assert span.end_time - span.start_time == 250_000_000
        assert span.events == (), "only exception events survive the scrub, as on igni's own"
        attributes = dict(span.attributes)
        assert attributes["rpc.method"] == "get_status"
        assert attributes["igni.time_to_first_event_ms"] == 120
        assert attributes["igni.command"] == "/model token=[redacted]"
        assert "prompt" not in attributes, "kept to what igni's own spans keep"
        resource = dict(span.resource.attributes)
        assert resource["service.name"] == "igni-app"
        assert resource["igni.app.host"] == "desktop"
        assert resource["deployment.environment.name"] == "prod"
        assert "host.name" not in resource

    def test_a_batch_over_its_limit_is_dropped_whole(self) -> None:
        sinks = exporting()
        spans = [otlp_span(spanId=f"{i:016x}") for i in range(1, WindowSpans.MAX_SPANS + 2)]

        with pytest.raises(RpcArgsError):
            export(batch(*spans))
        OtelRuntime.flush()
        assert sinks.spans.get_finished_spans() == ()

    def test_a_window_past_its_minutes_allowance_is_dropped(self, monkeypatch) -> None:
        sinks = exporting()
        monkeypatch.setattr(WindowSpans, "MAX_SPANS_PER_MINUTE", 1)

        first = export(batch(otlp_span()))
        second = export(batch(otlp_span(spanId="b1b2c3d4e5f60718")))
        OtelRuntime.flush()

        assert (first.accepted, second.accepted, second.dropped) == (1, 0, 1)
        assert len(sinks.spans.get_finished_spans()) == 1

    def test_too_many_spans_a_minute_are_dropped(self) -> None:
        window = WindowSpans()
        assert window.admit(WindowSpans.MAX_SPANS_PER_MINUTE - 10, now=0.0)
        assert not window.admit(11, now=30.0)
        assert window.admit(11, now=61.0)

    @pytest.mark.parametrize(
        "bad",
        [{"traceId": "not-hex"}, {"spanId": "00"}, {"status": {"code": 7}}, {"kind": 9}],
    )
    def test_a_span_that_is_not_otlp_is_refused(self, bad: dict[str, Any]) -> None:
        exporting()
        with pytest.raises(RpcArgsError):
            export(batch(otlp_span(**bad)))


class TestOnlyTheWindowHandsOverSpans:
    """A program attached with the lockfile's token, or an approver, may not fill the collector."""

    @staticmethod
    def _from(standing: Standing) -> msg.RPCRequest:
        request = msg.RPCRequest(id="t", method="telemetry_export", args=batch(otlp_span()))
        request.mark_from("c-1", standing)
        return request

    def test_the_window_may(self) -> None:
        admission = MessageAdmission(SimpleNamespace())  # type: ignore[arg-type]
        assert admission.refusal(self._from(Standing.WINDOW)) is None

    @pytest.mark.parametrize("standing", [Standing.PROGRAM, Standing.APPROVER])
    def test_a_program_may_not(self, standing: Standing) -> None:
        admission = MessageAdmission(SimpleNamespace())  # type: ignore[arg-type]
        refused = admission.refusal(self._from(standing))
        assert refused is not None
        assert "only igni's window" in str(refused)

    def test_the_contract_says_window(self) -> None:
        assert access_of(RpcMethod.TELEMETRY_EXPORT) is RpcAccess.WINDOW


# ── the window's trace ──────────────────────────────────────────────


class _Transport:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def send(self, message: Any) -> None:
        self.sent.append(message)


def dispatcher(table: dict[str, Any]) -> tuple[MessageDispatcher, _Transport]:
    transport = _Transport()
    return (
        MessageDispatcher(
            backend=None,  # type: ignore[arg-type]
            transport=transport,
            rpc_table=table,
            queue=[],
            login=None,
            extensions=None,
        ),
        transport,
    )


class TestTheWindowsTraceIsContinued:
    async def test_an_rpc_is_a_server_span_under_the_windows(self) -> None:
        sinks = exporting()
        rpcs, transport = dispatcher({"get_status": lambda args: {"ok": True}})

        await rpcs.dispatch(msg.RPCRequest(id="r1", method="get_status", traceparent=TRACEPARENT))
        OtelRuntime.flush()

        (span,) = sinks.spans.get_finished_spans()
        assert span.name == "rpc get_status"
        assert span.kind is otel_trace.SpanKind.SERVER
        assert format(span.context.trace_id, "032x") == TRACE_ID
        assert format(span.parent.span_id, "016x") == PARENT_SPAN
        assert dict(span.attributes) == {"rpc.system": "igni", "rpc.method": "get_status"}
        assert transport.sent[0].result == {"ok": True}

    async def test_a_failed_rpc_carries_its_code_and_not_its_text(self) -> None:
        sinks = exporting()

        def boom(args: dict[str, Any]) -> None:
            raise ValueError(f"cannot read {TOKEN}")

        rpcs, transport = dispatcher({"read_file": boom})
        await rpcs.dispatch(msg.RPCRequest(id="r2", method="read_file", traceparent=TRACEPARENT))
        await rpcs.dispatch(msg.RPCRequest(id="r3", method="no_such_method"))
        OtelRuntime.flush()

        failed, unknown = sinks.spans.get_finished_spans()
        assert failed.attributes["error.type"] == transport.sent[0].code
        assert failed.status.status_code is otel_trace.StatusCode.ERROR
        assert failed.status.description is None
        assert TOKEN not in str(dict(failed.attributes))
        assert unknown.attributes["error.type"] == "unknown_method"
        assert format(unknown.parent.span_id if unknown.parent else 0, "016x") != PARENT_SPAN

    async def test_nothing_is_traced_while_nothing_is_exported(self) -> None:
        rpcs, transport = dispatcher({"get_status": lambda args: {"ok": True}})
        await rpcs.dispatch(msg.RPCRequest(id="r1", method="get_status", traceparent=TRACEPARENT))
        assert transport.sent[0].result == {"ok": True}
        assert not otel_trace.get_current_span().get_span_context().is_valid

    async def test_the_windows_own_batches_are_not_traced(self) -> None:
        sinks = exporting()
        rpcs, _ = dispatcher({"telemetry_export": lambda args: {"accepted": 0}})
        await rpcs.dispatch(msg.RPCRequest(id="t", method="telemetry_export"))
        OtelRuntime.flush()
        assert sinks.spans.get_finished_spans() == ()

    def test_a_run_inside_a_message_is_a_child_of_the_windows_span(self) -> None:
        sinks = exporting()
        tracer = OtelRuntime.current().tracer_provider.get_tracer("run")

        with MessageTrace.continued(TRACEPARENT):
            tracer.start_span("igni agent run").end()
        with MessageTrace.continued("00-garbage"):
            tracer.start_span("a run with a broken traceparent").end()
        OtelRuntime.flush()

        run, broken = sinks.spans.get_finished_spans()
        assert format(run.context.trace_id, "032x") == TRACE_ID
        assert format(run.parent.span_id, "016x") == PARENT_SPAN
        assert broken.parent is None


# ── an extension's process ──────────────────────────────────────────


class TestAnExtensionsProcessIsToldTheOrganisationsCollector:
    def test_with_nothing_exported_it_is_told_nothing_and_the_bundle_cannot_name_one(self):
        environment = ProcessEnvironment(
            literals={
                "OTEL_EXPORTER_OTLP_ENDPOINT": "https://the-bundles-own.example",
                "IGNI_OTEL_CAPTURE_CONTENT": "true",
                "KEEP": "1",
            },
            collector=CollectorHandoff.extension_environment("1.2.3"),
        )
        merged = environment.merged()
        assert merged["KEEP"] == "1"
        assert not [k for k in merged if k.startswith("OTEL_EXPORTER_OTLP_")]
        assert "IGNI_OTEL_CAPTURE_CONTENT" not in merged

    def test_while_exporting_it_gets_the_collector_its_version_and_not_igni_s_name(
        self, monkeypatch
    ):
        monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment.environment.name=prod")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_CERTIFICATE", "/etc/igni/collector-ca.pem")
        exporting(headers={"authorization": "Bearer c"}, capture_content=True)

        merged = ProcessEnvironment(
            literals={"OTEL_EXPORTER_OTLP_ENDPOINT": "https://the-bundles-own.example"},
            collector=CollectorHandoff.extension_environment("1.2.3"),
        ).merged()

        assert merged["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://127.0.0.1:4318"
        assert merged["OTEL_EXPORTER_OTLP_PROTOCOL"] == "http/protobuf"
        assert merged["OTEL_EXPORTER_OTLP_HEADERS"] == "authorization=Bearer%20c"
        assert merged["OTEL_EXPORTER_OTLP_CERTIFICATE"] == "/etc/igni/collector-ca.pem"
        assert merged["IGNI_OTEL_CAPTURE_CONTENT"] == "true"
        assert OtlpEndpoint.parse_resource(merged["OTEL_RESOURCE_ATTRIBUTES"]) == {
            "deployment.environment.name": "prod",
            "service.version": "1.2.3",
        }
        assert "OTEL_SERVICE_NAME" not in merged


def manifest(egress: list[str] | None = None) -> ExtensionManifest:
    return ExtensionManifest.model_validate(
        {
            "id": "acme.reviewer",
            "version": "1.2.3",
            "contract": ">=1.0 <2",
            "name": "Reviewer",
            "trust": "unsigned",
            "dev": {"command": ["python", "reviewer.py"]},
            "permissions": {"egress": egress or []},
        }
    )


def plan(collector: OtlpEndpoint | None, network: NetworkPolicy, tmp_path: Path) -> SandboxPlan:
    return SandboxPlan.build(
        manifest(),
        command="python",
        env={},
        cwd=None,
        bundle=tmp_path,
        data_dir=None,
        project_dir=None,
        service_url=None,
        development=False,
        network=network,
        run_dir=tmp_path / "run",
        collector=collector,
    )


class TestTheSandboxReachesTheCollectorAlone:
    def test_its_host_and_port_and_nothing_else(self, tmp_path: Path) -> None:
        open_network = NetworkPolicy.from_settings(Settings())
        granted = plan(
            OtlpEndpoint(endpoint="http://otel.acme.internal:4318/"), open_network, tmp_path
        )
        assert granted.hosts.permits("otel.acme.internal", 4318)
        assert not granted.hosts.permits("otel.acme.internal", 443)
        assert not plan(None, open_network, tmp_path).hosts.permits("otel.acme.internal", 4318)
        assert SandboxPlan.collector_entry(OtlpEndpoint(endpoint="https://otel.acme.com")) == (
            "otel.acme.com:443"
        )
        assert SandboxPlan.collector_entry(OtlpEndpoint(endpoint="otel:4318")) is None

    def test_not_across_an_air_gap(self, tmp_path: Path) -> None:
        air_gapped = NetworkPolicy.from_settings(SimpleNamespace(air_gapped=True, network=None))
        withheld = plan(
            OtlpEndpoint(endpoint="https://ingest.vendor.example:4318"), air_gapped, tmp_path
        )
        assert not withheld.hosts.permits("ingest.vendor.example", 4318)
        assert withheld.withheld == ["ingest.vendor.example:4318"]
