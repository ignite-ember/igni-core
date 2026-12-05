"""A window's spans, as OTLP/JSON: the subset of ``ExportTraceServiceRequest`` igni takes.

Written the way the OTLP specification's JSON encoding writes it — lower
camel keys, hex ids, nanosecond times as decimal strings, enums as numbers
— so the field names here are the wire's own. Bounded at every level: a
window hands over a batch of its own timings, never a stream of anything
else (``telemetry_export``).
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class OtlpAnyValue(BaseModel):
    """One attribute value: a string, a flag, an integer (as a decimal string) or a number."""

    model_config = ConfigDict(extra="ignore")

    stringValue: str | None = Field(default=None, max_length=4096, description="A string value.")
    boolValue: bool | None = Field(default=None, description="A flag.")
    intValue: str | int | None = Field(default=None, description="An integer, as a decimal string.")
    doubleValue: float | None = Field(default=None, description="A number.")


class OtlpKeyValue(BaseModel):
    """One attribute."""

    model_config = ConfigDict(extra="ignore")

    key: str = Field(max_length=128, description="The attribute's name.")
    value: OtlpAnyValue = Field(default_factory=OtlpAnyValue, description="Its value.")


class OtlpEvent(BaseModel):
    """Something that happened during a span."""

    model_config = ConfigDict(extra="ignore")

    timeUnixNano: str | int = Field(
        default="0", description="When, in nanoseconds since the epoch."
    )
    name: str = Field(max_length=256, description="What happened.")
    attributes: list[OtlpKeyValue] = Field(
        default_factory=list, max_length=64, description="The event's attributes."
    )


class OtlpStatus(BaseModel):
    """How a span ended: 0 unset, 1 ok, 2 error. Its message is never read."""

    model_config = ConfigDict(extra="ignore")

    code: int = Field(default=0, ge=0, le=2, description="0 unset, 1 ok, 2 error.")


class OtlpSpan(BaseModel):
    """One span of the window's."""

    model_config = ConfigDict(extra="ignore")

    traceId: str = Field(pattern=r"^[0-9a-f]{32}$", description="The trace, 32 hex digits.")
    spanId: str = Field(pattern=r"^[0-9a-f]{16}$", description="The span, 16 hex digits.")
    parentSpanId: str = Field(
        default="", pattern=r"^([0-9a-f]{16})?$", description="Its parent span; empty for a root."
    )
    name: str = Field(max_length=256, description="What the span times.")
    kind: int = Field(default=1, ge=0, le=5, description="1 internal, 2 server, 3 client.")
    startTimeUnixNano: str | int = Field(description="When it started, in nanoseconds.")
    endTimeUnixNano: str | int = Field(description="When it ended, in nanoseconds.")
    attributes: list[OtlpKeyValue] = Field(
        default_factory=list, max_length=128, description="The span's attributes."
    )
    events: list[OtlpEvent] = Field(
        default_factory=list, max_length=64, description="What happened during it."
    )
    status: OtlpStatus = Field(default_factory=OtlpStatus, description="How it ended.")


class OtlpScope(BaseModel):
    """The instrumentation scope the spans were recorded under."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(default="", max_length=128, description="The scope's name.")


class OtlpScopeSpans(BaseModel):
    """The spans of one instrumentation scope."""

    model_config = ConfigDict(extra="ignore")

    scope: OtlpScope = Field(default_factory=OtlpScope, description="The scope.")
    spans: list[OtlpSpan] = Field(default_factory=list, max_length=512, description="Its spans.")


class OtlpResource(BaseModel):
    """What recorded the spans: the window's ``service.name`` and its host."""

    model_config = ConfigDict(extra="ignore")

    attributes: list[OtlpKeyValue] = Field(
        default_factory=list, max_length=32, description="The resource's attributes."
    )


class OtlpResourceSpans(BaseModel):
    """The spans of one resource."""

    model_config = ConfigDict(extra="ignore")

    resource: OtlpResource = Field(default_factory=OtlpResource, description="What recorded them.")
    scopeSpans: list[OtlpScopeSpans] = Field(
        default_factory=list, max_length=8, description="The spans, by scope."
    )


class TelemetryExportResult(BaseModel):
    """What igni did with a batch of the window's spans."""

    exporting: bool = Field(
        description="Whether igni exports to the organisation's collector; false drops every span."
    )
    accepted: int = Field(default=0, description="Spans handed to igni's exporter.")
    dropped: int = Field(
        default=0,
        description="Spans not exported: telemetry is off, the batch was over its limits, or "
        "the window sent too many too fast.",
    )


__all__ = [
    "OtlpAnyValue",
    "OtlpEvent",
    "OtlpKeyValue",
    "OtlpResource",
    "OtlpResourceSpans",
    "OtlpScope",
    "OtlpScopeSpans",
    "OtlpSpan",
    "OtlpStatus",
    "TelemetryExportResult",
]
