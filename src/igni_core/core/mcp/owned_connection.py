"""One MCP connection, opened and closed by a task of its own."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

logger = logging.getLogger(__name__)

#: Opens the transport's read and write streams; entered and exited by the owning task.
StreamsOpener = Callable[[], AbstractAsyncContextManager[Any]]


class OwnedConnection:
    """An MCP connection whose transport is entered and exited by one dedicated task.

    ``mcp`` 2's clients cannot be abandoned or exited from another task:
    their task groups and shielded readers outlive a dropped reference, and
    the event loop never finishes closing. Here a task enters the transport
    and the session, holds them until :meth:`aclose`, then exits both itself.
    Any task may call :meth:`aclose`. Shaped like an async context manager,
    because Agno's ``MCPTools.close`` / ``__aexit__`` exit ``_context``.
    """

    #: How long a closing connection may take before its task is cancelled.
    CLOSE_TIMEOUT = 10.0

    def __init__(
        self,
        open_streams: StreamsOpener,
        *,
        session_for: Callable[[Any, Any], Any],
        name: str,
        on_end: Callable[[], None] | None = None,
    ) -> None:
        self._open_streams = open_streams
        self._session_for = session_for
        self._name = name
        self._on_end = on_end
        self._closing = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def open(self) -> Any:
        """Start the connection; the initialised-transport session once it is up."""
        ready: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._own(ready), name=f"mcp:{self._name}")
        try:
            return await ready
        except BaseException:
            await self.aclose()
            raise

    async def _own(self, ready: asyncio.Future[Any]) -> None:
        try:
            async with contextlib.AsyncExitStack() as stack:
                streams = await stack.enter_async_context(self._open_streams())
                read, write = streams[0], streams[1]
                session = await stack.enter_async_context(self._session_for(read, write))
                if not ready.done():
                    ready.set_result(session)
                await self._closing.wait()
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(
                    exc if isinstance(exc, Exception) else ConnectionError(str(exc))
                )
            elif not isinstance(exc, asyncio.CancelledError):
                logger.debug("MCP '%s' connection ended: %s", self._name, exc)
            if isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            if self._on_end is not None:
                with contextlib.suppress(Exception):
                    self._on_end()

    async def aclose(self) -> None:
        """Close the session and the transport, from whichever task asks."""
        self._closing.set()
        task = self._task
        if task is None or task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), self.CLOSE_TIMEOUT)
        except (TimeoutError, asyncio.CancelledError):
            task.cancel()
        except Exception as exc:  # noqa: BLE001 — closing reports, never raises
            logger.debug("MCP '%s' close: %s", self._name, exc)

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()


__all__ = ["OwnedConnection", "StreamsOpener"]
