"""Every run of the project's scheduled tasks: one line each, kept after its session goes.

In the project's database beside the tasks — the desktop's ``state.db``,
or the cloud's shared database filtered by the project's scope.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import Select, select

from igni_core.core.db.database import Database
from igni_core.core.db.locator import StorageLocator
from igni_core.core.scheduler.run_db_models import ScheduledRunModel
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun


class RunLog:
    """The project's record of scheduled runs (async)."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        project_dir: str | Path | None = None,
        db: Database | None = None,
    ) -> None:
        self._db = db if db is not None else StorageLocator.database_for(db_path, project_dir)

    async def save(self, run: ScheduledRun) -> None:
        """Write ``run``: a new line, or the line it already has, brought up to date."""
        async with self._db.session() as session, session.begin():
            row = (await session.execute(self._select_one(run.run_id))).scalar_one_or_none()
            if row is None:
                row = ScheduledRunModel.from_run(run)
                for column, value in self._db.scope.stamp().items():
                    setattr(row, column, value)
                session.add(row)
            else:
                row.write(run)

    async def get(self, run_id: str) -> ScheduledRun | None:
        async with self._db.session() as session:
            row = (await session.execute(self._select_one(run_id))).scalar_one_or_none()
        return row.to_run() if row is not None else None

    async def for_session(self, session_id: str) -> ScheduledRun | None:
        """The run that ran in ``session_id``, if a scheduled run did."""
        async with self._db.session() as session:
            row = (
                await session.execute(
                    select(ScheduledRunModel).where(
                        self._db.scope.where(ScheduledRunModel),
                        ScheduledRunModel.session_id == session_id,
                    )
                )
            ).scalar_one_or_none()
        return row.to_run() if row is not None else None

    async def for_task(self, task_id: str) -> list[ScheduledRun]:
        """Every run of the task (its series id), newest first."""
        async with self._db.session() as session:
            rows = (
                (
                    await session.execute(
                        select(ScheduledRunModel)
                        .where(
                            self._db.scope.where(ScheduledRunModel),
                            ScheduledRunModel.task_id == task_id,
                        )
                        .order_by(ScheduledRunModel.fired_at.desc())
                    )
                )
                .scalars()
                .all()
            )
        return self._runs(rows)

    async def unsettled(self) -> list[ScheduledRun]:
        """The runs not over yet: running, or waiting on the person."""
        async with self._db.session() as session:
            rows = (
                (
                    await session.execute(
                        select(ScheduledRunModel)
                        .where(
                            self._db.scope.where(ScheduledRunModel),
                            ScheduledRunModel.outcome.in_(
                                (RunOutcome.RUNNING.value, RunOutcome.WAITING.value)
                            ),
                        )
                        .order_by(ScheduledRunModel.fired_at)
                    )
                )
                .scalars()
                .all()
            )
        return self._runs(rows)

    async def beyond_kept(self, task_id: str, keep: int) -> list[ScheduledRun]:
        """The task's finished runs older than its newest ``keep`` whose sessions still exist."""
        runs = await self.for_task(task_id)
        return [r for r in runs[keep:] if r.outcome.is_final and not r.session_deleted]

    def _select_one(self, run_id: str) -> Select[tuple[ScheduledRunModel]]:
        return select(ScheduledRunModel).where(
            self._db.scope.where(ScheduledRunModel), ScheduledRunModel.run_id == run_id
        )

    @staticmethod
    def _runs(rows: Sequence[ScheduledRunModel]) -> list[ScheduledRun]:
        runs: list[ScheduledRun] = []
        for row in rows:
            run = row.to_run()
            if run is not None:
                runs.append(run)
        return runs


__all__ = ["RunLog"]
