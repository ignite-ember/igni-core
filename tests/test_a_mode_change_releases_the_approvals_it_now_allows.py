"""Switching to Auto lets the approvals already waiting run.

A team's members waited on shell commands; the person switched the
session to Auto (``/bypass``) and nothing happened: the new mode was
only consulted for the next call, so the requests already on screen
kept the team waiting until the turn's clock killed it (igni-core
1.0.16). A mode change now settles every waiting sub-agent request
under the new policy: what it allows is confirmed and released as an
answer would be, and every window is told the request is resolved.
What it refuses or would still ask about stays for the person — a mode
change only releases — and a safety-check question is never touched.

A real backend, its session's mode coordinator and its sub-agent
coordinator; the team is the real stream handler over a scripted run.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

import pytest
from agno.models.response import ToolExecution
from agno.run import team as team_ev
from agno.run.requirement import RunRequirement

from igni_core.backend.server import BackendServer
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.session.tool_approval import GuardRequirement, GuardToolExecution
from igni_core.core.tools.orchestrate_registry import SubAgentRegistry
from igni_core.core.tools.orchestrate_stream_context import StreamContext, StreamSinks
from igni_core.core.tools.orchestrate_team_stream import TeamStreamHandler
from igni_core.protocol import messages as msg


def _shell(member: str, command: str) -> RunRequirement:
    requirement = RunRequirement(
        tool_execution=ToolExecution(
            tool_name="run_shell_command",
            tool_args={"command": command},
            tool_call_id=f"c-{member}",
            requires_confirmation=True,
        )
    )
    requirement.member_agent_name = member
    return requirement


class _Runnable:
    def __init__(self, reqs: list[RunRequirement]) -> None:
        self._reqs = reqs
        self.continued: list[dict[str, Any]] = []

    def arun(self, task: str, *, stream: bool = True, stream_events: bool = False) -> Any:
        return self._play(
            team_ev.RunPausedEvent(run_id="team-run", session_id="s", requirements=self._reqs)
        )

    def acontinue_run(self, run_response: Any = None, **kwargs: Any) -> Any:
        self.continued.append(kwargs)
        return self._play(team_ev.RunCompletedEvent(content="done"))

    @staticmethod
    async def _play(event: Any) -> Any:
        yield event

    async def aget_run_output(self, *, run_id: str, session_id: str) -> Any:
        return None

    async def aget_last_run_output(self, *, session_id: str) -> Any:
        return None


class _Rig:
    """A backend whose sub-agent coordinator a team waits on."""

    def __init__(self, project: Path) -> None:
        self.backend = BackendServer(SettingsLoader.load(project_dir=project), project_dir=project)
        self.coordinator = self.backend._session.sub_agent_hitl
        self.sent: list[msg.Message] = []
        self.backend.controllers.runs.stream_to(self._send)

    async def _send(self, message: msg.Message) -> None:
        self.sent.append(message)

    async def waiting_team(self, *reqs: RunRequirement) -> tuple[asyncio.Task[Any], _Runnable]:
        """A team paused on ``reqs``, waiting on the person."""
        runnable = _Runnable(list(reqs))
        handler = TeamStreamHandler(
            StreamContext(
                runnable=runnable,
                task="review it",
                agent_path=["review-team"],
                card_id="",
                sinks=StreamSinks(
                    on_progress=lambda _event: None,
                    event_appender=None,
                    hitl_coordinator=self.coordinator,
                    subagent_registry=SubAgentRegistry(),
                ),
            )
        )
        running = asyncio.create_task(handler.run())
        for _ in range(200):
            if self.coordinator.waiting_count:
                break
            await asyncio.sleep(0.01)
        assert self.coordinator.waiting_count, "the team waits on the person"
        return running, runnable

    def waiting_ids(self) -> list[str]:
        return [
            r.requirement_id for p in self.coordinator.waiting_requests() for r in p.requirements
        ]

    async def resolved(self) -> list[str]:
        """The requests every window was told are resolved, once the sends have gone."""
        for _ in range(5):
            await asyncio.sleep(0.01)
        return [m.requirement_id for m in self.sent if isinstance(m, msg.RequirementResolved)]


async def _stop(running: asyncio.Task[Any]) -> None:
    running.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await running


@pytest.fixture
def rig(tmp_path: Path) -> _Rig:
    return _Rig(tmp_path)


async def test_switching_to_auto_releases_every_waiting_request_and_closes_its_banner(
    rig: _Rig,
) -> None:
    reqs = [_shell("security", "make audit"), _shell("tests", "make test")]
    running, runnable = await rig.waiting_team(*reqs)
    asked = rig.waiting_ids()
    assert len(asked) == 2

    switch = rig.backend._session.mode.set_permission_mode("bypassPermissions")

    assert switch.changed
    await asyncio.wait_for(running, 5)
    assert all(r.confirmation is True for r in reqs)
    (continued,) = runnable.continued
    assert continued["requirements"] == reqs
    assert sorted(await rig.resolved()) == sorted(asked)
    assert rig.waiting_ids() == []


async def test_a_stricter_mode_releases_only_what_it_allows(rig: _Rig) -> None:
    listing, deploy = _shell("tests", "ls"), _shell("security", "make deploy")
    running, runnable = await rig.waiting_team(listing, deploy)
    ids = {
        r.tool_args["command"]: r.requirement_id
        for p in rig.coordinator.waiting_requests()
        for r in p.requirements
    }

    # Plan mode runs a read-only ``ls`` and would still ask about ``make deploy``.
    rig.backend._session.mode.set_permission_mode("plan")

    await asyncio.sleep(0.05)
    assert listing.confirmation is True
    assert deploy.confirmation is None, "what the mode would ask about stays for the person"
    assert not running.done(), "the team still waits on the person"
    assert runnable.continued == []
    assert await rig.resolved() == [ids["ls"]]
    assert rig.waiting_ids() == [ids["make deploy"]]
    await _stop(running)


async def test_a_request_the_new_mode_refuses_is_left_for_the_person(rig: _Rig) -> None:
    deploy = _shell("security", "make deploy")
    running, _ = await rig.waiting_team(deploy)
    asked = rig.waiting_ids()

    # Don't-ask refuses every call nothing allows; a mode change still only releases.
    rig.backend._session.mode.set_permission_mode("dontAsk")

    await asyncio.sleep(0.05)
    assert deploy.confirmation is None, "a mode change never rejects"
    assert not running.done()
    assert rig.waiting_ids() == asked
    assert await rig.resolved() == []
    await _stop(running)


async def test_a_safety_check_question_is_not_released(rig: _Rig) -> None:
    guard = GuardRequirement(
        tool_execution=GuardToolExecution(
            tool_name="run_shell_command", tool_args={"command": "make audit"}
        ),
        details="Runs the audit.",
    )
    guard_id = await rig.coordinator.push_requirement(guard, run_id="main-run", agent_path=["main"])
    audit = _shell("security", "make audit")
    audit_id = await rig.coordinator.push_requirement(
        audit, run_id="team-run", agent_path=["review-team", "security"]
    )

    rig.backend._session.mode.set_permission_mode("bypassPermissions")

    assert audit.confirmation is True, "the sub-agent's own call is released"
    assert guard.confirmed is False, "the safety check stays the person's"
    assert rig.waiting_ids() == [guard_id]
    assert await rig.resolved() == [audit_id]
