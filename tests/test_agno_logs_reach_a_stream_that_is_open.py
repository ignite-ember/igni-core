"""A record is never lost to a stream an earlier test closed.

Agno builds its loggers with a handler on the ``sys.stdout`` of the test
that first imported them, and pytest closes that stream with the test. A
later record then fails to write, and logging prints its ``--- Logging
error ---`` report into the captured output of whatever test is running — one
that asserts on exactly what it printed fails for that (shard 5, PR #179).
"""

from __future__ import annotations

import io
import logging
import sys
from pathlib import Path

import pytest

from tests.agno_logging import point_closed_streams_at_stdout

#: The handler one test leaves behind, as a test that imported Agno would.
_LEFT_BEHIND: list[logging.Handler] = []

#: The handler one test leaves behind with no stream yet.
_LEFT_WITHOUT_A_STREAM: list[logging.Handler] = []


def _closed() -> logging.StreamHandler:
    """A handler on a stream that is closed, as pytest leaves a test's capture."""
    stream = io.StringIO()
    stream.close()
    return logging.StreamHandler(stream)


def test_a_record_is_not_lost_to_a_closed_stream(capsys: pytest.CaptureFixture[str]) -> None:
    log = logging.getLogger("agno")
    handler = _closed()
    saved = list(log.handlers)
    log.handlers = [*saved, handler]
    try:
        point_closed_streams_at_stdout()
        log.warning("kept")
        captured = capsys.readouterr()
    finally:
        log.handlers = saved

    assert "--- Logging error ---" not in captured.err
    assert "kept" in captured.out


def test_a_handler_on_an_open_stream_is_left_alone() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    log = logging.getLogger("agno")
    saved = list(log.handlers)
    log.handlers = [*saved, handler]
    try:
        point_closed_streams_at_stdout()
        log.warning("mine")
    finally:
        log.handlers = saved

    assert handler.stream is stream
    assert "mine" in stream.getvalue()


def test_a_test_may_leave_a_closed_stream_behind() -> None:
    """What a test that imported Agno under capture leaves on its logger."""
    handler = _closed()
    logging.getLogger("agno").addHandler(handler)
    _LEFT_BEHIND.append(handler)


def test_the_next_test_finds_it_pointed_at_an_open_stream() -> None:
    (handler,) = _LEFT_BEHIND
    try:
        assert handler.stream is sys.stdout
    finally:
        logging.getLogger("agno").removeHandler(handler)


def test_a_test_may_leave_a_handler_that_has_no_stream_yet(tmp_path: Path) -> None:
    """A ``FileHandler`` opened with ``delay`` has no stream until its first record."""
    handler = logging.FileHandler(tmp_path / "agno.log", delay=True)
    logging.getLogger("agno").addHandler(handler)
    _LEFT_WITHOUT_A_STREAM.append(handler)


def test_the_next_test_starts_with_it_still_without_one() -> None:
    (handler,) = _LEFT_WITHOUT_A_STREAM
    try:
        assert handler.stream is None
    finally:
        logging.getLogger("agno").removeHandler(handler)
        handler.close()
