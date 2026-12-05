"""A window's spans, read from OTLP/JSON into spans igni's exporter takes, scrubbed and bounded.

The window (the igni app) times what a person waits for and hands the
spans to igni (``telemetry_export``), which exports them with its own
pipeline: the window holds no collector address and no credential. Every
span is the window's own — under its resource's ``service.name``, with
igni's deployment environment — and is cut down before it is exported:
string values redacted (:class:`~igni_core.otlp.text_redactor.TextRedactor`)
and capped, then, unless ``capture_content``, kept to the attributes igni's
own spans may keep (:class:`~igni_core.core.observability.content.SpanContentPolicy`).
"""

from __future__ import annotations

import time
from collections import deque
from typing import ClassVar

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.util.instrumentation import InstrumentationScope
from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags
from opentelemetry.util.types import AttributeValue

from igni_core.otlp.text_redactor import TextRedactor
from igni_core.protocol.schemas.telemetry import OtlpKeyValue, OtlpResourceSpans, OtlpSpan


class WindowSpans:
    """Turns one ``telemetry_export`` batch into spans, and bounds how often batches come."""

    #: Spans one batch may carry; the window sends 64 at a time.
    MAX_SPANS: ClassVar[int] = 512
    #: Spans a minute, from every window together; past it a batch is dropped.
    MAX_SPANS_PER_MINUTE: ClassVar[int] = 3000
    #: Characters an attribute's string value keeps.
    MAX_VALUE: ClassVar[int] = 256
    #: The resource attributes a window's spans keep from what it sent.
    RESOURCE_KEYS: ClassVar[frozenset[str]] = frozenset(
        {"service.name", "service.version", "igni.app.host"}
    )
    #: Who the spans are from when the window does not say.
    DEFAULT_SERVICE: ClassVar[str] = "igni-app"

    def __init__(self) -> None:
        self._recent: deque[tuple[float, int]] = deque()

    def admit(self, count: int, now: float | None = None) -> bool:
        """Whether ``count`` more spans fit this minute's allowance; counted when they do."""
        now = time.monotonic() if now is None else now
        while self._recent and now - self._recent[0][0] > 60.0:
            self._recent.popleft()
        if sum(n for _, n in self._recent) + count > self.MAX_SPANS_PER_MINUTE:
            return False
        self._recent.append((now, count))
        return True

    @classmethod
    def read(cls, batch: list[OtlpResourceSpans], base: Resource) -> list[ReadableSpan]:
        """The batch's spans, each under the window's resource on top of igni's own."""
        spans: list[ReadableSpan] = []
        for resource_spans in batch:
            resource = base.merge(Resource(cls._resource(resource_spans.resource.attributes)))
            for scope_spans in resource_spans.scopeSpans:
                scope = InstrumentationScope(scope_spans.scope.name or cls.DEFAULT_SERVICE)
                spans += [cls._span(span, resource, scope) for span in scope_spans.spans]
        return spans

    @classmethod
    def _resource(cls, attributes: list[OtlpKeyValue]) -> dict[str, AttributeValue]:
        given = {k: v for k, v in cls._attributes(attributes).items() if k in cls.RESOURCE_KEYS}
        given.setdefault("service.name", cls.DEFAULT_SERVICE)
        return given

    @classmethod
    def _span(cls, span: OtlpSpan, resource: Resource, scope: InstrumentationScope) -> ReadableSpan:
        context = SpanContext(
            int(span.traceId, 16), int(span.spanId, 16), False, TraceFlags(TraceFlags.SAMPLED)
        )
        parent = (
            SpanContext(
                int(span.traceId, 16),
                int(span.parentSpanId, 16),
                True,
                TraceFlags(TraceFlags.SAMPLED),
            )
            if span.parentSpanId
            else None
        )
        start = int(span.startTimeUnixNano)
        return ReadableSpan(
            name=TextRedactor.redact(span.name)[:128],
            context=context,
            parent=parent,
            resource=resource,
            attributes=cls._attributes(span.attributes),
            events=[
                Event(
                    name=TextRedactor.redact(event.name)[:128],
                    attributes=cls._attributes(event.attributes),
                    timestamp=int(event.timeUnixNano),
                )
                for event in span.events
            ],
            kind=SpanKind(max(span.kind, 1) - 1),
            status=Status(StatusCode(span.status.code)),
            start_time=start,
            end_time=max(int(span.endTimeUnixNano), start),
            instrumentation_scope=scope,
        )

    @classmethod
    def _attributes(cls, attributes: list[OtlpKeyValue]) -> dict[str, AttributeValue]:
        kept: dict[str, AttributeValue] = {}
        for attribute in attributes:
            value = attribute.value
            if value.stringValue is not None:
                kept[attribute.key] = TextRedactor.redact(value.stringValue)[: cls.MAX_VALUE]
            elif value.boolValue is not None:
                kept[attribute.key] = value.boolValue
            elif value.intValue is not None:
                try:
                    kept[attribute.key] = int(value.intValue)
                except ValueError:
                    continue
            elif value.doubleValue is not None:
                kept[attribute.key] = value.doubleValue
        return kept


__all__ = ["WindowSpans"]
