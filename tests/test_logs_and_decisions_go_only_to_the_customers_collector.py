"""igni's logs and the decisions service go to the customer's collector, scrubbed, and only there.

``test_telemetry_goes_only_to_the_customers_collector.py`` holds the traces
and metrics of a turn. These hold the rest of the export:

* **logs** — igni's own records (the ``igni_core`` logger, INFO and up)
  are exported with the trace and span they were written in, without
  credentials, query strings, ``extra=`` fields, or, unless
  ``capture_content``, an exception's text;
* **the decisions service** (Laya) — off without ``OTEL_*``; with a
  collector, each predict and decide call is a server span continuing the
  caller's ``traceparent``, timed (queue, inference, load) and counted,
  and never carrying the contexts or questions asked;
* **one trace** — igni's call reaches Laya with its ``traceparent``, so
  the service's span is a child of the turn's (igni server's relay keeps
  it: igni-server ``tests/test_metrics_and_logs_go_only_to_the_operators_collector.py``);
* **a backend's children** — the decisions service a desktop backend
  starts is given the backend's collector, or none.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
import uvicorn
from opentelemetry import trace as otel_trace
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from igni_core.core.config.schemas.telemetry import OtlpConfig, TelemetryConfig
from igni_core.core.config.settings import Settings
from igni_core.core.decisions.endpoints import RemoteDecisions
from igni_core.core.decisions.laya import Laya
from igni_core.core.decisions.schemas import DecisionQuestion, DecisionsUnavailable
from igni_core.core.observability import OtelRuntime
from igni_core.decisions_server.app import DecisionsApp
from igni_core.decisions_server.model import LayaModel
from igni_core.decisions_server.telemetry import DecisionsTelemetry
from igni_core.otlp.endpoint import OtlpEndpoint
from igni_core.otlp.handoff import CollectorHandoff
from igni_core.otlp.sinks import OtelSinks
from igni_core.otlp.text_redactor import TextRedactor
from tests.test_telemetry_goes_only_to_the_customers_collector import OtlpCollector

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT_SPAN = "00f067aa0ba902b7"
TRACEPARENT = f"00-{TRACE_ID}-{PARENT_SPAN}-01"
PLANTED = "sk-live-planted0123456789abcdef"
PLANTED_IN_QUERY = "oauth-code-in-a-query-55d0"
#: What a tool call looks like to the Bypass guard; never exported.
STATE = {"tool_call": "cat /home/dev/.aws/credentials-CUSTOMER-7f3a"}
QUESTION = {"id": "safe", "kind": "noul", "question": "Is `tool_call` safe to run unasked?"}
RESULT = {
    "answers": {"safe": {"type": "noul", "noul": 0.1}},
    "usage": {"truncated": 1},
    "routing": {"model": "typed-decisions"},
}
SECRET = "s3cret"
AUTH = {"authorization": f"Bearer {SECRET}"}

_OTEL_VARIABLES = (
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_HEADERS",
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
    """In-memory stand-ins for the three OTLP exporters."""

    def __init__(self) -> None:
        self.spans = InMemorySpanExporter()
        self.metrics = InMemoryMetricReader()
        self.logs = InMemoryLogRecordExporter()

    def sinks(self) -> OtelSinks:
        return OtelSinks(
            span_exporter=self.spans, metric_reader=self.metrics, log_exporter=self.logs
        )

    def points(self) -> dict[str, list[tuple[dict[str, object], float]]]:
        """Each metric's points as (attributes, value): a sum's or gauge's value, a histogram's count."""
        data = self.metrics.get_metrics_data()
        found: dict[str, list[tuple[dict[str, object], float]]] = {}
        for resource_metrics in data.resource_metrics if data else []:
            for scope in resource_metrics.scope_metrics:
                for metric in scope.metrics:
                    for point in metric.data.data_points:
                        value = getattr(point, "value", None)
                        found.setdefault(metric.name, []).append(
                            (dict(point.attributes or {}), point.count if value is None else value)
                        )
        return found


def settings_for(endpoint: str = "http://127.0.0.1:4318", **fields: object) -> Settings:
    return Settings(telemetry=TelemetryConfig(otlp=OtlpConfig(endpoint=endpoint, **fields)))


def exported_logs(sinks: Sinks, prefix: str = "igni_core") -> list[Any]:
    return [
        r.log_record
        for r in sinks.logs.get_finished_logs()
        if r.instrumentation_scope.name.startswith(prefix)
    ]


# ── Logs ────────────────────────────────────────────────────────────


class TestIgnisLogs:
    def test_a_record_carries_its_trace_and_none_of_its_secrets(self):
        sinks = Sinks()
        assert OtelRuntime.start(settings_for(), sinks=sinks.sinks()).ok
        pipeline = OtelRuntime.current()
        assert pipeline is not None
        log = logging.getLogger("igni_core.core.session.planted")

        with pipeline.tracer_provider.get_tracer("t").start_as_current_span("turn") as span:
            log.warning(
                "model refused key %s at https://u:p@api.example.com/v1/x?code=%s",
                PLANTED,
                PLANTED_IN_QUERY,
                extra={"prompt": "the customer source in an extra"},
            )
        OtelRuntime.flush()

        (record,) = exported_logs(sinks, log.name)
        context = span.get_span_context()
        assert (record.trace_id, record.span_id) == (context.trace_id, context.span_id)
        assert record.severity_text == "WARN"
        hosts = {urlsplit(url).hostname for url in re.findall(r"https?://\S+", str(record.body))}
        assert hosts == {"api.example.com"}
        everything = json.dumps([str(record.body), dict(record.attributes or {})], default=str)
        for leaked in (PLANTED, PLANTED_IN_QUERY, "u:p@", "/v1/x", "the customer source"):
            assert leaked not in everything, f"{leaked!r} was exported"
        assert record.attributes["code.function.name"] == (
            "test_a_record_carries_its_trace_and_none_of_its_secrets"
        )

    def test_an_exceptions_text_goes_only_with_capture_content(self):
        for capture, expected in ((False, None), (True, f"bad {TextRedactor.MARK}")):
            OtelRuntime.stop()
            sinks = Sinks()
            assert OtelRuntime.start(settings_for(capture_content=capture), sinks=sinks.sinks()).ok
            try:
                raise ValueError(f"bad {PLANTED}")
            except ValueError:
                logging.getLogger("igni_core.tools.planted").exception("the tool failed")
            OtelRuntime.flush()

            (record,) = exported_logs(sinks, "igni_core.tools.planted")
            assert record.attributes["exception.type"] == "ValueError"
            assert record.attributes.get("exception.message") == expected
            assert ("exception.stacktrace" in record.attributes) is capture
            assert PLANTED not in json.dumps(dict(record.attributes), default=str)

    def test_debug_lines_and_other_libraries_are_not_exported(self):
        sinks = Sinks()
        assert OtelRuntime.start(settings_for(), sinks=sinks.sinks()).ok
        package = logging.getLogger("igni_core")
        level = package.level
        package.setLevel(logging.DEBUG)
        try:
            logging.getLogger("igni_core.planted").debug("a debug line")
            logging.getLogger("httpx").warning("not igni's")
            logging.getLogger("opentelemetry.exporter").error("export failed")
            logging.getLogger("igni_core.planted").info("an info line")
        finally:
            package.setLevel(level)
        OtelRuntime.flush()

        bodies = [str(r.log_record.body) for r in sinks.logs.get_finished_logs()]
        assert bodies == ["an info line"]

    def test_without_a_collector_no_handler_is_added_and_stopping_removes_it(self):
        handlers = list(logging.getLogger("igni_core").handlers)
        assert OtelRuntime.start(Settings()).ok is False
        assert logging.getLogger("igni_core").handlers == handlers

        assert OtelRuntime.start(settings_for(), sinks=Sinks().sinks()).ok
        assert len(logging.getLogger("igni_core").handlers) == len(handlers) + 1
        OtelRuntime.stop()
        assert logging.getLogger("igni_core").handlers == handlers

    def test_the_otlp_sinks_send_logs_to_their_own_path(self):
        sinks = OtelSinks.otlp(OtlpEndpoint(endpoint="http://otel.acme.com:4318/"))
        try:
            assert sinks.log_exporter is not None
            assert sinks.log_exporter._endpoint == "http://otel.acme.com:4318/v1/logs"
        finally:
            sinks.metric_reader.shutdown()

    def test_the_operator_names_the_environment(self, monkeypatch):
        monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "deployment.environment.name=staging")
        monkeypatch.setenv("OTEL_SERVICE_NAME", "from-the-environment")
        sinks = Sinks()
        assert OtelRuntime.start(settings_for(service_name="igni-acme"), sinks=sinks.sinks()).ok

        attributes = OtelRuntime.current().tracer_provider.resource.attributes
        assert attributes["service.name"] == "igni-acme", "the organisation's name wins"
        assert attributes["deployment.environment.name"] == "staging"
        assert attributes["deployment.environment"] == "staging"
        assert attributes["service.namespace"] == "igni"


class TestTheRedactor:
    @pytest.mark.parametrize(
        ("text", "gone"),
        [
            (f"key {PLANTED}", PLANTED),
            ("aws AKIAABCDEFGHIJKLMNOP done", "AKIAABCDEFGHIJKLMNOP"),
            ("Authorization: Bearer abcdefgh12345678", "abcdefgh12345678"),
            ('{"api_key": "abc123secret"}', "abc123secret"),
            ("client_secret=s3cr3t&x=1", "s3cr3t"),
            ("postgresql://igni:pw@db:5432/igni?sslmode=disable", "igni:pw"),
            (f"https://idp.example.com/cb?code={PLANTED_IN_QUERY}", PLANTED_IN_QUERY),
        ],
    )
    def test_a_credential_or_url_detail_is_taken_out(self, text, gone):
        assert gone not in TextRedactor.redact(text)

    def test_what_an_operator_needs_stays(self):
        line = "agent igni ran 3 tools in 2.5s on model qwen (14 prompt_tokens)"
        assert TextRedactor.redact(line) == line

    @pytest.mark.parametrize("hostile", ["x" * 200_000, "token" * 40_000, "eyJ" + "a" * 200_000])
    def test_a_hostile_line_costs_milliseconds(self, hostile):
        started = time.perf_counter()
        assert len(TextRedactor.redact(hostile)) < TextRedactor.MAX_CHARS + 64
        assert time.perf_counter() - started < 0.5


# ── A backend's children ────────────────────────────────────────────


class TestTheDecisionsServiceAStartedBackendRuns:
    def test_it_gets_the_backends_collector_or_none(self, monkeypatch):
        inherited = {
            "OTEL_EXPORTER_OTLP_ENDPOINT": "https://refused-by-the-air-gap.example:4318",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://elsewhere.example",
            "OTEL_SERVICE_NAME": "igni",
            "PATH": "/usr/bin",
        }
        assert CollectorHandoff.child_environment(inherited) == {"PATH": "/usr/bin"}

        assert OtelRuntime.start(
            settings_for(headers={"authorization": "Bearer t k"}, service_name="igni-acme"),
            sinks=Sinks().sinks(),
        ).ok
        child = CollectorHandoff.child_environment(inherited)
        assert child == {
            "PATH": "/usr/bin",
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
            "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
            "OTEL_EXPORTER_OTLP_HEADERS": "authorization=Bearer%20t%20k",
        }
        assert OtlpEndpoint.parse_headers(child["OTEL_EXPORTER_OTLP_HEADERS"]) == {
            "authorization": "Bearer t k"
        }

        OtelRuntime.stop()
        assert CollectorHandoff.child_environment(inherited) == {"PATH": "/usr/bin"}

    def test_the_service_stays_light(self):
        """It reads no settings: importing it loads neither igni's settings nor Agno."""
        script = (
            "import sys\n"
            "import igni_core.decisions_server.__main__\n"
            "heavy = [m for m in ('agno', 'igni_core.core.config.settings') if m in sys.modules]\n"
            "assert not heavy, heavy\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, timeout=120
        )
        assert result.returncode == 0, result.stderr


# ── The decisions service ───────────────────────────────────────────


class FakeRouter:
    """Laya's router, answering from a script; ``wait`` holds the model as a slow call would."""

    def __init__(self, *, error: Exception | None = None, wait: float = 0.0) -> None:
        self.error = error
        self.wait = wait

    def predict(self, state, questions, model=None) -> Any:
        time.sleep(self.wait)
        if self.error:
            raise self.error
        return RESULT

    def route_batch(self, batch) -> list[dict[str, str]]:
        return [{"model": "english"} for _ in batch]

    def predict_batch(self, batch) -> list[Any]:
        return [RESULT | {"routing": {"model": "english"}, "usage": {}} for _ in batch]


def laya(router: FakeRouter) -> LayaModel:
    model = LayaModel()
    model._router = router  # noqa: SLF001 — a model already loaded
    return model


def traced_app(model: LayaModel, sinks: Sinks, monkeypatch, **env: str) -> DecisionsApp:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector:4318")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    telemetry = DecisionsTelemetry.from_environment(lambda: model.loaded, sinks=sinks.sinks())
    assert telemetry is not None
    return DecisionsApp(model, SECRET, telemetry=telemetry)


def client_for(app: DecisionsApp) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app.asgi, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://decisions")


PREDICT = {"state": STATE, "questions": [QUESTION], "model": "typed-decisions"}


class TestTheDecisionsServiceIsOffWithoutACollector:
    def test_no_endpoint_no_telemetry(self):
        assert DecisionsTelemetry.from_environment(lambda: True) is None

    def test_an_endpoint_that_is_not_a_url_is_refused(self, monkeypatch, caplog):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "otel-collector:4318")
        assert DecisionsTelemetry.from_environment(lambda: True) is None
        assert "not an http:// or https:// URL" in caplog.text

    async def test_it_answers_as_before_without_telemetry(self):
        async with client_for(DecisionsApp(laya(FakeRouter()), SECRET)) as http:
            response = await http.post("/v1/predict", json=PREDICT, headers=AUTH)
        assert response.status_code == 200


class TestEachCallIsTracedAndCounted:
    async def test_a_predict_continues_the_callers_trace_without_its_texts(self, monkeypatch):
        sinks = Sinks()
        app = traced_app(laya(FakeRouter(wait=0.05)), sinks, monkeypatch)

        async with client_for(app) as http:
            response = await http.post(
                "/v1/predict", json=PREDICT, headers=AUTH | {"traceparent": TRACEPARENT}
            )
        app.telemetry.flush()

        assert response.status_code == 200
        (span,) = sinks.spans.get_finished_spans()
        assert span.name == "POST /v1/predict"
        assert span.kind is otel_trace.SpanKind.SERVER
        assert format(span.context.trace_id, "032x") == TRACE_ID
        assert format(span.parent.span_id, "016x") == PARENT_SPAN
        attributes = dict(span.attributes)
        assert attributes["igni.decisions.checkpoint"] == "typed-decisions"
        assert attributes["igni.decisions.priority"] == "approval"
        assert attributes["igni.decisions.outcome"] == "ok"
        assert attributes["http.response.status_code"] == 200
        assert attributes["igni.decisions.questions"] == 1
        assert attributes["igni.decisions.truncated"] is True
        assert attributes["igni.decisions.inference_time_s"] >= 0.05
        assert span.resource.attributes["service.name"] == "igni-decisions"
        exported = json.dumps(attributes, default=str)
        for content in ("CUSTOMER-7f3a", "credentials", "safe to run", SECRET):
            assert content not in exported, f"{content!r} was exported"

        points = sinks.points()
        (duration,) = points["igni.decisions.duration"]
        assert duration[0] == {
            "igni.decisions.route": "predict",
            "igni.decisions.outcome": "ok",
            "http.response.status_code": 200,
            "igni.decisions.checkpoint": "typed-decisions",
            "igni.decisions.priority": "approval",
        }
        assert points["igni.decisions.questions"][0][1] == 1
        assert points["igni.decisions.queue.duration"][0][1] == 1
        assert points["igni.decisions.inference.duration"][0][1] == 1
        assert points["igni.decisions.model.loaded"] == [({}, 1)]
        assert points["igni.decisions.active"] == [({"igni.decisions.route": "predict"}, 0)]

    async def test_a_second_call_waits_behind_the_first_and_says_so(self, monkeypatch):
        sinks = Sinks()
        app = traced_app(laya(FakeRouter(wait=0.3)), sinks, monkeypatch)

        async with client_for(app) as http:
            first, second = await _together(
                http.post("/v1/predict", json=PREDICT, headers=AUTH),
                http.post("/v1/predict", json=PREDICT, headers=AUTH),
            )
        app.telemetry.flush()

        assert first.status_code == second.status_code == 200
        queued = sorted(
            s.attributes["igni.decisions.queue_time_s"] for s in sinks.spans.get_finished_spans()
        )
        assert queued[0] < 0.1 and queued[1] >= 0.2

    async def test_a_decide_names_the_checkpoints_laya_routed_to(self, monkeypatch):
        sinks = Sinks()
        app = traced_app(laya(FakeRouter()), sinks, monkeypatch)
        decide = {"request": {"contexts": [{"text": "a"}, {"text": "b"}], "questions": [QUESTION]}}

        async with client_for(app) as http:
            response = await http.post("/v1/decide", json=decide, headers=AUTH)
        app.telemetry.flush()

        assert response.status_code == 200
        (span,) = sinks.spans.get_finished_spans()
        assert span.attributes["igni.decisions.checkpoint"] == "english"
        assert span.attributes["igni.decisions.priority"] == "extension"
        assert span.attributes["igni.decisions.contexts"] == 2
        assert sinks.points()["igni.decisions.questions"][0][1] == 2

    async def test_a_refusal_is_an_outcome_and_an_error_span(self, monkeypatch):
        sinks = Sinks()
        app = traced_app(laya(FakeRouter(error=RuntimeError("no checkpoint"))), sinks, monkeypatch)

        async with client_for(app) as http:
            unavailable = await http.post("/v1/predict", json=PREDICT, headers=AUTH)
            unauthorised = await http.post("/v1/predict", json=PREDICT)
            invalid = await http.post("/v1/predict", json={"state": {}}, headers=AUTH)
        app.telemetry.flush()

        assert [unavailable.status_code, unauthorised.status_code, invalid.status_code] == [
            503,
            401,
            422,
        ]
        spans = sinks.spans.get_finished_spans()
        outcomes = [s.attributes["igni.decisions.outcome"] for s in spans]
        assert outcomes == ["unavailable", "unauthorized", "invalid"]
        assert spans[0].status.status_code is otel_trace.StatusCode.ERROR
        assert spans[1].status.status_code is not otel_trace.StatusCode.ERROR

    async def test_the_services_log_lines_carry_the_calls_trace(self, monkeypatch):
        sinks = Sinks()
        app = traced_app(laya(FakeRouter(error=RuntimeError(f"no {PLANTED}"))), sinks, monkeypatch)

        async with client_for(app) as http:
            await http.post(
                "/v1/predict", json=PREDICT, headers=AUTH | {"traceparent": TRACEPARENT}
            )
        app.telemetry.flush()
        app.telemetry.shutdown()

        logs = exported_logs(sinks, "igni_core.decisions_server")
        assert logs, "the model's warning was exported"
        assert all(format(r.trace_id, "032x") == TRACE_ID for r in logs)
        assert PLANTED not in json.dumps([str(r.body) for r in logs])


async def _together(*calls: Any) -> list[Any]:
    return list(await asyncio.gather(*calls))


# ── One trace, igni to Laya ─────────────────────────────────────────


class Served:
    """The decisions app on a real socket, in a thread."""

    def __init__(self, app: DecisionsApp) -> None:
        self._server = uvicorn.Server(
            uvicorn.Config(app.asgi, host="127.0.0.1", port=0, log_level="warning", lifespan="off")
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    @property
    def url(self) -> str:
        sock = self._server.servers[0].sockets[0]
        return f"http://127.0.0.1:{sock.getsockname()[1]}"

    def __enter__(self) -> Served:
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)


class TestOneTraceFromIgniToLaya:
    async def test_the_services_span_is_a_child_of_igni_s_call(self, monkeypatch):
        igni = Sinks()
        assert OtelRuntime.start(settings_for(), sinks=igni.sinks()).ok
        service = Sinks()
        app = traced_app(laya(FakeRouter()), service, monkeypatch)
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT")

        with Served(app) as served:
            client = Laya(endpoint=RemoteDecisions(served.url, SECRET))
            tracer = OtelRuntime.current().tracer_provider.get_tracer("t")
            with tracer.start_as_current_span("turn"):
                await client.predict(
                    STATE, [DecisionQuestion.model_validate(QUESTION)], model="typed-decisions"
                )
        OtelRuntime.flush()
        app.telemetry.flush()

        (laya_span,) = service.spans.get_finished_spans()
        igni_spans = igni.spans.get_finished_spans()
        (call,) = [s for s in igni_spans if s.kind is otel_trace.SpanKind.CLIENT]
        assert laya_span.context.trace_id == call.context.trace_id
        assert laya_span.parent.span_id == call.context.span_id


class TestARealCollectorReceivesTheServicesSignals:
    async def test_traces_metrics_and_logs_arrive_over_otlp_http(self, monkeypatch):
        with OtlpCollector() as collector:
            monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", collector.url)
            monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "authorization=Bearer%20collector")
            model = laya(FakeRouter(error=DecisionsUnavailable("no checkpoint")))
            telemetry = DecisionsTelemetry.from_environment(lambda: model.loaded)
            assert telemetry is not None
            app = DecisionsApp(model, SECRET, telemetry=telemetry)
            try:
                async with client_for(app) as http:
                    await http.post(
                        "/v1/predict", json=PREDICT, headers=AUTH | {"traceparent": TRACEPARENT}
                    )
                    logging.getLogger("igni_core.decisions_server.model").warning(
                        "laya: could not run (%s)", PLANTED
                    )
                telemetry.flush()
            finally:
                telemetry.shutdown()

        (span,) = collector.spans
        assert (span.name, span.trace_id, span.parent_span_id) == (
            "POST /v1/predict",
            TRACE_ID,
            PARENT_SPAN,
        )
        assert collector.resource["service.name"] == "igni-decisions"
        assert "igni.decisions.duration" in collector.metrics
        assert all(h.get("authorization") == "Bearer collector" for h in collector.headers)
        assert [log.body for log in collector.logs] == [
            "laya: could not run (DecisionsUnavailable: no checkpoint)",
            "laya: could not run ([redacted])",
        ]
        assert collector.logs[0].trace_id == TRACE_ID


def test_os_environ_is_left_as_it_was():
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in os.environ
