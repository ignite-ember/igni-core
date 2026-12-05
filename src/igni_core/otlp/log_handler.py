"""Bridges igni's log records to an OpenTelemetry logger provider, scrubbed."""

from __future__ import annotations

import logging
import threading
import traceback
from typing import ClassVar

from opentelemetry._logs import LogRecord, SeverityNumber
from opentelemetry.context import get_current
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.util.types import AttributeValue

from igni_core.otlp.text_redactor import TextRedactor


class OtlpLogHandler(logging.Handler):
    """Each record as an OTLP log record: redacted body, named attributes, the current trace's ids.

    An exception keeps its type; its message and traceback, which quote
    whatever failed, are exported only with ``capture_content``.
    """

    #: The SDK's own loggers: a failed export must not log itself into the next one.
    SKIPPED: ClassVar[tuple[str, ...]] = ("opentelemetry",)
    _SEVERITY: ClassVar[tuple[tuple[int, SeverityNumber], ...]] = (
        (logging.CRITICAL, SeverityNumber.FATAL),
        (logging.ERROR, SeverityNumber.ERROR),
        (logging.WARNING, SeverityNumber.WARN),
        (logging.INFO, SeverityNumber.INFO),
        (logging.DEBUG, SeverityNumber.DEBUG),
    )
    _TEXT: ClassVar[dict[str, str]] = {"WARNING": "WARN", "CRITICAL": "FATAL"}

    def __init__(
        self, provider: LoggerProvider, *, capture_content: bool, level: int = logging.NOTSET
    ) -> None:
        super().__init__(level=level)
        self._provider = provider
        self._capture_content = capture_content
        self._emitting = threading.local()

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(self.SKIPPED) or getattr(self._emitting, "on", False):
            return
        self._emitting.on = True
        try:
            self._provider.get_logger(record.name).emit(self.translate(record))
        except Exception:  # noqa: BLE001 — logging must never raise into the caller
            self.handleError(record)
        finally:
            self._emitting.on = False

    def translate(self, record: logging.LogRecord) -> LogRecord:
        """The OTLP record: the message redacted, and no attribute but the ones named here."""
        return LogRecord(
            timestamp=int(record.created * 1e9),
            context=get_current(),
            severity_text=self._TEXT.get(record.levelname, record.levelname),
            severity_number=self._severity(record.levelno),
            body=TextRedactor.redact(record.getMessage()),
            attributes=self.attributes(record),
        )

    def attributes(self, record: logging.LogRecord) -> dict[str, AttributeValue]:
        """Where the line was written, and an exception's type (its text only with content)."""
        attributes: dict[str, AttributeValue] = {
            "code.function.name": record.funcName,
            "code.line.number": record.lineno,
            "code.file.path": record.pathname,
        }
        if record.exc_info and record.exc_info[0] is not None:
            kind, value, _ = record.exc_info
            attributes["exception.type"] = kind.__name__
            if self._capture_content:
                attributes["exception.message"] = TextRedactor.redact(str(value))
                attributes["exception.stacktrace"] = TextRedactor.redact(
                    "".join(traceback.format_exception(*record.exc_info))
                )
        return attributes

    @classmethod
    def _severity(cls, level: int) -> SeverityNumber:
        for threshold, severity in cls._SEVERITY:
            if level >= threshold:
                return severity
        return SeverityNumber.TRACE


__all__ = ["OtlpLogHandler"]
