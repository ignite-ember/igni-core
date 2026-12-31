"""Continues the durable workflow runs igni stopped under, and says which ones go on.

A durable run marked running whose igni is gone — it closed, crashed, or its VM
was put away — is continued: at start, and later when another igni that shared
the database lets one go. While this igni works on a run it moves the run's
heartbeat, so no other takes it (``core/workflows/owner.py``).

It keeps the time of what the runs wait for, too: a wait whose time has passed
is settled by the wall clock, and a run put away goes on once a wait of its is
settled. It tells the platform when the next is due, so a suspended VM is
woken for it; on a desktop nothing wakes a closed igni, and what is overdue is
settled when it opens.

The project's own database is looked at, and that of every loaded session, for
one that works in another folder.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar

from igni_core.core.activity import ActivityRegistry, BusyKind, background
from igni_core.core.workflows.owner import AbandonedRuns
from igni_core.core.workflows.records import DurableRun, DurableRunState
from igni_core.core.workflows.store import WorkflowStore
from igni_core.core.workflows.waits import WaitRecord

if TYPE_CHECKING:
    from igni_core.backend.session_orchestrator import SessionOrchestrator

logger = logging.getLogger(__name__)


class WorkflowKeeper:
    """Looks after the durable runs of one project's sessions."""

    #: What the keeper's work is called to whoever asks what igni is busy with.
    HOLDER: ClassVar[str] = "workflows"
    #: How often it looks, whatever else happens; well within ``owner.SILENCE_SECONDS``.
    INTERVAL_SECONDS: ClassVar[float] = 15.0
    #: The least time between two looks nobody asked for.
    SHORTEST_SECONDS: ClassVar[float] = 0.2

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
        #: When the next wait is due, in Unix milliseconds.
        self._next_due: int | None = None

    def start(self) -> None:
        if self._task is None:
            self._orchestrator.pool.watch_deletions(self._session_deleted)
            self._task = background.daemon(self._loop(), name="workflow-keeper")
            ActivityRegistry.shared().on_rearm(self.kick)

    async def stop(self) -> None:
        """Before the sessions close: nothing it would start could end well."""
        ActivityRegistry.shared().off_rearm(self.kick)
        ActivityRegistry.shared().wake(self.HOLDER, None)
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
                # What was due may be due still: tried again in a while, not at once.
                self._next_due = None
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self._next_look())
            self._wake.clear()

    async def look(self) -> None:
        """One round over every store there is a session or a project for."""
        await self._forget_deleted()
        for store in self._stores():
            running = await store.in_state(DurableRunState.RUNNING)
            await store.beat(run.workflow_run_id for run in running if self._works_on(run))
            for run in self._abandoned(store, running):
                await self._recover(run)
            await store.settle_due()
            for run, wait in await store.settled_waits():
                await self._go_on(run, wait)
        await self._publish_wake()

    def _next_look(self) -> float:
        """Seconds to the next look: the next wait's time, at most :attr:`INTERVAL_SECONDS`."""
        if self._next_due is None:
            return self.INTERVAL_SECONDS
        until = (self._next_due - self._store.now_ms()) / 1000
        return max(self.SHORTEST_SECONDS, min(self.INTERVAL_SECONDS, until))

    async def _publish_wake(self) -> None:
        """Ask for a suspended VM to be woken when the next wait is due; withdrawn when none is."""
        due = [at for store in self._stores() if (at := await store.next_due()) is not None]
        self._next_due = min(due, default=None)
        ActivityRegistry.shared().wake(
            self.HOLDER,
            datetime.fromtimestamp(self._next_due / 1000, UTC)
            if self._next_due is not None
            else None,
            "a workflow's wait is due",
        )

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

    async def _go_on(self, run: DurableRun, wait: WaitRecord) -> None:
        """Have ``run`` hear that ``wait`` was settled, wherever this igni can."""
        if run.state is DurableRunState.RUNNING and not self._works_on(run):
            # Another igni works on it and tells it, or it is still to be recovered.
            return
        with ActivityRegistry.shared().hold(
            BusyKind.BACKGROUND, self.HOLDER, "continuing a workflow"
        ):
            try:
                runtime = await self._orchestrator.pool.get_or_create(run.session_id)
                if runtime.workflows is not None:
                    await runtime.workflows.go_on(
                        run.workflow_run_id, wait.name, runtime.backend.session
                    )
            except Exception:  # noqa: BLE001 — one run's failure leaves the others to continue
                logger.exception("continuing workflow run %s failed", run.workflow_run_id)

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
