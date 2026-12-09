"""Closes a session's Agno database once its last write has finished.

A session opens its own Agno database (``StorageManager.create_db``). When
the pool lets the session go — evicted, closed, or igni shutting down —
that database is closed here, so a long-running server does not keep one
SQLite connection and its worker thread per session it has ever loaded.

A database is closed only when nothing can still be writing to it: no run
of the session is going, and Agno's detached saves (a cancelled run is
saved on a task of its own) and the given tasks have finished. When they
do not finish in time, the database is left open — a leak, never a lost
write. A failed close is logged; it never fails the teardown.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from typing import Any, ClassVar

from agno.run.background import _background_tasks as agno_detached_saves

logger = logging.getLogger(__name__)


class SessionDatabase:
    """Closes one session's Agno database, once, after its last write."""

    #: Seconds to wait for writes still going before leaving the database open.
    SETTLE_SECONDS: ClassVar[float] = 10.0

    def __init__(self) -> None:
        self._closed = False
        self._lock = asyncio.Lock()

    @property
    def closed(self) -> bool:
        """The database has been closed."""
        return self._closed

    async def close(
        self,
        db: Any,
        *,
        session_id: str,
        run_going: bool,
        writing: Iterable[asyncio.Task[Any]] = (),
    ) -> bool:
        """Close ``db`` unless a write may still be going; ``True`` once it is closed."""
        async with self._lock:
            if self._closed or db is None:
                return self._closed
            if run_going:
                logger.warning("session %s's database left open: a run is still going", session_id)
                return False
            if not await self._settled(list(writing)):
                logger.warning("session %s's database left open: a save is still going", session_id)
                return False
            try:
                await db.close()
            except Exception:
                logger.warning("closing session %s's database failed", session_id, exc_info=True)
                return False
            self._closed = True
            return True

    async def _settled(self, writing: list[asyncio.Task[Any]]) -> bool:
        """Wait for the given tasks and Agno's detached saves; ``False`` if some still go."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.SETTLE_SECONDS
        # Again until none is left: a task ending can start a save.
        while pending := self._pending(writing, loop):
            left = deadline - loop.time()
            if left <= 0:
                return False
            await asyncio.wait(pending, timeout=left)
        return True

    @staticmethod
    def _pending(
        writing: list[asyncio.Task[Any]], loop: asyncio.AbstractEventLoop
    ) -> list[asyncio.Task[Any]]:
        """The tasks on ``loop`` that have not finished yet."""
        tasks = [*writing, *agno_detached_saves]
        current = asyncio.current_task()
        return [t for t in tasks if not t.done() and t is not current and t.get_loop() is loop]


__all__ = ["SessionDatabase"]
