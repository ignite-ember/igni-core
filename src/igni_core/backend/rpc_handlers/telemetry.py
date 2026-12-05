"""The window's own spans, exported through igni to the organisation's collector."""

from __future__ import annotations

from pydantic import Field

from igni_core.backend.rpc_binding import RpcArgs, rpc
from igni_core.backend.rpc_handlers.base import RpcHandler
from igni_core.core.observability import OtelRuntime
from igni_core.protocol.rpc import RpcMethod, RpcScope
from igni_core.protocol.schemas.telemetry import OtlpResourceSpans, TelemetryExportResult


class TelemetryExportArgs(RpcArgs):
    """An OTLP/JSON ``ExportTraceServiceRequest``: the window's spans, by resource and scope."""

    resourceSpans: list[OtlpResourceSpans] = Field(  # noqa: N815 — OTLP's own key
        default_factory=list,
        max_length=8,
        description="The spans, as OTLP's JSON encoding writes them.",
    )


class TelemetryRpcHandler(RpcHandler):
    """Takes the window's spans for the organisation's collector."""

    @rpc(RpcMethod.TELEMETRY_EXPORT, args=TelemetryExportArgs, scope=RpcScope.IGNI)
    def telemetry_export(self, args: TelemetryExportArgs) -> TelemetryExportResult:
        """Export a batch of the window's spans through igni's own pipeline.

        Takes an OTLP/JSON ``ExportTraceServiceRequest`` (``resourceSpans``).
        The window sends one only while ``status_update.telemetry.enabled``
        says the organisation collects telemetry; igni exports the spans with
        its own exporter and the collector's credentials, so the window never
        reaches the collector. Each span keeps its names, ids, timings and
        outcome: string values are redacted and cut, and without
        ``capture_content`` only the attributes igni's own spans keep are
        exported. Returns ``exporting`` (false drops everything), and how
        many spans were ``accepted`` and ``dropped`` — a batch over 512
        spans, or past 3000 spans a minute, is dropped whole.
        """
        return OtelRuntime.export_window(args.resourceSpans)


__all__ = ["TelemetryExportArgs", "TelemetryRpcHandler"]
