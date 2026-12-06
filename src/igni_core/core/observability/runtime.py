"""Starting and stopping igni's OpenTelemetry export, once per process.

:meth:`OtelRuntime.start` is called where a process first has its real
settings — ``BackendApp`` (the desktop and cloud backends) and the CLI's
``-m`` / pipe path. It does nothing unless
:class:`~igni_core.core.observability.target.OtlpTarget` finds a collector
igni may reach; it warns and does nothing if one is configured but the
``otel`` extra is not installed (``pip install 'igni-core[otel]'``).

The SDK modules are imported here behind ``OTEL_INSTALLED`` because they
belong to that optional extra: an install without it must still import
this module, and must still answer :meth:`OtelRuntime.note_permission`.
"""

from __future__ import annotations

import logging
import os
from typing import ClassVar

from igni_core.core.observability.target import OtlpTarget
from igni_core.otlp.endpoint import OtlpEndpoint
from igni_core.otlp.handoff import CollectorHandoff
from igni_core.protocol.schemas.telemetry import OtlpResourceSpans, TelemetryExportResult

try:
    from opentelemetry import trace as otel_trace

    from igni_core.core.observability.pipeline import OtelPipeline
    from igni_core.core.observability.run_spans import SpanAttribute
    from igni_core.core.observability.window_spans import WindowSpans
    from igni_core.otlp.sinks import OtelSinks

    OTEL_INSTALLED = True
except ImportError:  # the ``otel`` extra is not installed
    OTEL_INSTALLED = False

logger = logging.getLogger(__name__)


class OtelStart(OtlpTarget):
    """What :meth:`OtelRuntime.start` did: started, or the reason it did not."""


class OtelRuntime:
    """The process's one export pipeline, or none.

    The pipeline is held on the class because OpenTelemetry's
    instrumentations are process-wide — Agno's run functions and httpx's
    transports are patched once for the whole process — so there is one to
    hold, and :meth:`stop` must find it from wherever the process ends.
    """

    _pipeline: ClassVar[OtelPipeline | None] = None
    _window: ClassVar[WindowSpans | None] = None

    @classmethod
    def start(cls, settings: object, *, sinks: OtelSinks | None = None) -> OtelStart:
        """Export to ``settings.telemetry.otlp``'s collector, if there is one igni may reach.

        ``sinks`` replaces the OTLP exporters, for tests; the endpoint is
        checked all the same.
        """
        target = OtlpTarget.resolve(settings)
        if not target.ok or target.config is None:
            if target.reason:
                logger.warning(target.reason)
            return OtelStart(ok=False, reason=target.reason)
        if not OTEL_INSTALLED:
            reason = (
                "telemetry.otlp.endpoint is set, but OpenTelemetry is not installed; "
                "install igni-core[otel] to export traces and metrics."
            )
            logger.warning(reason)
            return OtelStart(ok=False, reason=reason)
        cls.stop()
        pipeline = OtelPipeline(target.config, sinks or OtelSinks.otlp(target.config))
        pipeline.instrument()
        cls._pipeline = pipeline
        # The decisions service this backend starts exports here too, or nowhere.
        CollectorHandoff.hand(
            OtlpEndpoint(
                endpoint=target.config.endpoint,
                protocol=target.config.protocol,
                headers=dict(target.config.headers),
                capture_content=target.config.capture_content,
                transport=OtlpEndpoint.transport_of(os.environ),
            )
        )
        logger.info(
            "Exporting OpenTelemetry traces, metrics and logs to %s (%s)%s.",
            target.config.endpoint,
            target.config.protocol,
            ", with content" if target.config.capture_content else "",
        )
        return OtelStart(ok=True, config=target.config)

    @classmethod
    def follow(cls, settings: object, *, sinks: OtelSinks | None = None) -> OtelStart | None:
        """Export as ``settings`` say now, when that differs from what this process does.

        The organisation's group pack can land after the backend started (a
        cloud VM's always does: its token comes with its person), so the
        collector it names is applied when it lands, not only at start. None
        when nothing changed.
        """
        target = OtlpTarget.resolve(settings)
        wanted = target.config if target.ok else None
        running = cls._pipeline.config if cls._pipeline is not None else None
        if wanted == running:
            return None
        if wanted is None:
            cls.stop()
            logger.info(
                "OpenTelemetry export stopped: the organisation's settings name no collector now."
            )
            return OtelStart(ok=False, reason=target.reason)
        return cls.start(settings, sinks=sinks)

    @classmethod
    def current(cls) -> OtelPipeline | None:
        return cls._pipeline

    @classmethod
    def flush(cls) -> None:
        if cls._pipeline is not None:
            cls._pipeline.force_flush()

    @classmethod
    def stop(cls) -> None:
        """Export what is held and stop instrumenting. Safe to call when not started."""
        pipeline, cls._pipeline, cls._window = cls._pipeline, None, None
        CollectorHandoff.hand(None)
        if pipeline is not None:
            pipeline.shutdown()

    @classmethod
    def export_window(cls, batch: list[OtlpResourceSpans]) -> TelemetryExportResult:
        """A window's spans, exported through this process's pipeline; dropped while it has none."""
        count = sum(len(scope.spans) for spans in batch for scope in spans.scopeSpans)
        pipeline = cls._pipeline
        if pipeline is None or not OTEL_INSTALLED:
            return TelemetryExportResult(exporting=False, dropped=count)
        if cls._window is None:
            cls._window = WindowSpans()
        if count > WindowSpans.MAX_SPANS or not cls._window.admit(count):
            logger.debug("dropped a window's %d spans: over the batch or the minute's limit", count)
            return TelemetryExportResult(exporting=True, dropped=count)
        pipeline.export_spans(WindowSpans.read(batch, pipeline.resource))
        return TelemetryExportResult(exporting=True, accepted=count)

    @classmethod
    def note_refused(cls, tool_name: str) -> None:
        """A tool call a person refused in the approval dialog: it never runs, so it is a span of its own.

        The instrumentation makes a tool's span only when the tool runs, so
        without this a refusal was in no trace and ``igni.tool.calls`` never
        counted it ``denied``. Does nothing when nothing is exported.
        """
        if cls._pipeline is None or not OTEL_INSTALLED:
            return
        tracer = cls._pipeline.tracer_provider.get_tracer("igni_core.observability")
        attributes = {
            SpanAttribute.KIND: "TOOL",
            SpanAttribute.TOOL_NAME: tool_name,
            SpanAttribute.PERMISSION: "deny",
        }
        with tracer.start_as_current_span(tool_name or "tool", attributes=attributes):
            pass

    @classmethod
    def note_permission(cls, decision: str) -> None:
        """Record the permission pipeline's decision on the tool call's span.

        Called from inside the tool call (``core/hooks/tool_hook.py``), where
        the instrumentation's ``TOOL`` span is the current one. Does nothing
        when nothing is exported.
        """
        if cls._pipeline is None or not OTEL_INSTALLED:
            return
        span = otel_trace.get_current_span()
        if span.is_recording():
            span.set_attribute(SpanAttribute.PERMISSION, decision)


__all__ = ["OTEL_INSTALLED", "OtelRuntime", "OtelStart"]
