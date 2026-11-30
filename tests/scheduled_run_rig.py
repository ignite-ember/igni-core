"""A backend as the app builds it, whose scheduled runs open real sessions of the pool."""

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
from igni_core.core.config.permission_eval.mode_policy import ModePolicy
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.hooks.bypass_judge import HarmJudge, HarmScore
from igni_core.core.scheduler.models import ScheduledTask, TaskStatus
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.scheduler.run_store import RunLog
from igni_core.core.scheduler.store import TaskStore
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


async def _calm(self: HarmJudge, text: str) -> HarmScore:
    return HarmScore(probability=0.0, question="destructive")


def calm_safety_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bypass's safety model, as one that finds nothing harmful: Auto's runs are the rules' alone."""
    monkeypatch.setattr(HarmJudge, "score", _calm)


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
        asked = [m for m in messages if m.role == "user"]
        twice = asked and "twice" in str(asked[-1].content)
        if twice and last.role == "tool" and last.tool_call_id == "shell-1":
            return _call("shell-2", "run_shell_command", command="touch again.txt")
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

    def __init__(self, tmp_path: Path, look_every: float = 0.05) -> None:
        self.look_every = look_every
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
                self.orchestrator, policy=lambda _dir: self.policy, look_every=self.look_every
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

        return await eventually(latest)

    async def status_of(self, task: ScheduledTask, status: TaskStatus) -> ScheduledTask:
        """The task, once its row stands at ``status``."""

        async def at() -> ScheduledTask | None:
            found = await self.tasks.get(task.id)
            return found if found is not None and found.status is status else None

        return await eventually(at)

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


async def eventually(probe: Callable[[], Any], timeout: float = 20) -> Any:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        found = await probe()
        if found:
            return found
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError("the condition never held")
        await asyncio.sleep(0.05)
