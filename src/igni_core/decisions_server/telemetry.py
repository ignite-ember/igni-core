"""OpenTelemetry for the decisions service, to the operator's collector and nowhere else.

Off unless ``OTEL_EXPORTER_OTLP_ENDPOINT`` names a collector; there is no
default. A desktop backend that starts the service hands it its own
collector, or none (:meth:`~igni_core.core.observability.runtime.OtelRuntime.child_environment`).
With one, each ``/v1/predict`` and ``/v1/decide`` call is a server span that
continues the caller's ``traceparent`` — igni → igni server → Laya is one
trace — and is counted and timed (:class:`DecisionsMeters`); the service's
log records go with them, redacted. Never exported: the contexts and
questions asked, and Laya's answers.

The SDK is the ``otel`` extra's, so it is imported behind ``OTEL_INSTALLED``:
the service runs without it, and says why it exports nothing.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from typing import ClassVar

from igni_core import __version__
from igni_core.decisions_server.call_record import CallRecord
from igni_core.otlp.endpoint import OtlpEndpoint

try:
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    from igni_core.decisions_server.decisions_meters import DecisionsMeters
    from igni_core.decisions_server.traced_call import TracedCall
    from igni_core.otlp.log_handler import OtlpLogHandler
    from igni_core.otlp.resource import IgniResource
    from igni_core.otlp.sinks import OtelSinks

    OTEL_INSTALLED = True
except ImportError:  # the ``otel`` extra is not installed
    OTEL_INSTALLED = False

logger = logging.getLogger(__name__)


class DecisionsTelemetry:
    """The service's providers and instruments, built only for a collector."""

    SERVICE_NAME: ClassVar[str] = "igni-decisions"
    #: The logger whose records are exported: every module of the service.
    LOGGER: ClassVar[str] = "igni_core"
    #: How long the last export may take before the process ends.
    FLUSH_MS: ClassVar[int] = 2000

    def __init__(self, config: OtlpEndpoint, sinks: OtelSinks, loaded: Callable[[], bool]) -> None:
        resource = IgniResource.build(service_name=config.service_name, version=__version__)
        self._tracer_provider = TracerProvider(resource=resource)
        self._tracer_provider.add_span_processor(BatchSpanProcessor(sinks.span_exporter))
        self._meter_provider = MeterProvider(
            resource=resource, metric_readers=[sinks.metric_reader]
        )
        self._meters = DecisionsMeters(self._meter_provider.get_meter("igni.decisions"), loaded)
        self._tracer = self._tracer_provider.get_tracer("igni.decisions")
        self._logger_provider: LoggerProvider | None = None
        self._log_handler: OtlpLogHandler | None = None
        if sinks.log_exporter is not None:
            self._logger_provider = LoggerProvider(resource=resource)
            self._logger_provider.add_log_record_processor(
                BatchLogRecordProcessor(sinks.log_exporter)
            )
            self._log_handler = OtlpLogHandler(
                self._logger_provider, capture_content=config.capture_content
            )
            logging.getLogger(self.LOGGER).addHandler(self._log_handler)

    @classmethod
    def from_environment(
        cls, loaded: Callable[[], bool], *, sinks: OtelSinks | None = None
    ) -> DecisionsTelemetry | None:
        """Telemetry for the collector the ``OTEL_*`` variables name; None without one.

        ``sinks`` replaces the OTLP exporters, for tests.
        """
        config = OtlpEndpoint.from_environ(os.environ, service_name=cls.SERVICE_NAME)
        if not config.enabled:
            return None
        if not config.is_url:
            logger.warning(
                "OTEL_EXPORTER_OTLP_ENDPOINT %r is not an http:// or https:// URL; "
                "the decisions service exports nothing.",
                config.endpoint,
            )
            return None
        if not OTEL_INSTALLED:
            logger.warning(
                "OTEL_EXPORTER_OTLP_ENDPOINT is set, but OpenTelemetry is not installed; "
                "install igni-core[decisions,otel] for the decisions service to export."
            )
            return None
        return cls(config, sinks or OtelSinks.otlp(config), loaded)

    def call(self, route: str, headers: Mapping[str, str]) -> CallRecord:
        return TracedCall(self._tracer, self._meters, route, headers)

    def flush(self) -> None:
        """Export what is held, within :attr:`FLUSH_MS` each: the process ends right after."""
        self._tracer_provider.force_flush(self.FLUSH_MS)
        self._meter_provider.force_flush(self.FLUSH_MS)
        if self._logger_provider is not None:
            self._logger_provider.force_flush(self.FLUSH_MS)

    def shutdown(self) -> None:
        if self._log_handler is not None:
            logging.getLogger(self.LOGGER).removeHandler(self._log_handler)
        self._tracer_provider.shutdown()
        self._meter_provider.shutdown()
        if self._logger_provider is not None:
            self._logger_provider.shutdown()


__all__ = ["OTEL_INSTALLED", "DecisionsTelemetry"]
