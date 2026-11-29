"""A scheduled task runs in a session of its own, which the person can watch and answer.

The owner's decisions (2026-11-29), each pinned here against the backend the
app builds — the orchestrator, the pool's real session factory, real
:class:`BackendServer` sessions with their agent, tools, approvals and
database; only the language model is a script:

* every run opens its own session, titled ``<task> · <day> <month> <time>``,
  tagged with the task and its fire time, streamed to every window like a
  turn and kept; the person's open chat is never touched or blocked;
* a run that needs an approval pauses there and waits for the person; one
  nobody answers gives up after the wait, saying why in its session;
* a task keeps the sessions of its last runs only, and a line for every run;
* the run's mode is the task's — Ask pauses, Auto runs what would ask,
  Strict refuses it — held at fire time to the organisation's policy;
* the scheduler's pushes carry the run's session.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from agno.metrics import MessageMetrics
from agno.models.base import Model
from agno.models.message import Message
from agno.models.response import ModelResponse

from igni_core.backend.login_coordinator import LoginCoordinator
from igni_core.backend.pool_scheduled_runs import PoolScheduledRuns
from igni_core.backend.pool_wiring import PoolWiring
from igni_core.backend.push_bridge import PushNotificationBridge
from igni_core.backend.rpc_router import RpcRouter
from igni_core.backend.schemas_pool import ProjectDirs
from igni_core.backend.server import BackendServer
from igni_core.backend.session_orchestrator import SessionOrchestrator
from igni_core.backend.session_pool import SessionRuntime
from igni_core.backend.session_runtime_factory import BootRuntime
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.permission_eval.mode_policy import ModePolicy
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.scheduler.models import ScheduledTask, TaskStatus
from igni_core.core.scheduler.prompt import wrap_scheduled_prompt
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.scheduler.run_store import RunLog
from igni_core.core.scheduler.store import TaskStore
from igni_core.core.session.event_log_schema import VisualizationDeltaPayload
from igni_core.core.tools.process_supervisor_locator import SupervisorLocator
from igni_core.extensions.registry import ExtensionRegistry
from igni_core.extensions.rpc import ExtensionRpc
from igni_core.extensions.store import ExtensionStore
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.enums import PushChannel
from igni_core.protocol.schemas.envelope import Standing
from tests.host_model_helpers import CapturingTransport
from tests.shared_tables import SharedTables

REPORT = "Report: all green."


class Brain:
    """The scripted model: a prompt naming ``deploy`` touches a file through the shell.

    In Ask that call waits on an approval, in Auto it runs, in Strict it is
    refused. ``hold`` keeps the next scheduled answer until released.
    """

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.release = asyncio.Event()
        self.release.set()
        self.holding = asyncio.Event()

    def hold(self) -> None:
        self.release.clear()
        self.holding.clear()

    async def answer(self, messages: list[Message]) -> ModelResponse:
        last = messages[-1]
        if last.role == "user" and "Title:" in str(last.content):
            return ModelResponse(role="assistant", content="A title")
        if last.role == "user":
            text = str(last.content)
            self.prompts.append(text)
            if "<scheduled-run>" in text and "slowly" in text:
                self.holding.set()
                await self.release.wait()
            if "deploy" in text:
                return _call("shell-1", "run_shell_command", command="touch deployed.txt")
            if "<scheduled-run>" in text:
                return _said(REPORT)
            return _said("Hello from the chat.")
        if last.role == "tool" and str(last.content).startswith("Blocked:"):
            return _said("Not run.")
        return _said("Deployed.")


def _said(text: str) -> ModelResponse:
    return ModelResponse(
        role="assistant",
        content=text,
        response_usage=MessageMetrics(input_tokens=120, output_tokens=8, total_tokens=128),
    )


def _call(call_id: str, name: str, **arguments: Any) -> ModelResponse:
    return ModelResponse(
        role="assistant",
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
        response_usage=MessageMetrics(input_tokens=100, output_tokens=5, total_tokens=105),
    )


class ScriptedModel(Model):
    def __init__(self, brain: Brain) -> None:
        super().__init__(id="scripted", provider="test")
        self._brain = brain

    async def ainvoke_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ModelResponse]:
        yield await self._brain.answer(kwargs["messages"])

    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        return await self._brain.answer(kwargs["messages"])

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:  # pragma: no cover
        raise NotImplementedError

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response


class Rig:
    """The app's orchestrator over a real boot session, whose pool makes real sessions."""

    def __init__(self, tmp_path: Path) -> None:
        self.project = tmp_path / "project"
        self.project.mkdir(parents=True, exist_ok=True)
        self.windows = CapturingTransport()
        self.settings = SettingsLoader.load(project_dir=self.project)
        self.settings.scheduler.poll_interval = 1
        self.backend = BackendServer(self.settings, project_dir=self.project)
        self.policy: ModePolicy | None = None
        self.orchestrator: SessionOrchestrator | None = None
        self.tasks = TaskStore(project_dir=self.project)
        self.log = RunLog(project_dir=self.project)

    async def start(self) -> Rig:
        queue = self.backend.message_queue
        assert queue is not None
        self.backend.wire_queue_hook(queue)
        loop = asyncio.get_running_loop()
        push = PushNotificationBridge(transport=self.windows, loop=loop, queue=queue)
        login = LoginCoordinator(backend=self.backend, push_bridge=push)
        extensions = ExtensionRpc(ExtensionRegistry())
        store = ExtensionStore()
        router = RpcRouter(
            backend=self.backend,
            login=login,
            push=push,
            extensions=extensions,
            extension_store=store,
        )
        tables = SharedTables(extensions=extensions)
        self.orchestrator = SessionOrchestrator.start(
            boot=BootRuntime(
                backend=self.backend, rpc_table=router.build_table(), router=router, queue=queue
            ),
            wiring=PoolWiring(
                transport=self.windows,
                push_bridge=push,
                login=login,
                supervisors=SupervisorLocator(self.backend.supervisor),
                gate=self.backend.gate,
                contributions=tables.contributions,
                prompt_loader=tables.prompt_loader,
                tool_hints=tables.tool_hints,
                extensions=tables.extensions,
                extension_store=store,
            ),
            settings=self.settings,
            dirs=ProjectDirs(project_dir=self.project),
        )
        push.bind_scheduled_runs(
            PoolScheduledRuns.factory(
                self.orchestrator, policy=lambda _dir: self.policy, look_every=0.05
            )
        )
        push.start_scheduler(self.backend)
        return self

    async def stop(self) -> None:
        await self.backend.controllers.loop.scheduler.stop()
        assert self.orchestrator is not None
        pending = self.orchestrator.in_flight.pending()
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await self.orchestrator.pool.shutdown()

    def send(self, message: msg.Message) -> asyncio.Task[None]:
        """Sent from igni's window, handled in the background as the serve loop does."""
        message.mark_from("ws-1", Standing.WINDOW)
        assert self.orchestrator is not None
        return self.orchestrator.spawn_dispatch(message)

    async def schedule(
        self,
        description: str,
        *,
        mode: TaskRunMode = TaskRunMode.ASK,
        recurrence: str = "",
        series_id: str = "",
    ) -> ScheduledTask:
        task = ScheduledTask.new(
            description,
            datetime.now() - timedelta(seconds=1),
            recurrence,
            permission_mode=mode,
            series_id=series_id,
        )
        await self.tasks.add(task)
        return task

    async def run_of(self, task: ScheduledTask, *outcomes: RunOutcome) -> ScheduledRun:
        """The task's latest run, once it stands at one of ``outcomes``."""
        wanted = outcomes or (RunOutcome.SUCCEEDED,)

        async def latest() -> ScheduledRun | None:
            runs = [
                r for r in await self.log.for_task(task.series_id) if r.occurrence_id == task.id
            ]
            return runs[0] if runs and runs[0].outcome in wanted else None

        return await _eventually(latest)

    def runtime(self, session_id: str) -> SessionRuntime:
        assert self.orchestrator is not None
        runtime = self.orchestrator.pool.find(session_id)
        assert runtime is not None, f"session {session_id} is not loaded"
        return runtime

    def waiting(self, session_id: str) -> list[str]:
        hitl = self.runtime(session_id).backend.controllers.hitl
        return [r.requirement_id for m in hitl.waiting_messages() for r in m.requirements]

    def sent_in(self, session_id: str) -> list[msg.Message]:
        return [m for m in self.windows.sent if m.session_id == session_id]

    def pushes(self, channel: PushChannel) -> list[dict[str, Any]]:
        return [
            m.payload
            for m in self.windows.sent
            if isinstance(m, msg.PushNotification) and m.channel == channel
        ]

    async def stored_runs(self, backend: Any, session_id: str) -> list[Any]:
        found = await backend.session.persistence.db.get_runs(
            session_id=session_id, deserialize=True
        )
        runs = found[0] if isinstance(found, tuple) else found
        return [r for r in runs or [] if r.parent_run_id is None]


async def _eventually(probe: Callable[[], Any], timeout: float = 20) -> Any:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        found = await probe()
        if found:
            return found
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError("the condition never held")
        await asyncio.sleep(0.05)


@pytest.fixture
def brain(monkeypatch) -> Brain:
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    return brain


@pytest.fixture
async def rig(tmp_path: Path, brain: Brain):
    rig = await Rig(tmp_path).start()
    try:
        yield rig
    finally:
        await rig.stop()


# ── A chat per run ───────────────────────────────────────────────


async def test_a_run_opens_its_own_session_titled_and_tagged_with_its_task(rig: Rig) -> None:
    task = await rig.schedule("Check the nightly build\nand report")

    run = await rig.run_of(task)

    assert run.session_id and run.session_id != rig.backend.session_id
    wall = task.zone.to_wall(run.fired_at)
    assert run.title == f"Check the nightly build · {wall.day} {wall:%b %H:%M}"
    listed = {s.session_id: s for s in (await rig.backend.list_sessions()).sessions}
    entry = listed[run.session_id]
    assert entry.name == run.title
    assert entry.scheduled_task_id == task.series_id
    assert entry.scheduled_fired_at == run.fired_at.isoformat()
    assert (await rig.tasks.get(task.id)).status is TaskStatus.completed  # type: ignore[union-attr]


async def test_a_run_never_touches_or_blocks_the_open_chat(rig: Rig, brain: Brain) -> None:
    await asyncio.wait_for(rig.send(msg.UserMessage(id="m-1", text="hi there")), 20)
    before = await rig.stored_runs(rig.backend, rig.backend.session_id)

    brain.hold()
    task = await rig.schedule("Summarise the logs slowly")
    await asyncio.wait_for(brain.holding.wait(), 20)
    # The run is working; the person's chat answers meanwhile.
    await asyncio.wait_for(rig.send(msg.UserMessage(id="m-2", text="still there?")), 20)
    brain.release.set()
    run = await rig.run_of(task)

    after = await rig.stored_runs(rig.backend, rig.backend.session_id)
    assert len(after) == len(before) + 1, "only the person's own message went in"
    asked = [m.content for r in after for m in r.messages or [] if m.role == "user"]
    assert all("<scheduled-run>" not in str(a) for a in asked), "no scheduled prompt in the chat"
    assert rig.backend.session_id != run.session_id
    assert not [
        m
        for m in rig.sent_in(rig.backend.session_id)
        if isinstance(m, msg.UserMessageReceived) and m.scheduled_task_id
    ]


async def test_the_run_is_streamed_to_the_windows_and_kept_in_its_session(rig: Rig) -> None:
    task = await rig.schedule("Check the nightly build")

    run = await rig.run_of(task)

    sent = rig.sent_in(run.session_id)
    echo = [m for m in sent if isinstance(m, msg.UserMessageReceived)]
    assert [(e.text, e.scheduled_task_id) for e in echo] == [
        ("Check the nightly build", task.series_id)
    ]
    assert any(isinstance(m, msg.RunStarted) for m in sent), "streamed live"
    assert any(isinstance(m, msg.RunCompleted) for m in sent)
    stored = await rig.stored_runs(rig.runtime(run.session_id).backend, run.session_id)
    assert len(stored) == 1
    # The task's prompt, wrapped as it always was, as the session's turn: the
    # turn path puts its usual datetime line before it.
    prompt = stored[0].input.input_content
    assert prompt.endswith("\n" + wrap_scheduled_prompt("Check the nightly build"))
    assert prompt.startswith("<system-context>Current datetime: ")
    assert stored[0].content == REPORT
    assert run.detail == REPORT
    assert run.input_tokens > 0 and run.output_tokens > 0
    assert run.duration_seconds > 0
    assert run.ended_at is not None


async def test_the_pushes_carry_the_run_s_session(rig: Rig) -> None:
    task = await rig.schedule("Check the nightly build")

    run = await rig.run_of(task)

    started = await _eventually(lambda: _async(rig.pushes(PushChannel.SCHEDULER_STARTED)))
    completed = await _eventually(lambda: _async(rig.pushes(PushChannel.SCHEDULER_COMPLETED)))
    assert started == [
        {
            "task_id": task.id,
            "description": "Check the nightly build",
            "session_id": run.session_id,
            "run_id": run.run_id,
            "fired_at": run.fired_at.isoformat(),
        }
    ]
    assert completed == [
        {
            "task_id": task.id,
            "description": "Check the nightly build",
            "result": REPORT,
            "session_id": run.session_id,
            "run_id": run.run_id,
            "outcome": "succeeded",
        }
    ]


async def _async(value: Any) -> Any:
    return value


# ── Approvals pause and ask ──────────────────────────────────────


async def test_an_approval_pauses_the_run_and_answering_it_finishes_the_run(rig: Rig) -> None:
    task = await rig.schedule("deploy the site", recurrence="every 1 days")

    waiting = await rig.run_of(task, RunOutcome.WAITING)
    (requirement_id,) = rig.waiting(waiting.session_id)
    assert waiting.give_up_at is not None
    assert not (rig.project / "deployed.txt").exists()
    assert (await rig.tasks.get(task.id)).status is TaskStatus.running  # type: ignore[union-attr]
    nxt = [t for t in await rig.tasks.get_all() if t.id != task.id]
    assert [t.series_id for t in nxt] == [task.series_id], "the schedule did not wait"
    listed = {s.session_id: s for s in (await rig.backend.list_sessions()).sessions}
    assert listed[waiting.session_id].has_paused_run

    answer = msg.HITLResponse(
        id="h-1", requirement_id=requirement_id, action="confirm", session_id=waiting.session_id
    )
    await asyncio.wait_for(rig.send(answer), 20)

    done = await rig.run_of(task)
    assert (rig.project / "deployed.txt").exists()
    assert done.detail == "Deployed."
    assert done.session_id == waiting.session_id
    assert (await rig.tasks.get(task.id)).status is TaskStatus.completed  # type: ignore[union-attr]


async def test_a_run_nobody_answers_gives_up_and_says_why_in_its_session(rig: Rig) -> None:
    rig.settings.scheduler.approval_wait_hours = 0.3 / 3600
    task = await rig.schedule("deploy the site")

    gave_up = await rig.run_of(task, RunOutcome.GAVE_UP)

    assert "Nobody answered" in gave_up.detail and "gave up" in gave_up.detail
    assert not (rig.project / "deployed.txt").exists()
    assert rig.waiting(gave_up.session_id) == [], "its approval went with it"
    backend = rig.runtime(gave_up.session_id).backend
    notices = [
        e.payload
        for e in backend.session_events("visualization_delta")
        if isinstance(e.payload, VisualizationDeltaPayload)
    ]
    assert [n.title for n in notices] == ["This run gave up"]
    assert "Nobody answered" in notices[0].spec_json
    failed = await rig.tasks.get(task.id)
    assert failed is not None and failed.status is TaskStatus.failed
    assert failed.error == gave_up.detail


# ── Retention ────────────────────────────────────────────────────


async def test_a_task_keeps_its_last_runs_sessions_and_a_line_for_every_run(rig: Rig) -> None:
    rig.settings.scheduler.keep_runs = 2
    first = await rig.schedule("Check the nightly build")
    await rig.run_of(first)
    occurrences = [first]
    for _ in range(3):
        nxt = await rig.schedule("Check the nightly build", series_id=first.series_id)
        await rig.run_of(nxt)
        occurrences.append(nxt)

    async def pruned() -> list[ScheduledRun] | None:
        runs = await rig.log.for_task(first.series_id)
        return runs if sum(r.session_deleted for r in runs) == 2 else None

    runs = await _eventually(pruned)
    assert len(runs) == 4, "a line for every run"
    assert [r.session_deleted for r in runs] == [False, False, True, True], "newest first"
    listed = {s.session_id for s in (await rig.backend.list_sessions()).sessions}
    assert {r.session_id for r in runs[:2]} <= listed
    assert not {r.session_id for r in runs[2:]} & listed
    assert all(r.outcome is RunOutcome.SUCCEEDED for r in runs)


# ── The run mode ─────────────────────────────────────────────────


async def test_auto_runs_a_call_that_would_ask(rig: Rig) -> None:
    task = await rig.schedule("deploy the site", mode=TaskRunMode.AUTO)

    run = await rig.run_of(task)

    assert (rig.project / "deployed.txt").exists()
    assert (run.effective_mode, run.clamped) == ("bypassPermissions", False)
    assert run.detail == "Deployed."


async def test_strict_refuses_a_call_that_would_ask(rig: Rig) -> None:
    task = await rig.schedule("deploy the site", mode=TaskRunMode.STRICT)

    run = await rig.run_of(task)

    assert not (rig.project / "deployed.txt").exists()
    assert (run.effective_mode, run.detail) == ("dontAsk", "Not run.")
    assert rig.waiting(run.session_id) == [], "nothing was asked"


async def test_ask_pauses_on_the_call(rig: Rig) -> None:
    task = await rig.schedule("deploy the site", mode=TaskRunMode.ASK)

    run = await rig.run_of(task, RunOutcome.WAITING)

    assert run.effective_mode == "default"
    assert len(rig.waiting(run.session_id)) == 1


async def test_the_policy_at_fire_time_holds_auto_back(rig: Rig) -> None:
    rig.policy = ModePolicy(allow_bypass=False, bypass_source="group policy")
    task = await rig.schedule("deploy the site", mode=TaskRunMode.AUTO)

    run = await rig.run_of(task, RunOutcome.WAITING)

    assert (run.mode, run.effective_mode, run.clamped) == (TaskRunMode.AUTO, "default", True)
    assert "does not allow Auto" in run.detail and "ran as Ask" in run.detail
    assert not (rig.project / "deployed.txt").exists(), "it asks instead"
    stored = await rig.tasks.get(task.id)
    assert stored is not None and stored.permission_mode is TaskRunMode.AUTO, "the task keeps it"


async def test_a_run_mode_set_after_the_fact_is_the_next_run_s(rig: Rig) -> None:
    task = await rig.schedule("deploy the site", recurrence="every 1 days")
    waiting = await rig.run_of(task, RunOutcome.WAITING)
    (nxt,) = [t for t in await rig.tasks.get_all() if t.id != task.id]

    answered = await rig.backend.controllers.loop.scheduler.set_mode(task.id, TaskRunMode.STRICT)

    assert answered.permission_mode is TaskRunMode.STRICT
    (still,) = await rig.log.for_task(task.series_id)
    assert still.effective_mode == "default", "the run already going keeps the mode it began in"
    assert (await rig.tasks.get(nxt.id)).permission_mode is TaskRunMode.STRICT  # type: ignore[union-attr]
    runs = await rig.backend.controllers.loop.scheduler.runs_of(nxt.id)
    assert [r.run_id for r in runs] == [waiting.run_id], "listed under the series"
