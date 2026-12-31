"""Each run of a project's scheduled tasks, in a session of the pool of its own."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from igni_core.backend.scheduled_run_retention import ScheduledRunRetention
from igni_core.backend.scheduled_run_session import ScheduledRunSession
from igni_core.backend.server import BackendServer
from igni_core.backend.session_orchestrator import SessionOrchestrator
from igni_core.backend.workspace_trust_controller import reload_settings
from igni_core.core.config.permission_eval.mode_policy import ModePolicy
from igni_core.core.scheduler.launcher import ScheduledRunLauncher
from igni_core.core.scheduler.models import ScheduledTask
from igni_core.core.scheduler.run_handle import ScheduledRunHandle
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.scheduler.run_store import RunLog
from igni_core.core.shell_secrets.scope import SecretScope

#: Reads the organisation's mode policy for a project as it stands now.
PolicyReader = Callable[[Path], ModePolicy | None]


class PoolScheduledRuns(ScheduledRunLauncher):
    """Starts a project's runs as sessions of the pool, and keeps their record."""

    def __init__(
        self,
        *,
        orchestrator: SessionOrchestrator,
        backend: BackendServer,
        policy: PolicyReader | None = None,
        look_every: float = 1.0,
    ) -> None:
        self._orchestrator = orchestrator
        self._backend = backend
        self._project_dir = Path(backend.project_dir)
        self._log = RunLog(project_dir=self._project_dir)
        self._policy = policy or self.policy_now
        self._look_every = look_every
        self._retention = ScheduledRunRetention(
            log=self._log,
            pool=orchestrator.pool,
            persistence=backend.session.persistence,
            keep=lambda: backend.settings.scheduler.keep_runs,
        )

    @classmethod
    def factory(
        cls,
        orchestrator: SessionOrchestrator,
        *,
        policy: PolicyReader | None = None,
        look_every: float = 1.0,
    ) -> Callable[[BackendServer], ScheduledRunLauncher]:
        """What the push bridge starts each project's scheduler with."""
        return lambda backend: cls(
            orchestrator=orchestrator, backend=backend, policy=policy, look_every=look_every
        )

    @staticmethod
    def policy_now(project_dir: Path) -> ModePolicy | None:
        """The managed settings and group policy as they read now, not at boot."""
        return reload_settings(project_dir).permissions.mode_policy

    @property
    def log(self) -> RunLog:
        return self._log

    async def launch(self, task: ScheduledTask) -> ScheduledRunHandle:
        refusal = self._backend.gate.reason
        if refusal:
            raise RuntimeError(refusal)
        fired_at = datetime.now(UTC)
        run = ScheduledRun.fire(
            task_id=task.series_id,
            occurrence_id=task.id,
            session_id=ScheduledRunSession.new_session_id(),
            title=ScheduledRunSession.titled(task, fired_at),
            mode=task.permission_mode,
            now=fired_at,
            attempt=task.attempt,
            retry_of=task.retry_of,
            secrets=task.secrets,
        )
        handle = self._session(run)
        await handle.open(task, self._policy(self._project_dir))
        return handle

    async def adopt_unsettled(self) -> list[ScheduledRunHandle]:
        """A run working when igni stopped failed; one waiting on the person waits on.

        So does one whose durable workflow igni continues.
        """
        handles: list[ScheduledRunHandle] = []
        for run in await self._log.unsettled():
            if (
                run.outcome is RunOutcome.RUNNING
                and not await self._session(run).workflow_goes_on()
            ):
                run = run.ended(RunOutcome.FAILED, "igni stopped before the run finished.")
                await self._log.save(run)
            else:
                # Still waiting on the person: its turn resumes held to the names it was given.
                SecretScope.bind_session(run.session_id, run.secrets)
            handles.append(self._session(run))
        return handles

    def _session(self, run: ScheduledRun) -> ScheduledRunSession:
        return ScheduledRunSession(
            orchestrator=self._orchestrator,
            log=self._log,
            run=run,
            project_dir=self._project_dir,
            wait=timedelta(hours=self._backend.settings.scheduler.approval_wait_hours),
            on_settled=self._settled,
            look_every=self._look_every,
        )

    async def _settled(self, run: ScheduledRun) -> None:
        await self._retention.prune(run.task_id)


__all__ = ["PoolScheduledRuns"]
