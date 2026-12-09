"""Keeps Agno's own loggers writing to a stream that is still open.

Agno builds its loggers with a handler bound to the ``sys.stdout`` of the
moment they were first imported, and ``AgnoLogs`` binds one to the
``sys.stderr`` of the run it is called in — a test's own stream when a test
is what imported or called them. pytest closes that stream with the test, so
every later record fails to write and logging prints its ``--- Logging
error ---`` report into whatever ``sys.stderr`` is current: a later test that
asserts on its captured output fails for something that is not its own. A
handler with no stream yet (a ``FileHandler`` opened with ``delay``) is left
as it is: there is nothing closed to point elsewhere.
"""

from __future__ import annotations

import logging
import sys

from igni_core.cli.logging import AgnoLogs


def point_closed_streams_at_stdout() -> None:
    """Give every Agno handler whose stream is closed the ``sys.stdout`` of now."""
    for name in AgnoLogs.LOGGERS:
        for handler in logging.getLogger(name).handlers:
            stream = getattr(handler, "stream", None)
            if stream is not None and getattr(stream, "closed", False):
                handler.stream = sys.stdout


__all__ = ["point_closed_streams_at_stdout"]
