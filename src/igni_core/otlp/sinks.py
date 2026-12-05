"""Where an igni process's spans, metrics and logs are written."""

from __future__ import annotations

from typing import ClassVar

from opentelemetry.exporter.otlp.proto.grpc._log_exporter import (
    OTLPLogExporter as GrpcLogExporter,
)
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (
    OTLPMetricExporter as GrpcMetricExporter,
)
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
    OTLPSpanExporter as GrpcSpanExporter,
)
from opentelemetry.exporter.otlp.proto.http._log_exporter import (
    OTLPLogExporter as HttpLogExporter,
)
from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
    OTLPMetricExporter as HttpMetricExporter,
)
from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
    OTLPSpanExporter as HttpSpanExporter,
)
from opentelemetry.sdk._logs.export import LogRecordExporter
from opentelemetry.sdk.metrics.export import (
    MetricExporter,
    MetricReader,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.trace.export import SpanExporter
from pydantic import BaseModel, ConfigDict

from igni_core.otlp.endpoint import OtlpEndpoint


class OtelSinks(BaseModel):
    """Where spans, metrics and logs are written: the collector, or a test's memory."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    span_exporter: SpanExporter
    metric_reader: MetricReader
    #: None exports no logs.
    log_exporter: LogRecordExporter | None = None

    #: How often metrics are pushed to the collector.
    METRIC_INTERVAL_MS: ClassVar[int] = 60_000

    @classmethod
    def otlp(cls, config: OtlpEndpoint) -> OtelSinks:
        """OTLP exporters for ``config``'s collector, and nothing else.

        Any object with ``endpoint``, ``protocol`` and ``headers`` will do:
        igni's ``telemetry.otlp`` settings, or the decisions service's variables.
        """
        base = config.endpoint.rstrip("/")
        headers = dict(config.headers)
        if config.protocol == "grpc":
            insecure = base.lower().startswith("http://")
            spans: SpanExporter = GrpcSpanExporter(
                endpoint=base, headers=headers, insecure=insecure
            )
            metrics: MetricExporter = GrpcMetricExporter(
                endpoint=base, headers=headers, insecure=insecure
            )
            logs: LogRecordExporter = GrpcLogExporter(
                endpoint=base, headers=headers, insecure=insecure
            )
        else:
            spans = HttpSpanExporter(endpoint=f"{base}/v1/traces", headers=headers)
            metrics = HttpMetricExporter(endpoint=f"{base}/v1/metrics", headers=headers)
            logs = HttpLogExporter(endpoint=f"{base}/v1/logs", headers=headers)
        return cls(
            span_exporter=spans,
            metric_reader=PeriodicExportingMetricReader(
                metrics, export_interval_millis=cls.METRIC_INTERVAL_MS
            ),
            log_exporter=logs,
        )


__all__ = ["OtelSinks"]
