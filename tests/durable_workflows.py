"""A project whose durable workflows run for real, and an igni that can die under them.

:class:`Project` is what outlives a process: the database, the workflow files
and the chat's stored events. :class:`Igni` is one process over it: the real
runner, the real Node runtime and the real store, with an agent and a tool the
test answers for. :meth:`Igni.dies` ends it as a kill would: nothing is
cancelled in order, and nothing more is written.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from agno.tools.toolkit import Toolkit

from igni_core.backend.schemas_workflow_events import WorkflowEventRecord
from igni_core.backend.schemas_workflow_runs import WorkflowRunDetail
from igni_core.backend.schemas_workflow_waits import WorkflowAnswerRequest
from igni_core.backend.schemas_workflows import WorkflowRunRequest
from igni_core.backend.workflow_keeper import WorkflowKeeper
from igni_core.backend.workflow_runner import WorkflowRunner
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.config.permission_eval.schemas import PermissionDecision
from igni_core.core.db.database import Database
from igni_core.core.db.scope import StorageScope, Tenant
from igni_core.core.db.urls import DatabaseUrl
from igni_core.core.session.event_log import SessionEventLog
from igni_core.core.session.event_log_schema import WorkflowEventDraft
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.workflows.owner import AbandonedRuns
from igni_core.core.workflows.store import WorkflowStore

#: What answers a prompt: the text, an exception to raise, or a coroutine function to await.
Answer = str | Exception | Callable[[], Awaitable[str]]


class Work:
    """Every agent and tool call that was really made, in all the ignis of a test."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.run_ids: list[str] = []
        self.tool_calls: list[dict[str, Any]] = []
        self.answers: dict[str, Answer] = {}
        self.deleted_runs: list[str] = []

    async def arun(self, prompt: str, *, stream: bool, session_id: str, run_id: str = "") -> str:
        self.prompts.append(prompt)
        self.run_ids.append(run_id)
        answer = self.answers.get(prompt, f"<{prompt}>")
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else await answer()

    async def delete_runs(self, run_ids: list[str]) -> None:
        self.deleted_runs += run_ids

    async def file(self, **kwargs: Any) -> str:
        self.tool_calls.append(kwargs)
        return "filed"


async def never() -> str:
    """Work that is still going when igni dies."""
    await asyncio.Event().wait()
    return ""


class Chat:
    """The session a workflow runs in, over the events the project stored for it."""

    def __init__(self, session_id: str, work: Work, stored: list[Any]) -> None:
        self.session_id = session_id
        self.event_log_store = SessionEventLog()
        self.event_log_store._events = stored  # noqa: SLF001 — what a reopened chat reads back
        self.startup = SimpleNamespace(ensure_mcp=self._ready)
        self.sub_agent_hitl = SubAgentHITLCoordinator()
        self.tool_audit = None
        self.settings = MagicMock()
        self.permission_evaluator = SimpleNamespace(
            evaluate_outcome=lambda name, args: SimpleNamespace(decision=PermissionDecision.ALLOW)
        )
        tools = Toolkit(name="records")
        tools.register(work.file, name="mcp_records_file")
        self.main_team = SimpleNamespace(
            arun=work.arun, tools=[tools], db=SimpleNamespace(delete_runs=work.delete_runs)
        )

    async def _ready(self) -> None:
        return None

    async def append_event(self, draft: WorkflowEventDraft) -> Any:
        return await self.event_log_store.append(draft)

    @property
    def event_log(self) -> list[Any]:
        return self.event_log_store.events

    async def refresh_group_for_step(self) -> None:
        return None


class Project:
    """What stays when igni goes."""

    def __init__(self, url: DatabaseUrl, folder: Path) -> None:
        # Each test's own project: the PostgreSQL database is the whole run's.
        self.scope = StorageScope.for_tenant(
            Tenant(org="acme", producer="ana"), project=uuid.uuid4().hex
        )
        self.url = url
        self.folder = folder
        self.work = Work()
        #: How many seconds the wall clock is ahead: a VM that slept, or a night gone by.
        self.ahead = 0.0
        self.events: dict[str, list[Any]] = {}
        self.workflows = folder / ".igni" / "workflows"
        self.workflows.mkdir(parents=True)

    def script(self, name: str, body: str, *, meta: str = "durable: true") -> None:
        (self.workflows / f"{name}.mjs").write_text(
            f"export const meta = {{ name: '{name}', {meta} }}\n{body}\n"
        )

    def store(self) -> WorkflowStore:
        return WorkflowStore(
            Database(self.url, scope=self.scope), clock=lambda: time.time() + self.ahead
        )

    def igni(self, *, gate: RunGate | None = None) -> Igni:
        return Igni(self, gate or RunGate())


class Igni:
    """One igni process over the project, as far as its workflows go."""

    def __init__(self, project: Project, gate: RunGate) -> None:
        self.project = project
        self.push = MagicMock()
        self.store = project.store()
        self.runner = WorkflowRunner.for_project(
            project_dir=project.folder, push=self.push, gate=gate, store=self.store
        )
        self._chats: dict[str, Chat] = {}
        self._runtimes: list[Any] = []
        pool = SimpleNamespace(
            runtimes=self._runtimes,
            get_or_create=self._open,
            watch_deletions=lambda watcher: None,
        )
        self.keeper = WorkflowKeeper(
            store=self.store,
            orchestrator=SimpleNamespace(pool=pool),  # type: ignore[arg-type]
            abandoned=lambda store: AbandonedRuns(same_machine=True),
        )

    def chat(self, session_id: str = "s-1") -> Any:
        if session_id not in self._chats:
            stored = self.project.events.setdefault(session_id, [])
            chat = self._chats[session_id] = Chat(session_id, self.project.work, stored)
            self._runtimes.append(
                SimpleNamespace(workflows=self.runner, backend=SimpleNamespace(session=chat))
            )
        return self._chats[session_id]

    async def _open(self, session_id: str) -> Any:
        chat = self.chat(session_id)
        return next(r for r in self._runtimes if r.backend.session is chat)

    async def start(self, name: str, **request: Any) -> str:
        started = await self.runner.run(
            request=WorkflowRunRequest(name=name, **request), session=self.chat()
        )
        assert started.ok, started.reason
        return started.workflow_run_id

    def read(self, run_id: str) -> WorkflowRunDetail:
        return self.runner.read_run(session=self.chat(), workflow_run_id=run_id)

    def records(self, run_id: str) -> list[WorkflowEventRecord]:
        return [e.payload for e in self.chat().event_log if e.payload.workflow_run_id == run_id]

    async def answers(
        self, run_id: str, key: str, option: str, comment: str = "", *, by: str = "ana"
    ) -> None:
        await self.runner.answer(
            request=WorkflowAnswerRequest(
                workflow_run_id=run_id, key=key, option=option, comment=comment
            ),
            session=self.chat(),
            by=by,
        )

    async def asked(self, *keys: str) -> None:
        """Until exactly these questions and times are waited for."""
        for _ in range(1000):
            if sorted(w.key for w in await self.runner.waits(session=self.chat())) == sorted(keys):
                return
            await asyncio.sleep(0.01)
        pytest.fail(f"{keys} were not asked")

    async def reaches(self, run_id: str, state: str) -> WorkflowRunDetail:
        """The run once it stands at ``state`` and no process works on it."""
        await until(lambda: self.read(run_id).state == state and not self.runner.works_on(run_id))
        return self.read(run_id)

    async def rests(self, run_id: str) -> WorkflowRunDetail:
        """The run once no process works on it."""
        await until(lambda: not self.runner.works_on(run_id))
        return self.read(run_id)

    async def dies(self) -> None:
        """As a kill: the runs' processes and tasks are gone, and nobody wrote why."""
        registry = self.runner._registry  # noqa: SLF001 — a kill goes through no method
        tasks: list[asyncio.Future[Any]] = list(registry._supervisors.values())  # noqa: SLF001
        for run in registry.live():
            timer = [run._park_timer] if run._park_timer is not None else []  # noqa: SLF001
            tasks += [run._drain_task, *timer, *run._answers]  # type: ignore[list-item]  # noqa: SLF001
        for task in tasks:
            task.cancel()
        for run in registry.live():
            with contextlib.suppress(ProcessLookupError):
                run._process._proc.kill()  # noqa: SLF001
            await run._process.wait()  # noqa: SLF001
        await asyncio.gather(*tasks, return_exceptions=True)


async def until(condition: Callable[[], Any], *, seconds: float = 10.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    pytest.fail("condition not reached")
