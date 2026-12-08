"""Fails the test during which an aiosqlite connection was collected open."""

from __future__ import annotations

import warnings
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

#: What aiosqlite warns when a connection is collected while still open.
LEAK_WARNING = "was deleted before being closed"


class LeakedConnections:
    """Fails the test during which an aiosqlite connection was collected open."""

    @staticmethod
    @contextmanager
    def failing() -> Iterator[None]:
        """Watch the warnings inside; fail on a leak, pass every other warning on."""
        with warnings.catch_warnings(record=True) as caught:
            yield
        leaks = [str(w.message) for w in caught if LeakedConnections._is_leak(w)]
        for w in caught:
            if not LeakedConnections._is_leak(w):
                warnings.warn_explicit(w.message, w.category, w.filename, w.lineno, source=w.source)
        if leaks:
            pytest.fail(
                "aiosqlite connections collected without being closed:\n" + "\n".join(leaks)
            )

    @staticmethod
    def _is_leak(warning: warnings.WarningMessage) -> bool:
        return issubclass(warning.category, ResourceWarning) and LEAK_WARNING in str(
            warning.message
        )


__all__ = ["LEAK_WARNING", "LeakedConnections"]
