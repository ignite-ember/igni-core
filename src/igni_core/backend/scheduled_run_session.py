"""One run of a scheduled task in a session of its own, streamed like any turn.

The run opens a new session of the pool, titled after its task and the time
it fired, in the mode its task asks for as the organisation's policy allows
it now. Its prompt is that session's turn: every window showing the session
sees it live, and the session keeps it. A turn that pauses on an approval
waits there, like any paused turn, until the person answers it or the wait
runs out; then the run gives up, saying why in its session.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agno.run.base import RunStatus

from igni_core.backend.activity import ActivityState
from igni_core.backend.schemas_workflow_runs import WorkflowRunState
from igni_core.backend.schemas_workflows import WorkflowRunRequest
from igni_core.backend.session_orchestrator import SessionOrchestrator
from igni_core.backend.session_pool import SessionRuntime
from igni_core.core.activity import ActivityRegistry
from igni_core.core.config.permission_eval.mode_policy import ModePolicy
from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.scheduler.models import ScheduledTask
from igni_core.core.scheduler.prompt import wrap_scheduled_prompt
from igni_core.core.scheduler.run_handle import ScheduledRunHandle
from igni_core.core.scheduler.run_mode_clamp import RunModeClamp
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.scheduler.run_store import RunLog
from igni_core.core.session.event_log_schema import (
    VisualizationDeltaDraft,
    VisualizationDeltaPayload,
)
from igni_core.core.session.persistence.run_history import RunHistory
from igni_core.core.session.schemas import ScheduledRunTag
from igni_core.core.shell_secrets.holder import ShellSecrets
from igni_core.core.shell_secrets.scope import SecretScope
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.push_payloads import SessionNamedPayload

logger = logging.getLogger(__name__)

#: The states in which a workflow run has work of its own to do.
_WORKING: frozenset[str | None] = frozenset({"running", "cancelling"})
#: The states in which one is put away, until something comes or a person decides.
_PUT_AWAY: frozenset[str | None] = frozenset({"waiting", "needs_attention"})


class ScheduledRunSession(ScheduledRunHandle):
    """A scheduled run in its own session: opened, streamed, followed until it is over."""

    #: Longest task name a run session's title carries.
    TITLE_NAME_CHARS = 60
    #: Longest answer a run's record keeps as its detail.
    DETAIL_CHARS = 500

    def __init__(
        self,
        *,
        orchestrator: SessionOrchestrator,
        log: RunLog,
        run: ScheduledRun,
        project_dir: Path,
        wait: timedelta,
        on_settled: Callable[[ScheduledRun], Awaitable[None]],
        look_every: float = 1.0,
    ) -> None:
        self._orchestrator = orchestrator
        self._log = log
        self._run = run
        self._project_dir = project_dir
        self._wait = wait
        self._on_settled = on_settled
        self._look_every = look_every
        self._turn: asyncio.Task[None] | None = None
        #: igni is stopping, and the next start goes on with the run.
        self._set_aside = False
        self._holder = f"scheduled-run:{run.run_id}"
        self._asked: frozenset[str] | None = None

    @classmethod
    def titled(cls, task: ScheduledTask, fired_at: datetime) -> str:
        """``<task name> · 29 Nov 03:00``: the task, and when it fired in the task's zone."""
        first_line = task.description.strip().splitlines()[0] if task.description.strip() else ""
        name = first_line[: cls.TITLE_NAME_CHARS].rstrip()
        if len(first_line) > cls.TITLE_NAME_CHARS:
            name += "…"
        wall = task.zone.to_wall(fired_at)
        return f"{name or 'Scheduled task'} · {wall.day} {wall:%b %H:%M}"

    @staticmethod
    def new_session_id() -> str:
        return str(uuid.uuid4())[:8]

    @property
    def run(self) -> ScheduledRun:
        return self._run

    # ── Opening ──────────────────────────────────────────────────

    async def open(self, task: ScheduledTask, policy: ModePolicy | None) -> None:
        """Make the run's session: titled, tagged, in its mode; recorded as running."""
        runtime = await self._runtime()
        backend = runtime.backend
        await backend.fire_session_start_hook()
        titled = await backend.title_session(self._run.title)
        if titled.ok:
            await runtime.transport.send(
                msg.push_session_named(
                    SessionNamedPayload(session_id=self._run.session_id, name=self._run.title)
                )
            )
        await backend.session.persistence.tag_scheduled_run(
            ScheduledRunTag(
                task_id=self._run.task_id,
                run_id=self._run.run_id,
                fired_at=self._run.fired_at.isoformat(),
            )
        )
        modes = backend.session.mode
        clamp = RunModeClamp.at_fire(task.permission_mode, policy).held_to(modes.policy)
        modes.set_permission_mode(clamp.effective.value)
        # The VM's approvals policy holds a looser task too: the run is what the session is in.
        clamp = clamp.model_copy(
            update={"effective": PermissionMode(backend.session.permission_mode_value)}
        )
        self._run = self._run.model_copy(
            update={"effective_mode": clamp.effective.value, "clamped": clamp.clamped}
        )
        if clamp.clamped:
            self._run = self._run.model_copy(update={"detail": clamp.note})
        missing = ShellSecrets.missing(task.secrets or [])
        if missing:
            await self._finish(
                self._run.ended(
                    RunOutcome.FAILED,
                    f"The task names secrets this VM does not hold: {', '.join(missing)}.",
                )
            )
            return
        if task.workflow:
            await self._start_workflow(runtime, task)
            return
        await self._log.save(self._run)
        # Every turn of the run's session, a resumed one too, gets only the task's secrets.
        SecretScope.bind_session(self._run.session_id, task.secrets)
        self._turn = self._orchestrator.in_flight.spawn(
            self._orchestrator.dispatcher_for(runtime).post_scheduled(
                task.description, wrap_scheduled_prompt(task.description)
            ),
            name="scheduled-run",
        )

    async def _start_workflow(self, runtime: SessionRuntime, task: ScheduledTask) -> None:
        """Start the task's workflow in the run's session, in the mode the run is in."""
        workflows = runtime.workflows
        started = (
            await workflows.run(
                request=WorkflowRunRequest(
                    name=task.workflow, args=task.workflow_args, secrets=task.secrets
                ),
                session=runtime.backend.session,
            )
            if workflows is not None
            else None
        )
        if started is None or not started.ok:
            why = started.reason if started is not None else "this session runs no workflows"
            await self._finish(
                self._run.ended(RunOutcome.FAILED, f"The workflow did not start: {why}")
            )
            return
        self._run = self._run.model_copy(update={"workflow_run_id": started.workflow_run_id})
        await self._log.save(self._run)
        self._turn = self._orchestrator.in_flight.spawn(
            self._workflow_ends(started.workflow_run_id), name="scheduled-workflow"
        )

    async def _workflow_ends(self, workflow_run_id: str) -> None:
        """Wait while the run's workflow works; it may only have been put away, to wait."""
        while self._workflow_state() in _WORKING:
            await asyncio.sleep(self._look_every)

    def _workflow_state(self) -> WorkflowRunState | None:
        """Where the run's workflow stands; ``None`` when it has none, or it cannot be read."""
        runtime = self._orchestrator.pool.find(self._run.session_id)
        workflows = runtime.workflows if runtime is not None else None
        if runtime is None or workflows is None or not self._run.workflow_run_id:
            return None
        return workflows.state_of(
            session=runtime.backend.session, workflow_run_id=self._run.workflow_run_id
        )

    async def workflow_goes_on(self) -> bool:
        """Whether the run's workflow outlived the igni that started it: a durable one does."""
        if not self._run.workflow_run_id:
            return False
        runtime = await self._runtime()
        goes_on = self._workflow_outlives(runtime)
        if not goes_on:
            runtime.release(self._holder)
        return goes_on

    def _workflow_outlives(self, runtime: SessionRuntime) -> bool:
        return (
            bool(self._run.workflow_run_id)
            and runtime.workflows is not None
            and runtime.workflows.outlives_igni(
                session=runtime.backend.session, workflow_run_id=self._run.workflow_run_id
            )
        )

    async def set_aside(self) -> bool:
        runtime = self._orchestrator.pool.find(self._run.session_id)
        self._set_aside = runtime is not None and self._workflow_outlives(runtime)
        return self._set_aside

    # ── Waiting on it ────────────────────────────────────────────

    async def first_stop(self) -> ScheduledRun:
        if self._run.outcome.is_final:
            return self._run
        while not self._set_aside:
            if self._turn is None or self._turn.done():
                run = await self._settle_or_wait()
                if run.outcome is not RunOutcome.RUNNING:
                    return run
                # Its workflow was put away and has gone on already.
            if (await self._state()) is ActivityState.WAITING:
                return await self._waiting()
            await asyncio.sleep(min(self._look_every, 0.05))
        return self._run

    async def settled(self) -> ScheduledRun:
        # A run picked up after a restart: its wake was the old process's.
        self._publish_give_up()
        while not self._run.outcome.is_final:
            state = await self._state()
            turn_over = self._turn is None or self._turn.done()
            if state is ActivityState.IDLE and turn_over:
                if not await self._follow_workflow():
                    await self._finish(await self._from_history())
            elif state is ActivityState.WAITING:
                if self._run.outcome is not RunOutcome.WAITING or self._asks_anew():
                    await self._waiting()
                elif self._run.give_up_at is not None and _now() >= self._run.give_up_at:
                    await self._give_up()
                    continue
            elif self._run.outcome is RunOutcome.WAITING:
                await self._record(
                    self._run.model_copy(update={"outcome": RunOutcome.RUNNING, "give_up_at": None})
                )
            await asyncio.sleep(self._look_every)
        return self._run

    async def abort(self, reason: str) -> ScheduledRun:
        runtime = self._orchestrator.pool.find(self._run.session_id)
        if runtime is not None:
            await runtime.backend.cancel_run()
            await self._cancel_workflow(runtime)
        await self._finish(self._run.ended(RunOutcome.FAILED, reason))
        return self._run

    # ── States ───────────────────────────────────────────────────

    async def _settle_or_wait(self) -> ScheduledRun:
        """The turn's stream ended: it paused on the person, or it is over."""
        if (await self._state()) is ActivityState.WAITING:
            return await self._waiting()
        if not await self._follow_workflow():
            await self._finish(await self._from_history())
        return self._run

    async def _follow_workflow(self) -> bool:
        """Say whether the run's workflow works or waits; ``False`` once it is over.

        One that was put away has its own times to give up, or waits for a
        person's decision for as long as it takes: this run sets none.
        """
        state = self._workflow_state()
        if state not in _WORKING | _PUT_AWAY:
            return False
        outcome = RunOutcome.WAITING if state in _PUT_AWAY else RunOutcome.RUNNING
        if (self._run.outcome, self._run.give_up_at) != (outcome, None):
            await self._record(
                self._run.model_copy(update={"outcome": outcome, "give_up_at": None})
            )
        return True

    def _waiting_on(self) -> frozenset[str]:
        """The approvals the run's session waits on now."""
        runtime = self._orchestrator.pool.find(self._run.session_id)
        if runtime is None:
            return frozenset()
        hitl = runtime.backend.controllers.hitl
        return frozenset(r.requirement_id for m in hitl.waiting_messages() for r in m.requirements)

    def _asks_anew(self) -> bool:
        """A different approval than the one the wait began for: its wait starts again."""
        now = self._waiting_on()
        return bool(now) and self._asked is not None and now != self._asked

    async def _waiting(self) -> ScheduledRun:
        self._asked = self._waiting_on()
        give_up_at = _now() + self._wait
        await self._record(
            self._run.model_copy(update={"outcome": RunOutcome.WAITING, "give_up_at": give_up_at})
        )
        self._publish_give_up()
        return self._run

    def _publish_give_up(self) -> None:
        """Wake a suspended VM when a run waiting on the person is due to give up."""
        if self._run.outcome is RunOutcome.WAITING and self._run.give_up_at is not None:
            ActivityRegistry.shared().wake(
                self._holder, self._run.give_up_at, "a scheduled run's approval wait"
            )

    async def _give_up(self) -> None:
        hours = self._wait.total_seconds() / 3600
        reason = (
            f"Nobody answered this run's approval within {_duration(hours)}, so it gave up. "
            "The call it was waiting on was not run."
        )
        runtime = await self._runtime()
        await runtime.backend.cancel_run()
        await self._cancel_workflow(runtime)
        await self._show_notice(runtime, "This run gave up", reason)
        await self._finish(self._run.ended(RunOutcome.GAVE_UP, reason))

    async def _finish(self, run: ScheduledRun) -> None:
        """Record the run over, let go of its session, and tell the launcher."""
        await self._record(run)
        ActivityRegistry.shared().wake(self._holder, None)
        runtime = self._orchestrator.pool.find(run.session_id)
        if runtime is not None:
            runtime.release(self._holder)
        try:
            await self._on_settled(run)
        except Exception:
            logger.exception("after scheduled run %s settled", run.run_id)

    async def _cancel_workflow(self, runtime: SessionRuntime) -> None:
        """Stop the run's workflow, when it started one that is still live."""
        workflows = runtime.workflows
        if self._run.workflow_run_id and workflows is not None:
            await workflows.cancel(self._run.workflow_run_id, session=runtime.backend.session)

    async def _record(self, run: ScheduledRun) -> None:
        self._run = run
        await self._log.save(run)

    async def _state(self) -> ActivityState:
        runtime = await self._runtime()
        return runtime.backend.activity().state

    async def _runtime(self) -> SessionRuntime:
        """The run's session, loaded again if it was let go; held while the run lasts."""
        runtime = await self._orchestrator.open_session(self._run.session_id, self._project_dir)
        if not self._run.outcome.is_final:
            runtime.hold(self._holder)
        return runtime

    async def _from_history(self) -> ScheduledRun:
        """The run over, as its session's stored turns (or its workflow's record) tell it."""
        runtime = await self._runtime()
        if self._run.workflow_run_id:
            return self._from_workflow(runtime)
        db = runtime.backend.session.persistence.db
        turns: list[Any] = await RunHistory(db).top_level(self._run.session_id) if db else []
        input_tokens = sum(_metric(t, "input_tokens") for t in turns)
        output_tokens = sum(_metric(t, "output_tokens") for t in turns)
        counted = self._run.model_copy(
            update={"input_tokens": input_tokens, "output_tokens": output_tokens}
        )
        if not turns:
            return counted.ended(RunOutcome.FAILED, "The run did not start.")
        last = turns[-1]
        text = _content(last)
        if last.status == RunStatus.completed:
            note = f"{self._run.detail}\n\n" if self._run.clamped else ""
            return counted.ended(RunOutcome.SUCCEEDED, (note + text)[: self.DETAIL_CHARS])
        if last.status == RunStatus.cancelled:
            return counted.ended(RunOutcome.FAILED, "The run was stopped.")
        return counted.ended(RunOutcome.FAILED, text[: self.DETAIL_CHARS] or "The run failed.")

    def _from_workflow(self, runtime: SessionRuntime) -> ScheduledRun:
        """The run over, as its workflow run ended."""
        workflows = runtime.workflows
        try:
            if workflows is None:
                raise LookupError("no workflow runner")
            detail = workflows.read_run(
                session=runtime.backend.session, workflow_run_id=self._run.workflow_run_id
            )
        except LookupError:
            return self._run.ended(RunOutcome.FAILED, "The workflow's record could not be read.")
        if detail.state == "completed":
            result = detail.result
            text = result if isinstance(result, str) else json.dumps(result)
            return self._run.ended(RunOutcome.SUCCEEDED, text[: self.DETAIL_CHARS])
        why = detail.error or f"The workflow ended {detail.state}."
        return self._run.ended(RunOutcome.FAILED, why[: self.DETAIL_CHARS])

    async def _show_notice(self, runtime: SessionRuntime, title: str, text: str) -> None:
        """A notice in the run's session, for the person: shown live and kept with the chat."""
        spec = {
            "root": "notice",
            "elements": {
                "notice": {
                    "type": "Alert",
                    "props": {"tone": "warning", "title": title, "text": text},
                    "children": [],
                }
            },
        }
        card = VisualizationDeltaPayload(
            agent_path="scheduler",
            spec_id=f"scheduled-{self._run.run_id}",
            spec_json=json.dumps(spec),
            final=True,
            title=title,
            source="igni.scheduler",
        )
        await runtime.transport.send(
            msg.PushNotification(
                channel="orchestrate_event", payload=card.model_dump(by_alias=True)
            )
        )
        await runtime.backend.record_event(VisualizationDeltaDraft(payload=card))


def _now() -> datetime:
    return datetime.now(UTC)


def _metric(turn: Any, name: str) -> int:
    value = getattr(getattr(turn, "metrics", None), name, 0)
    return value if isinstance(value, int) else 0


def _content(turn: Any) -> str:
    content = getattr(turn, "content", None)
    return content.strip() if isinstance(content, str) else ""


def _duration(hours: float) -> str:
    if hours >= 1 and hours == int(hours):
        return f"{int(hours)} hour{'s' if hours != 1 else ''}"
    minutes = max(1, round(hours * 60))
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


__all__ = ["ScheduledRunSession"]
