"""A task keeps the sessions of its last runs only; every run's line stays."""

from __future__ import annotations

import logging
from collections.abc import Callable

from igni_core.backend.session_pool import SessionPool
from igni_core.core.scheduler.run_store import RunLog
from igni_core.core.session.persistence.facade import SessionPersistence

logger = logging.getLogger(__name__)


class ScheduledRunRetention:
    """Deletes the sessions of a task's runs older than its newest ``keep()``, read per prune."""

    def __init__(
        self,
        *,
        log: RunLog,
        pool: SessionPool,
        persistence: SessionPersistence,
        keep: Callable[[], int],
    ) -> None:
        self._log = log
        self._pool = pool
        self._persistence = persistence
        self._keep = keep

    async def prune(self, task_id: str) -> list[str]:
        """Delete the task's run sessions beyond the newest ``keep()``; the ids deleted."""
        deleted: list[str] = []
        for run in await self._log.beyond_kept(task_id, self._keep()):
            await self._pool.close(run.session_id)
            if not await self._persistence.delete_session(run.session_id):
                logger.debug("scheduled run %s: its session was already gone", run.run_id)
            self._pool.deleted(run.session_id)
            await self._log.save(run.model_copy(update={"session_deleted": True}))
            deleted.append(run.session_id)
        return deleted


__all__ = ["ScheduledRunRetention"]
