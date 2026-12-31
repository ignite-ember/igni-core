"""Continues the durable workflow runs igni stopped under, and says which ones go on.

A durable run marked running whose igni is gone — it closed, crashed, or its VM
was put away — is continued: at start, and later when another igni that shared
the database lets one go. While this igni works on a run it moves the run's
heartbeat, so no other takes it (``core/workflows/owner.py``).

The project's own database is looked at, and that of every loaded session, for
one that works in another folder.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, ClassVar

from igni_core.core.activity import ActivityRegistry, BusyKind, background
from igni_core.core.workflows.owner import AbandonedRuns
from igni_core.core.workflows.records import DurableRun, DurableRunState
from igni_core.core.workflows.store import WorkflowStore

if TYPE_CHECKING:
    from igni_core.backend.session_orchestrator import SessionOrchestrator

logger = logging.getLogger(__name__)


class WorkflowKeeper:
    """Looks after the durable runs of one project's sessions."""

    #: What the keeper's work is called to whoever asks what igni is busy with.
    HOLDER: ClassVar[str] = "workflows"
    #: How often it looks, whatever else happens; well within ``owner.SILENCE_SECONDS``.
    INTERVAL_SECONDS: ClassVar[float] = 15.0

    def __init__(
        self,
        *,
        store: WorkflowStore,
        orchestrator: SessionOrchestrator,
        abandoned: Callable[[WorkflowStore], AbandonedRuns] | None = None,
    ) -> None:
        self._store = store
        self._orchestrator = orchestrator
        self._new_watch = abandoned or (lambda s: AbandonedRuns(same_machine=s.same_machine))
        self._watches: dict[tuple[str, str, str, str], AbandonedRuns] = {}
        self._forgetting: set[str] = set()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._orchestrator.pool.watch_deletions(self._session_deleted)
            self._task = background.daemon(self._loop(), name="workflow-keeper")
            ActivityRegistry.shared().on_rearm(self.kick)

    async def stop(self) -> None:
        """Before the sessions close: nothing it would start could end well."""
        ActivityRegistry.shared().off_rearm(self.kick)
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def kick(self) -> None:
        """Look now."""
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                await self.look()
            except Exception:  # noqa: BLE001 — the loop outlives any one round
                logger.exception("looking after the workflow runs failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self.INTERVAL_SECONDS)
            self._wake.clear()

    async def look(self) -> None:
        """One round over every store there is a session or a project for."""
        await self._forget_deleted()
        for store in self._stores():
            running = await store.in_state(DurableRunState.RUNNING)
            await store.beat(run.workflow_run_id for run in running if self._works_on(run))
            for run in self._abandoned(store, running):
                await self._recover(run)

    def _stores(self) -> list[WorkflowStore]:
        stores = {self._store.key: self._store}
        for runtime in self._orchestrator.pool.runtimes:
            store = runtime.workflows.store if runtime.workflows is not None else None
            if store is not None:
                stores.setdefault(store.key, store)
        return list(stores.values())

    def _works_on(self, run: DurableRun) -> bool:
        return any(
            runtime.workflows is not None and runtime.workflows.works_on(run.workflow_run_id)
            for runtime in self._orchestrator.pool.runtimes
        )

    def _abandoned(self, store: WorkflowStore, running: list[DurableRun]) -> list[DurableRun]:
        watch = self._watches.setdefault(store.key, self._new_watch(store))
        return [run for run in running if watch.is_abandoned(run, live_here=self._works_on(run))]

    async def _recover(self, run: DurableRun) -> None:
        # Busy while it does: a VM woken for the run is not put away again before it goes on.
        with ActivityRegistry.shared().hold(
            BusyKind.BACKGROUND, self.HOLDER, "continuing a workflow"
        ):
            try:
                runtime = await self._orchestrator.pool.get_or_create(run.session_id)
                if runtime.workflows is not None:
                    await runtime.workflows.recover(run, runtime.backend.session)
            except Exception:  # noqa: BLE001 — one run's failure leaves the others to continue
                logger.exception("continuing workflow run %s failed", run.workflow_run_id)

    def _session_deleted(self, session_id: str) -> None:
        self._forgetting.add(session_id)
        self.kick()

    async def _forget_deleted(self) -> None:
        for session_id in list(self._forgetting):
            for store in self._stores():
                await store.forget_session(session_id)
            self._forgetting.discard(session_id)


__all__ = ["WorkflowKeeper"]
