"""The OpenTelemetry SDK, set up for one collector.

Built only by :class:`~igni_core.core.observability.runtime.OtelRuntime`,
and only once :class:`~igni_core.core.observability.target.OtlpTarget`
has said there is a collector igni may reach. Nothing here is global: the
tracer and meter providers are handed to the instrumentations rather than
installed as OpenTelemetry's process-wide defaults, so a library that
traces by itself does not start exporting through igni's collector, and
stopping the pipeline leaves the process as it found it. igni's own log
records (the ``igni_core`` logger, INFO and up) go to the same collector
through :class:`~igni_core.otlp.log_handler.OtlpLogHandler`.
"""

from __future__ import annotations

import logging
from typing import ClassVar

from openinference.instrumentation import TraceConfig
from openinference.instrumentation.agno import AgnoInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from igni_core import __version__
from igni_core.core.config.schemas.telemetry import OtlpConfig
from igni_core.core.observability.content import ContentScrubbingExporter
from igni_core.core.observability.run_spans import RunSpanProcessor
from igni_core.otlp.log_handler import OtlpLogHandler
from igni_core.otlp.resource import IgniResource
from igni_core.otlp.sinks import OtelSinks


class OtelPipeline:
    """Providers, processors and instrumentations for one collector."""

    #: The logger whose records are exported: every igni module's, as the backend's log file.
    LOGGER: ClassVar[str] = "igni_core"
    #: DEBUG is for a person at the keyboard, not a collector.
    LOG_LEVEL: ClassVar[int] = logging.INFO

    def __init__(self, config: OtlpConfig, sinks: OtelSinks) -> None:
        #: The collector settings this pipeline exports with.
        self.config = config
        resource = IgniResource.build(service_name=config.service_name, version=__version__)
        self._meter_provider = MeterProvider(
            resource=resource, metric_readers=[sinks.metric_reader]
        )
        exporter = (
            sinks.span_exporter
            if config.capture_content
            else ContentScrubbingExporter(sinks.span_exporter)
        )
        self._tracer_provider = TracerProvider(resource=resource)
        self._tracer_provider.add_span_processor(
            RunSpanProcessor(self._meter_provider.get_meter("igni_core.observability"))
        )
        self._exporting = BatchSpanProcessor(exporter)
        self._tracer_provider.add_span_processor(self._exporting)
        self._capture_content = config.capture_content
        self._logger_provider: LoggerProvider | None = None
        self._log_handler: OtlpLogHandler | None = None
        if sinks.log_exporter is not None:
            self._logger_provider = LoggerProvider(resource=resource)
            self._logger_provider.add_log_record_processor(
                BatchLogRecordProcessor(sinks.log_exporter)
            )
            self._log_handler = OtlpLogHandler(
                self._logger_provider, capture_content=config.capture_content, level=self.LOG_LEVEL
            )

    @property
    def tracer_provider(self) -> TracerProvider:
        return self._tracer_provider

    @property
    def meter_provider(self) -> MeterProvider:
        return self._meter_provider

    def trace_config(self) -> TraceConfig:
        """OpenInference's own switches: content hidden unless it is captured."""
        if self._capture_content:
            return TraceConfig()
        return TraceConfig(
            hide_inputs=True,
            hide_outputs=True,
            hide_input_messages=True,
            hide_output_messages=True,
            hide_input_images=True,
            hide_input_text=True,
            hide_output_text=True,
            hide_embedding_vectors=True,
            hide_prompts=True,
            hide_choices=True,
            hide_llm_invocation_parameters=True,
        )

    def instrument(self) -> None:
        """Agno's runs, model calls and tool calls, and httpx's requests.

        httpx carries the trace context (``traceparent``) to igni server and,
        through it, to the inference nodes and modules, so one trace follows
        a turn across the deployment.
        """
        AgnoInstrumentor().instrument(
            tracer_provider=self._tracer_provider, config=self.trace_config()
        )
        HTTPXClientInstrumentor().instrument(tracer_provider=self._tracer_provider)
        if self._log_handler is not None:
            logging.getLogger(self.LOGGER).addHandler(self._log_handler)

    @property
    def resource(self) -> Resource:
        return self._tracer_provider.resource

    def export_spans(self, spans: list[ReadableSpan]) -> None:
        """Spans recorded elsewhere (a window's), through the same exporter and scrubbing."""
        for span in spans:
            self._exporting.on_end(span)

    def force_flush(self) -> None:
        self._tracer_provider.force_flush()
        self._meter_provider.force_flush()
        if self._logger_provider is not None:
            self._logger_provider.force_flush()

    def shutdown(self) -> None:
        """Stop instrumenting, export what is held, and close the exporters."""
        AgnoInstrumentor().uninstrument()
        HTTPXClientInstrumentor().uninstrument()
        if self._log_handler is not None:
            logging.getLogger(self.LOGGER).removeHandler(self._log_handler)
        self._tracer_provider.shutdown()
        self._meter_provider.shutdown()
        if self._logger_provider is not None:
            self._logger_provider.shutdown()


__all__ = ["OtelPipeline"]
