"""A test's event loop does not close while an aiosqlite worker still owes it an answer.

A task cancelled while its query is on an aiosqlite worker ends at once,
but the worker goes on with the query, and with SQLite's busy timeout
that can take seconds. pytest-asyncio closes a test's loop right after
cancelling what is left, and finalizing a cut run's generators can start
more (Agno's save). The worker then answers a closed loop and its thread
dies, failing whichever test is running by then.
"""

from __future__ import annotations

import asyncio
import threading
from time import perf_counter

from aiosqlite.core import _connection_worker_thread


class SqliteWorkers:
    """Every live aiosqlite worker thread in the process."""

    #: Seconds to wait; SQLite's busy timeout alone is 5.
    SETTLE_SECONDS = 10.0

    @staticmethod
    def settled_loop() -> asyncio.AbstractEventLoop:
        """A new event loop that settles before it closes."""
        loop = asyncio.new_event_loop()
        close = loop.close

        def settle_then_close() -> None:
            if not loop.is_closed() and not loop.is_running():
                loop.run_until_complete(SqliteWorkers.settle())
            close()

        loop.close = settle_then_close  # type: ignore[method-assign]
        return loop

    @staticmethod
    async def settle() -> None:
        """Cancel every other task, wait for it, then for each worker to answer."""
        # Not the loop's clock: a test may have stopped ``time.monotonic``,
        # and the loop's timers with it, so this polls instead of sleeping.
        deadline = perf_counter() + SqliteWorkers.SETTLE_SECONDS
        # Again until none is left: a task ending can start another.
        while pending := [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]:
            if perf_counter() >= deadline:
                break
            for task in pending:
                task.cancel()
            while not all(t.done() for t in pending) and perf_counter() < deadline:
                await asyncio.sleep(0)
        await SqliteWorkers.answered(deadline)

    @staticmethod
    async def answered(deadline: float) -> None:
        """Return once each worker has run all it was given before this call."""
        marks: list[tuple[threading.Thread, threading.Event]] = []
        for thread in threading.enumerate():
            if getattr(thread, "_target", None) is not _connection_worker_thread:
                continue
            reached = threading.Event()
            # Behind everything queued; it answers no loop, so it cannot outlive one.
            thread._args[0].put_nowait((None, reached.set))  # type: ignore[attr-defined]
            marks.append((thread, reached))
        # A worker told to stop ends before it reaches the mark.
        while any(t.is_alive() and not r.is_set() for t, r in marks):
            if perf_counter() >= deadline:
                return
            await asyncio.sleep(0)


__all__ = ["SqliteWorkers"]
