"""The durable workflow runs of one project's database: what they did and wait for, read and written.

Unlike the approval journal, nothing here is best-effort. A step whose
start or result could not be kept must not go on, or a continuation would
work it twice: a write that fails raises :class:`WorkflowSaveError`, and
one by an igni that no longer owns the run raises :class:`StaleClaimError`.

Every write of a run's owner first moves the run's row, on the condition
that its claim is still the owner's. That one update both refuses an
older owner and, holding the row, puts the run's writes one after the other.

A wait is settled by whoever has the answer, not by the run's owner: that
write holds the run's row too, so it lands either before the run is put away
(:meth:`WorkflowStore.park` then declines) or after, never in between.
"""

from __future__ import annotations

import asyncio
import functools
import json
import time
from collections.abc import Callable, Iterable
from typing import Any, TypeVar

from pydantic import JsonValue
from sqlalchemy import ColumnElement, CursorResult, delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from igni_core.core.db.database import Database
from igni_core.core.db.upsert import ConflictInsert
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.workflows.owner import RunOwner
from igni_core.core.workflows.records import (
    DurableRun,
    DurableRunState,
    KeptOutcome,
    StepError,
    StepRecord,
    StepStart,
    StepState,
)
from igni_core.core.workflows.tables import (
    WorkflowRunModel,
    WorkflowStepModel,
    WorkflowWaitModel,
)
from igni_core.core.workflows.waits import (
    WAIT_KINDS,
    WaitAnswer,
    WaitRecord,
    WaitRequest,
    WaitState,
)

T = TypeVar("T")

_RUN = WorkflowRunModel
_STEP = WorkflowStepModel
_WAIT = WorkflowWaitModel

#: The states of a run whose waits can still be settled.
_GOING = [state.value for state in DurableRunState if not state.has_ended]


class WorkflowSaveError(RuntimeError):
    """What a durable run did could not be kept, so it may not go on."""


class StaleClaimError(WorkflowSaveError):
    """Another igni has continued the run, or it ended: this one no longer owns it."""

    def __init__(self, workflow_run_id: str) -> None:
        super().__init__(f"workflow run {workflow_run_id} is no longer this igni's to write")


class WorkflowStore:
    """The ``workflow_runs``, ``workflow_steps`` and ``workflow_waits`` of one scope."""

    def __init__(self, db: Database, *, clock: Callable[[], float] = time.time) -> None:
        self._db = db
        self._clock = clock

    @property
    def key(self) -> tuple[str, str, str, str]:
        """What tells this store's rows from another's: two of one project share it."""
        scope = self._db.scope
        return (self._db.url.url, scope.org, scope.producer, scope.project)

    @property
    def same_machine(self) -> bool:
        """Whether only processes of this machine use the database: a desktop's own."""
        return not self._db.scope.shared

    def now_ms(self) -> int:
        return int(self._clock() * 1000)

    # ── Runs ──────────────────────────────────────────────────────

    async def create(self, run: DurableRun) -> DurableRun:
        """Keep a run that starts now, owned by this process."""
        run = run.model_copy(update={"owner": RunOwner.ID})

        def write(session: Session) -> None:
            session.add(
                _RUN(
                    **self._db.scope.stamp(),
                    workflow_run_id=run.workflow_run_id,
                    session_id=run.session_id,
                    name=run.name,
                    script=run.script,
                    script_hash=run.script_hash,
                    format_version=run.format_version,
                    args=json.dumps(run.args),
                    state=run.state.value,
                    approvals=run.approvals.value if run.approvals is not None else None,
                    secrets=json.dumps(run.secrets) if run.secrets is not None else None,
                    retry_of=run.retry_of,
                    claim=run.claim,
                    owner=run.owner,
                    started_at=run.started_at,
                )
            )

        await self._write(f"start workflow run {run.workflow_run_id}", write)
        return run

    async def get(self, workflow_run_id: str) -> DurableRun | None:
        def read(session: Session) -> DurableRun | None:
            row = session.scalar(select(_RUN).where(self._is_run(_RUN, workflow_run_id)))
            return self._run(row) if row is not None else None

        return await self._read(f"read workflow run {workflow_run_id}", read)

    async def in_state(self, *states: DurableRunState) -> list[DurableRun]:
        """The runs in any of ``states``, oldest first."""

        def read(session: Session) -> list[DurableRun]:
            rows = session.scalars(
                select(_RUN)
                .where(
                    self._db.scope.where(_RUN), _RUN.state.in_([state.value for state in states])
                )
                .order_by(_RUN.started_at, _RUN.workflow_run_id)
            )
            return [self._run(row) for row in rows]

        return await self._read("read the open workflow runs", read)

    async def claim(self, run: DurableRun, *, again: Iterable[str] = ()) -> DurableRun | None:
        """Take ``run`` over, to continue it; ``None`` when somebody else did first.

        ``again`` are its steps to work once more. Everything else it finished stays.
        """
        names = list(again)

        def write(session: Session) -> bool:
            taken = session.execute(
                update(_RUN)
                .where(
                    self._is_run(_RUN, run.workflow_run_id),
                    _RUN.claim == run.claim,
                    _RUN.state == run.state.value,
                )
                .values(
                    claim=run.claim + 1,
                    owner=RunOwner.ID,
                    state=DurableRunState.RUNNING.value,
                    detail="",
                    failed_step="",
                    ended_at=None,
                )
            )
            if _changed(taken) != 1:
                return False
            if run.state.has_ended:
                # What it waited for ended with it: a continued run asks anew.
                session.execute(
                    update(_STEP)
                    .where(
                        self._is_run(_STEP, run.workflow_run_id),
                        _STEP.kind.in_(WAIT_KINDS),
                        _STEP.state == StepState.STARTED.value,
                    )
                    .values(state=StepState.AGAIN.value)
                )
            if names:
                session.execute(
                    update(_STEP)
                    .where(self._is_run(_STEP, run.workflow_run_id), _STEP.name.in_(names))
                    .values(
                        state=StepState.AGAIN.value,
                        result=None,
                        error=None,
                        finish_order=0,
                        finished_at=None,
                    )
                )
            return True

        if not await self._write(f"continue workflow run {run.workflow_run_id}", write):
            return None
        return await self.get(run.workflow_run_id)

    async def settle(
        self,
        workflow_run_id: str,
        claim: int,
        state: DurableRunState,
        *,
        detail: str = "",
        failed_step: str = "",
    ) -> None:
        """The run's owner says where it stands now, and lets it go."""

        def write(session: Session) -> None:
            self._own(
                session,
                workflow_run_id,
                claim,
                state=state.value,
                detail=detail,
                failed_step=failed_step,
                owner="",
                ended_at=self.now_ms() if state.has_ended else None,
            )
            if state.has_ended:
                self._end_waits(session, workflow_run_id)

        await self._write(f"settle workflow run {workflow_run_id}", write)

    async def cancel(self, run: DurableRun) -> bool:
        """End ``run``, which no process works on, as cancelled; ``False`` when it moved on."""

        def write(session: Session) -> bool:
            ended = session.execute(
                update(_RUN)
                .where(
                    self._is_run(_RUN, run.workflow_run_id),
                    _RUN.claim == run.claim,
                    _RUN.state == run.state.value,
                )
                .values(
                    claim=run.claim + 1,
                    state=DurableRunState.CANCELLED.value,
                    owner="",
                    ended_at=self.now_ms(),
                )
            )
            if _changed(ended) != 1:
                return False
            self._end_waits(session, run.workflow_run_id)
            return True

        return await self._write(f"cancel workflow run {run.workflow_run_id}", write)

    async def beat(self, workflow_run_ids: Iterable[str]) -> None:
        """This process still works on these runs."""
        ids = list(workflow_run_ids)
        if not ids:
            return

        def write(session: Session) -> None:
            session.execute(
                update(_RUN)
                .where(
                    self._db.scope.where(_RUN),
                    _RUN.workflow_run_id.in_(ids),
                    _RUN.owner == RunOwner.ID,
                )
                .values(heartbeat=_RUN.heartbeat + 1)
            )

        await self._write("say the workflow runs go on", write)

    async def forget(self, workflow_run_ids: Iterable[str]) -> None:
        """Drop these runs, those that ended only."""
        ids = list(workflow_run_ids)

        def write(session: Session) -> None:
            ended = [state.value for state in DurableRunState if state.has_ended]
            self._drop(session, _RUN.workflow_run_id.in_(ids), _RUN.state.in_(ended))

        if ids:
            await self._write("drop ended workflow runs", write)

    async def forget_session(self, session_id: str) -> None:
        """Drop every run of a session that was deleted."""
        await self._write(
            f"drop the workflow runs of {session_id}",
            lambda session: self._drop(session, _RUN.session_id == session_id),
        )

    # ── Steps ─────────────────────────────────────────────────────

    async def steps(self, workflow_run_id: str) -> list[StepRecord]:
        """The run's steps: those with an outcome in the order the script received them, then the rest."""

        def read(session: Session) -> list[StepRecord]:
            rows = session.scalars(
                select(_STEP).where(self._is_run(_STEP, workflow_run_id)).order_by(_STEP.started_at)
            )
            steps = [self._step(row) for row in rows]
            return sorted(steps, key=lambda step: (not step.state.has_outcome, step.order))

        return await self._read(f"read the steps of {workflow_run_id}", read)

    async def begin(self, workflow_run_id: str, claim: int, step: StepStart) -> None:
        """Keep that ``step``'s work begins, before it does."""

        def write(session: Session) -> None:
            self._own(session, workflow_run_id, claim)
            values = {
                "kind": step.kind,
                "fingerprint": step.fingerprint,
                "label": step.label,
                "on_interrupted": step.on_interrupted,
                "state": StepState.STARTED.value,
                "started_at": self.now_ms(),
            }
            session.execute(
                ConflictInsert.into(session, _STEP)
                .values(
                    **self._db.scope.stamp(),
                    workflow_run_id=workflow_run_id,
                    name=step.name,
                    attempt=1,
                    **values,
                )
                .on_conflict_do_update(
                    index_elements=["org", "producer", "project", "workflow_run_id", "name"],
                    set_={**values, "attempt": _STEP.attempt + 1},
                )
            )

        await self._write(f"keep the start of step {step.name}", write)

    async def finish(
        self,
        workflow_run_id: str,
        claim: int,
        name: str,
        *,
        result: JsonValue = None,
        error: StepError | None = None,
    ) -> KeptOutcome:
        """Keep a step's outcome, before the script receives it; its place among them, and when."""

        def write(session: Session) -> KeptOutcome:
            self._own(session, workflow_run_id, claim)
            return self.write_outcome(session, workflow_run_id, name, result=result, error=error)

        return await self._write(f"keep the result of step {name}", write)

    async def supply(self, run: DurableRun, results: dict[str, JsonValue]) -> bool:
        """What a person says cut-off steps of ``run`` came to; ``False`` when it moved on."""

        def write(session: Session) -> bool:
            held = session.execute(
                update(_RUN)
                .where(
                    self._is_run(_RUN, run.workflow_run_id),
                    _RUN.claim == run.claim,
                    _RUN.state == run.state.value,
                )
                .values(claim=run.claim)
            )
            if _changed(held) != 1:
                return False
            for name, result in results.items():
                self.write_outcome(session, run.workflow_run_id, name, result=result)
            return True

        return await self._write(f"keep what {run.workflow_run_id}'s steps came to", write)

    def write_outcome(
        self,
        session: Session,
        workflow_run_id: str,
        name: str,
        *,
        result: JsonValue = None,
        error: StepError | None = None,
    ) -> KeptOutcome:
        """A step's outcome, next in the order of the run's, whose row the caller holds."""
        at = self.now_ms()
        mine = self._is_run(_STEP, workflow_run_id)
        last = session.scalar(select(func.max(_STEP.finish_order)).where(mine)) or 0
        kept = session.execute(
            update(_STEP)
            .where(mine, _STEP.name == name, _STEP.state == StepState.STARTED.value)
            .values(
                state=(StepState.FAILED if error is not None else StepState.COMPLETED).value,
                result=json.dumps(result) if error is None else None,
                error=error.model_dump_json() if error is not None else None,
                finish_order=last + 1,
                finished_at=at,
            )
        )
        if _changed(kept) != 1:
            raise WorkflowSaveError(f"step {name} of {workflow_run_id} is not being worked")
        return KeptOutcome(order=last + 1, at=at)

    # ── Waits ─────────────────────────────────────────────────────

    async def open_wait(
        self, workflow_run_id: str, claim: int, step: StepStart, request: WaitRequest
    ) -> WaitRecord:
        """Keep that ``step`` waits, or read how its wait stands when an earlier process opened it."""

        def write(session: Session) -> WaitRecord:
            self._own(session, workflow_run_id, claim)
            known = session.scalar(
                select(_STEP).where(self._is_run(_STEP, workflow_run_id), _STEP.name == step.name)
            )
            mine = (self._is_run(_WAIT, workflow_run_id), _WAIT.name == step.name)
            if known is not None and known.state == StepState.STARTED.value:
                row = session.scalar(select(_WAIT).where(*mine))
                if row is not None:
                    return self._wait(row)
            now = self.now_ms()
            wait = WaitRecord.opened(workflow_run_id, step.name, request, now=now)
            session.execute(delete(_WAIT).where(*mine))
            if known is None:
                session.add(
                    _STEP(
                        **self._db.scope.stamp(),
                        workflow_run_id=workflow_run_id,
                        name=step.name,
                        kind=step.kind,
                        fingerprint=step.fingerprint,
                        label=step.label,
                        on_interrupted=step.on_interrupted,
                        state=StepState.STARTED.value,
                        started_at=now,
                    )
                )
            else:
                known.state = StepState.STARTED.value
                known.attempt += 1
                known.started_at = now
            session.add(
                _WAIT(
                    **self._db.scope.stamp(),
                    workflow_run_id=workflow_run_id,
                    name=step.name,
                    kind=request.kind,
                    request=request.model_dump_json(),
                    state=wait.state.value,
                    opened_at=wait.opened_at,
                    due_at=wait.due_at,
                    expires_at=wait.expires_at,
                )
            )
            return wait

        return await self._write(f"keep the wait {step.name}", write)

    async def wait(self, workflow_run_id: str, name: str) -> WaitRecord | None:
        def read(session: Session) -> WaitRecord | None:
            row = session.scalar(
                select(_WAIT).where(self._is_run(_WAIT, workflow_run_id), _WAIT.name == name)
            )
            return self._wait(row) if row is not None else None

        return await self._read(f"read the wait {name}", read)

    async def answer(
        self, workflow_run_id: str, name: str, answer: WaitAnswer, *, by: str, via: str
    ) -> bool:
        """Take a person's answer; ``False`` when the wait was settled, or its time passed, first."""
        now = self.now_ms()

        def write(session: Session) -> bool:
            return self._settle_wait(
                session,
                workflow_run_id,
                name,
                (_WAIT.due_at.is_(None)) | (_WAIT.due_at > now),
                state=WaitState.RESOLVED.value,
                answer=answer.model_dump_json(),
                answered_by=by,
                via=via,
                resolved_at=now,
            )

        return await self._write(f"keep the answer to {name}", write)

    async def settle_due(self) -> None:
        """Settle every open wait whose time has passed."""
        now = self.now_ms()

        def due(session: Session) -> list[WaitRecord]:
            rows = session.scalars(
                select(_WAIT).where(
                    self._db.scope.where(_WAIT),
                    _WAIT.state == WaitState.OPEN.value,
                    _WAIT.due_at <= now,
                )
            )
            return [self._wait(row) for row in rows]

        for wait in await self._read("read the waits that are due", due):
            await self._write(
                f"settle the wait {wait.name}",
                functools.partial(
                    self._settle_wait,
                    workflow_run_id=wait.workflow_run_id,
                    name=wait.name,
                    state=wait.when_due.value,
                    resolved_at=now,
                ),
            )

    async def settled_waits(self) -> list[tuple[DurableRun, WaitRecord]]:
        """The waits that were settled and whose run has not gone on from them yet."""

        def read(session: Session) -> list[tuple[DurableRun, WaitRecord]]:
            rows = session.execute(
                select(_RUN, _WAIT)
                .join(_WAIT, self._same_run(_RUN, _WAIT))
                .join(_STEP, self._same_run(_WAIT, _STEP) & (_STEP.name == _WAIT.name))
                .where(
                    self._db.scope.where(_RUN),
                    _RUN.state.in_([DurableRunState.RUNNING.value, DurableRunState.WAITING.value]),
                    _WAIT.state.in_([WaitState.RESOLVED.value, WaitState.EXPIRED.value]),
                    _STEP.state == StepState.STARTED.value,
                )
            )
            return [(self._run(run), self._wait(wait)) for run, wait in rows]

        return await self._read("read the waits that were settled", read)

    async def open_waits(self, session_id: str) -> list[tuple[DurableRun, WaitRecord]]:
        """What the runs of a session wait for, oldest first."""

        def read(session: Session) -> list[tuple[DurableRun, WaitRecord]]:
            rows = session.execute(
                select(_RUN, _WAIT)
                .join(_WAIT, self._same_run(_RUN, _WAIT))
                .where(
                    self._db.scope.where(_RUN),
                    _RUN.session_id == session_id,
                    _RUN.state.in_(_GOING),
                    _WAIT.state == WaitState.OPEN.value,
                )
                .order_by(_WAIT.opened_at, _WAIT.name)
            )
            return [(self._run(run), self._wait(wait)) for run, wait in rows]

        return await self._read(f"read what {session_id} waits for", read)

    async def next_due(self) -> int | None:
        """When the next open wait has something to be done about it, in Unix milliseconds."""
        return await self._read(
            "read when the next wait is due",
            lambda session: session.scalar(
                select(func.min(_WAIT.due_at)).where(
                    self._db.scope.where(_WAIT), _WAIT.state == WaitState.OPEN.value
                )
            ),
        )

    async def park(self, workflow_run_id: str, claim: int) -> bool:
        """Put the run away while it only waits; ``False`` when it has something to go on with."""

        def write(session: Session) -> bool:
            self._own(session, workflow_run_id, claim)
            begun = set(
                session.scalars(
                    select(_STEP.name).where(
                        self._is_run(_STEP, workflow_run_id),
                        _STEP.state == StepState.STARTED.value,
                    )
                )
            )
            waiting = set(
                session.scalars(
                    select(_WAIT.name).where(
                        self._is_run(_WAIT, workflow_run_id),
                        _WAIT.state == WaitState.OPEN.value,
                    )
                )
            )
            if not begun or begun != waiting:
                return False
            self._own(
                session, workflow_run_id, claim, state=DurableRunState.WAITING.value, owner=""
            )
            return True

        return await self._write(f"put workflow run {workflow_run_id} away", write)

    def _settle_wait(
        self,
        session: Session,
        workflow_run_id: str,
        name: str,
        *only: ColumnElement[bool],
        **values: Any,
    ) -> bool:
        """Settle an open wait once, holding its run's row; ``False`` when it was too late."""
        held = session.execute(
            update(_RUN)
            .where(self._is_run(_RUN, workflow_run_id), _RUN.state.in_(_GOING))
            .values(claim=_RUN.claim)
        )
        if _changed(held) != 1:
            return False
        settled = session.execute(
            update(_WAIT)
            .where(
                self._is_run(_WAIT, workflow_run_id),
                _WAIT.name == name,
                _WAIT.state == WaitState.OPEN.value,
                *only,
            )
            .values(**values)
        )
        return _changed(settled) == 1

    def _end_waits(self, session: Session, workflow_run_id: str) -> None:
        """What an ended run still waited for is waited for no more."""
        session.execute(
            update(_WAIT)
            .where(self._is_run(_WAIT, workflow_run_id), _WAIT.state == WaitState.OPEN.value)
            .values(state=WaitState.CANCELLED.value, resolved_at=self.now_ms())
        )

    @staticmethod
    def _same_run(one: Any, other: Any) -> ColumnElement[bool]:
        same: ColumnElement[bool] = (
            (one.org == other.org)
            & (one.producer == other.producer)
            & (one.project == other.project)
            & (one.workflow_run_id == other.workflow_run_id)
        )
        return same

    # ── Reaching the database ─────────────────────────────────────

    def _own(self, session: Session, workflow_run_id: str, claim: int, **values: Any) -> None:
        """Hold the run's row for the rest of the write, if ``claim`` is still the run's."""
        held = session.execute(
            update(_RUN)
            .where(
                self._is_run(_RUN, workflow_run_id),
                _RUN.claim == claim,
                _RUN.state == DurableRunState.RUNNING.value,
            )
            .values(claim=claim, **values)
        )
        if _changed(held) != 1:
            raise StaleClaimError(workflow_run_id)

    def _is_run(self, model: Any, workflow_run_id: str) -> ColumnElement[bool]:
        mine: ColumnElement[bool] = self._db.scope.where(model) & (
            model.workflow_run_id == workflow_run_id
        )
        return mine

    def _drop(self, session: Session, *which: ColumnElement[bool]) -> None:
        ids = list(
            session.scalars(select(_RUN.workflow_run_id).where(self._db.scope.where(_RUN), *which))
        )
        if not ids:
            return
        for model in (_WAIT, _STEP, _RUN):
            session.execute(
                delete(model).where(self._db.scope.where(model), model.workflow_run_id.in_(ids))
            )

    async def _write(self, what: str, change: Callable[[Session], T]) -> T:
        """One transaction, off the event loop: SQLite's lock may be held by a writer on it."""

        def run() -> T:
            with self._db.sync_session() as session, session.begin():
                return change(session)

        try:
            return await asyncio.to_thread(run)
        except SQLAlchemyError as exc:
            raise WorkflowSaveError(f"could not {what}: {exc}") from exc

    async def _read(self, what: str, query: Callable[[Session], T]) -> T:
        def run() -> T:
            with self._db.sync_session() as session:
                return query(session)

        try:
            return await asyncio.to_thread(run)
        except SQLAlchemyError as exc:
            raise WorkflowSaveError(f"could not {what}: {exc}") from exc

    @staticmethod
    def _run(row: WorkflowRunModel) -> DurableRun:
        return DurableRun(
            workflow_run_id=row.workflow_run_id,
            session_id=row.session_id,
            name=row.name,
            script=row.script,
            script_hash=row.script_hash,
            format_version=row.format_version,
            args=json.loads(row.args),
            state=DurableRunState(row.state),
            detail=row.detail,
            failed_step=row.failed_step,
            approvals=ApprovalsMode(row.approvals) if row.approvals is not None else None,
            secrets=json.loads(row.secrets) if row.secrets is not None else None,
            retry_of=row.retry_of,
            claim=row.claim,
            owner=row.owner,
            heartbeat=row.heartbeat,
            started_at=row.started_at,
            ended_at=row.ended_at,
        )

    @staticmethod
    def _wait(row: WorkflowWaitModel) -> WaitRecord:
        return WaitRecord(
            workflow_run_id=row.workflow_run_id,
            name=row.name,
            request=WaitRequest.model_validate_json(row.request),
            state=WaitState(row.state),
            opened_at=row.opened_at,
            due_at=row.due_at,
            expires_at=row.expires_at,
            resolved_at=row.resolved_at,
            answer=WaitAnswer.model_validate_json(row.answer) if row.answer is not None else None,
            answered_by=row.answered_by,
            via=row.via,
        )

    @staticmethod
    def _step(row: WorkflowStepModel) -> StepRecord:
        return StepRecord(
            name=row.name,
            kind=row.kind,
            fingerprint=row.fingerprint,
            label=row.label,
            on_interrupted="rerun" if row.on_interrupted == "rerun" else "ask",
            state=StepState(row.state),
            result=json.loads(row.result) if row.result is not None else None,
            error=StepError.model_validate_json(row.error) if row.error is not None else None,
            attempt=row.attempt,
            order=row.finish_order,
            started_at=row.started_at,
            finished_at=row.finished_at,
        )


def _changed(result: Any) -> int:
    """How many rows an update changed."""
    return result.rowcount if isinstance(result, CursorResult) else 0


__all__ = ["StaleClaimError", "WorkflowSaveError", "WorkflowStore"]
