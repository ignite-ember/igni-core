"""An approval left waiting before a restart goes when the session comes back in a mode that allows it.

The main agent paused on a call that needs a person, and the backend
restarted. The new backend reads the approval back from the journal, and
the session starts in Auto because the VM's policy is ``sandbox`` now. A
waiting approval was released only by a mode *change*, and starting in
Auto is none, so the run waited for a person on a VM nobody watches. Now
the restored approvals the session's mode allows are released exactly as
a mode change would release them.

Two real backends over one project and one database; the main agent is a
real Agno agent with a scripted model.
"""

from __future__ import annotations

import asyncio
import gc
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from agno.agent import Agent
from agno.db.sqlite import AsyncSqliteDb
from agno.models.base import Model
from agno.models.message import Message
from agno.models.response import ModelResponse
from agno.tools import tool

from igni_core.backend.server import BackendServer
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.envelope import Standing
from tests.host_model_helpers import HostRig

SANDBOX = ApprovalsPolicy(mode=ApprovalsMode.SANDBOX, set_on="app abb-qa")


@pytest.fixture(autouse=True)
def _no_stray_policy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


class ScriptedModel(Model):
    """Calls ``deploy`` once, then says what it returned."""

    def __init__(self) -> None:
        super().__init__(id="scripted", provider="test")

    def _answer(self, messages: list[Message]) -> ModelResponse:
        results = [str(m.content) for m in messages if m.role == "tool"]
        if results:
            response = ModelResponse(content="Done: " + "; ".join(results))
        else:
            call = {"name": "deploy", "arguments": json.dumps({"target": "prod"})}
            response = ModelResponse(
                tool_calls=[{"id": "call-deploy", "type": "function", "function": call}]
            )
        response.role = "assistant"
        return response

    async def ainvoke_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ModelResponse]:
        yield self._answer(kwargs["messages"])

    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        return self._answer(kwargs["messages"])

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:  # pragma: no cover
        raise NotImplementedError

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response


class Rig(HostRig):
    """One backend over the project, its main agent able to deploy."""

    def __init__(self, tmp_path: Path, calls: list[str], resume: str | None = None) -> None:
        super().__init__(tmp_path)

        @tool(requires_confirmation=True)
        def deploy(target: str) -> str:
            """Deploy to a target."""
            calls.append(f"deploy {target}")
            return f"deployed {target}"

        backend = BackendServer(
            SettingsLoader.load(project_dir=self.project),
            project_dir=self.project,
            resume_session_id=resume,
        )
        backend._session.main_team = Agent(  # type: ignore[assignment]
            name="igni",
            model=ScriptedModel(),
            tools=[deploy],
            db=AsyncSqliteDb(db_file=str(tmp_path / "agno.db"), session_table="ember_sessions"),
            session_id=backend.session_id,
        )
        self.backend = backend
        self.session = backend  # type: ignore[assignment]

    def waiting(self) -> list[str]:
        hitl = self.backend.controllers.hitl
        return [r.requirement_id for m in hitl.waiting_messages() for r in m.requirements]

    async def until(self, done: Any) -> None:
        for _ in range(300):
            if done():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("it never happened")


async def _wind_down(*rigs: Rig) -> None:
    """Shut the backends down, let what they left going finish, end what never will, close their databases."""
    for rig in rigs:
        await rig.stop()
        await rig.backend.shutdown()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while pending := [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]:
        if loop.time() >= deadline:
            # A paused run's relays wait for an answer that never comes.
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            break
        await asyncio.wait(pending, timeout=0.1)
    for rig in rigs:
        await rig.backend._session.main_team.db.close()


async def _left_waiting(tmp_path: Path, calls: list[str]) -> Rig:
    """A backend whose main agent's run waits on a deploy, then is gone; its session id."""
    first = await Rig(tmp_path, calls).start()
    message = msg.UserMessage(id="m-1", text="ship it")
    message.mark_from("ws-1", Standing.WINDOW)
    assert first.orchestrator is not None
    await first.orchestrator.dispatch(message)
    await first.settle()
    assert len(first.waiting()) == 1, "the run waits on the person"
    return first


async def test_a_session_that_comes_back_in_auto_runs_what_was_waiting(tmp_path: Path) -> None:
    calls: list[str] = []
    first = await _left_waiting(tmp_path, calls)
    ApprovalsInEffect.publish(SANDBOX, None)

    second = await Rig(tmp_path, calls, resume=first.backend.session_id).start()
    try:
        await second.until(lambda: calls == ["deploy prod"])
        await second.until(lambda: second.waiting() == [])
    finally:
        await _wind_down(first, second)


async def test_a_session_that_comes_back_asking_still_waits_for_the_person(
    tmp_path: Path,
) -> None:
    calls: list[str] = []
    first = await _left_waiting(tmp_path, calls)

    second = await Rig(tmp_path, calls, resume=first.backend.session_id).start()
    try:
        await asyncio.sleep(0.2)
        assert calls == []
        assert len(second.waiting()) == 1
    finally:
        await _wind_down(first, second)


async def test_a_backend_that_was_shut_down_no_longer_follows_the_policy(tmp_path: Path) -> None:
    """An evicted session lingers until collected; a policy then must not start its run again."""
    calls: list[str] = []
    first = await _left_waiting(tmp_path, calls)
    await first.backend.shutdown()
    try:
        ApprovalsInEffect.publish(SANDBOX, None)
        await asyncio.sleep(0.2)

        assert calls == [], "nothing runs on a backend that was shut down"
        assert first.backend.session.permission_mode_value == "default"
    finally:
        await _wind_down(first)
    gc.collect()
