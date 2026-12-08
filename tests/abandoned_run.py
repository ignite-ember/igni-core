"""Ends the run a test's dead backend left going, before the test's loop closes.

A test that abandons a backend mid-run, as a kill would, leaves that run
going. Cancelling it is not enough: the cancelled run's last query can
still be on its aiosqlite worker, and Agno saves the cancelled run in a
task of its own. Closed under either, the loop is gone when the worker
answers, and the worker thread dies.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any


class AbandonedRun:
    """The run a dead backend left going, and the database it writes to."""

    #: Seconds to wait for what the run left going; a stuck tool never ends.
    SETTLE_SECONDS = 5.0

    @staticmethod
    async def end(running: asyncio.Task, db: Any) -> None:
        """Cancel the run, let what it left finish, then close its database."""
        running.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await running
        loop = asyncio.get_running_loop()
        deadline = loop.time() + AbandonedRun.SETTLE_SECONDS
        # Again until none is left: a task ending can start another (Agno's save).
        while pending := [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]:
            if loop.time() >= deadline:
                break
            await asyncio.wait(pending, timeout=deadline - loop.time())
        await db.close()


__all__ = ["AbandonedRun"]
