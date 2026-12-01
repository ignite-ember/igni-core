"""The SQLite connection igni opens, whose close cannot wait for ever.

aiosqlite runs every connection on a worker thread and answers the event
loop through a future. Closing waits for the worker to acknowledge the
stop. A worker that already stopped, or one that died because its event
loop closed under it, never answers — and the wait then holds the event
loop open for ever: the test run that stops at the same place every time
and the backend whose shutdown never comes back are both this. The
connection here gives up on a worker that does not answer, so a close
always ends.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import Any

import aiosqlite

logger = logging.getLogger(__name__)


class SqliteConnection(aiosqlite.Connection):
    """An aiosqlite connection whose close is bounded in time."""

    #: Seconds a close waits for the worker before it gives up on it.
    CLOSE_TIMEOUT_SECONDS = 5.0

    async def close(self) -> None:
        """Close the connection, giving up on a worker that will not answer."""
        if self._connection is None:
            return
        try:
            await asyncio.wait_for(
                self._execute(self._conn.close), timeout=self.CLOSE_TIMEOUT_SECONDS
            )
        except TimeoutError:
            logger.warning("A SQLite worker did not close in time; the connection is let go of.")
        except ValueError:
            logger.debug("The SQLite connection was already closed.")
        finally:
            self._connection = None
            future = self.stop()
            if future is not None:
                try:
                    await asyncio.wait_for(future, timeout=self.CLOSE_TIMEOUT_SECONDS)
                except TimeoutError:
                    logger.warning("A SQLite worker did not stop in time; its thread is left.")

    @classmethod
    def creator(cls, database: Any, **kwargs: Any) -> SqliteConnection:
        """The connection SQLAlchemy's aiosqlite dialect asks for.

        The dialect calls this with the file and the driver's own options
        and awaits what comes back. The thread is a daemon, as the one
        aiosqlite starts for itself.
        """
        location = database.decode("utf-8") if isinstance(database, bytes) else str(database)

        def connector() -> sqlite3.Connection:
            return sqlite3.connect(location, **kwargs)

        connection = cls(connector, iter_chunk_size=64)
        connection._thread.daemon = True
        return connection


__all__ = ["SqliteConnection"]
