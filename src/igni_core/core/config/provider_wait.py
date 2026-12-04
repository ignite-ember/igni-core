"""A model-call retry waits as long as the provider asked.

Agno retries a failed model call after ``delay_between_retries`` (one
second), whatever the provider said. A rate-limited provider usually says
how long to wait, in a ``Retry-After`` header or in its message ("Please
wait 60 seconds before retrying"); three retries one second apart then all
fail, and the agent's run with them. :class:`ProviderWaitRetries` reads that
wait and sleeps it, up to :attr:`ProviderWait.CAP_SECONDS`.

The header is only on the provider SDK's own exception, which Agno chains
as the ``__cause__`` of its error and then drops when it re-classifies the
error, so the wait is read where the call fails and kept in a context
variable until Agno asks for the delay: two calls failing at once on one
shared model keep their own.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterator
from contextvars import ContextVar
from typing import Any, ClassVar

from agno.exceptions import ModelProviderError


class ProviderWait:
    """The wait the last failed call of this context was asked for."""

    #: The longest wait honoured: a provider asking for more fails the call sooner.
    CAP_SECONDS: ClassVar[float] = 120.0

    _asked: ClassVar[ContextVar[float | None]] = ContextVar("igni_provider_wait", default=None)

    _IN_MESSAGE: ClassVar[re.Pattern[str]] = re.compile(
        r"(?:wait|retry after|try again in)\s+(\d+(?:\.\d+)?)\s*"
        r"(ms|milliseconds?|s|secs?|seconds?)?\b",
        re.IGNORECASE,
    )

    @classmethod
    def note(cls, error: BaseException) -> None:
        """Keep the wait ``error`` or its causes ask for, when one does."""
        seconds = cls._from_chain(error)
        if seconds is not None:
            cls._asked.set(min(seconds, cls.CAP_SECONDS))

    @classmethod
    def take(cls) -> float | None:
        """The kept wait, forgotten once read."""
        seconds = cls._asked.get()
        cls._asked.set(None)
        return seconds

    @classmethod
    def _from_chain(cls, error: BaseException) -> float | None:
        cause: BaseException | None = error
        seen: set[int] = set()
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            seconds = cls._from_headers(cause)
            if seconds is None:
                seconds = cls._from_message(str(getattr(cause, "message", "") or cause))
            if seconds is not None:
                return seconds
            cause = cause.__cause__
        return None

    @staticmethod
    def _from_headers(error: BaseException) -> float | None:
        headers = getattr(getattr(error, "response", None), "headers", None)
        if headers is None:
            return None
        for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
            raw = headers.get(name)
            if raw is None:
                continue
            try:
                return max(float(raw) * scale, 0.0)
            except (TypeError, ValueError):
                continue
        return None

    @classmethod
    def _from_message(cls, message: str) -> float | None:
        found = cls._IN_MESSAGE.search(message)
        if found is None:
            return None
        seconds = float(found.group(1))
        unit = (found.group(2) or "s").lower()
        return seconds / 1000 if unit.startswith("m") else seconds


class ProviderWaitRetries:
    """Agno's model-call retry, waiting as long as the provider asked."""

    def _is_retryable_error(self, error: ModelProviderError) -> bool:
        retryable: bool = super()._is_retryable_error(error)  # type: ignore[misc]
        if not retryable:
            ProviderWait.take()
        return retryable

    def _get_retry_delay(self, attempt: int) -> float:
        default: float = super()._get_retry_delay(attempt)  # type: ignore[misc]
        asked = ProviderWait.take()
        return max(default, asked) if asked is not None else default

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return super().invoke(*args, **kwargs)  # type: ignore[misc]
        except ModelProviderError as exc:
            ProviderWait.note(exc)
            raise

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return await super().ainvoke(*args, **kwargs)  # type: ignore[misc]
        except ModelProviderError as exc:
            ProviderWait.note(exc)
            raise

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Iterator[Any]:
        try:
            yield from super().invoke_stream(*args, **kwargs)  # type: ignore[misc]
        except ModelProviderError as exc:
            ProviderWait.note(exc)
            raise

    async def ainvoke_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        try:
            async for chunk in super().ainvoke_stream(*args, **kwargs):  # type: ignore[misc]
                yield chunk
        except ModelProviderError as exc:
            ProviderWait.note(exc)
            raise


__all__ = ["ProviderWait", "ProviderWaitRetries"]
