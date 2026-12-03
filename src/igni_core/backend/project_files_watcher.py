"""Tell the windows when the project's file list changes, whoever changed it."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable

from igni_core.core.activity import background
from igni_core.core.utils.file_index import FileIndex

logger = logging.getLogger(__name__)


class ProjectFilesWatcher:
    """Look at the folders a :class:`FileIndex` shows, and re-list on a change.

    A look is a ``stat`` per listed folder, made only while a window is
    connected; git or the walk runs again only when a folder moved, so a
    burst of writes costs one listing per tick. A project whose look is slow
    is looked at less often.
    """

    INTERVAL_SECONDS: float = 1.0
    IDLE_INTERVAL_SECONDS: float = 5.0
    #: A look may take at most this share of the time between looks.
    LOOK_SHARE: float = 0.1

    def __init__(
        self,
        *,
        index: FileIndex,
        on_change: Callable[[], None],
        watched: Callable[[], bool],
        interval_seconds: float | None = None,
    ) -> None:
        self._index = index
        self._on_change = on_change
        self._watched = watched
        self._interval = interval_seconds if interval_seconds is not None else self.INTERVAL_SECONDS
        self._task: asyncio.Task | None = None
        self._look_seconds = 0.0

    @property
    def running(self) -> bool:
        """Whether the look loop is live."""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Begin looking; a no-op while already looking."""
        if self.running:
            return
        self._task = background.daemon(self._loop(), name="project-files-watch")

    async def stop(self) -> None:
        """Stop looking and wait for the loop to end."""
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task
        self._task = None

    async def poll_once(self) -> bool:
        """One look; whether the windows were told the list changed."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        changed = await self._index.refresh_if_stale()
        self._look_seconds = loop.time() - started
        if changed:
            self._on_change()
        return changed

    def _next_sleep(self) -> float:
        if not self._watched():
            return self.IDLE_INTERVAL_SECONDS
        return max(self._interval, self._look_seconds / self.LOOK_SHARE)

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._next_sleep())
            if not self._watched():
                continue
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover — defensive
                logger.exception("project files watch failed")


__all__ = ["ProjectFilesWatcher"]
