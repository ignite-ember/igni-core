"""A workflow's ``agent()`` call can name the pool agent that answers it.

Every call used to run on the main team, so reaching a specialist meant
asking the main agent to spawn it: one more model call per step, no
guarantee it delegated, and the main agent's tools instead of the
specialist's. ``agent(prompt, {agent: name})`` now runs that agent
directly, built the way ``spawn_agent`` builds it, with the prompt as its
task. An unknown name is refused with the agents there are; it never
falls back to the main team.

A call that names an agent gets a session of its own by default, so a
step does not re-send the steps before it; ``context`` picks either way.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from igni_core.backend.workflow_agent_bridge import WorkflowAgentBridge
from igni_core.backend.workflow_specialist import WorkflowSpecialist
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.hooks.subagent_tool_hook import SubAgentToolHook
from tests.workflow_agent_rig import (
    ScriptedOpenAI,
    pool_agent,
    request,
    session_with,
    system_text,
    user_text,
)


def _rig(settings: Any, tmp_path: Path, replies: list[str]):  # type: ignore[no-untyped-def]
    model = ScriptedOpenAI(replies)
    analyst = pool_agent("qa-ticket-analyst", model, "You analyse QA tickets.")
    session = session_with(settings, tmp_path, {"qa-ticket-analyst": analyst})
    return session, model, analyst


async def test_the_named_agent_answers_and_the_main_team_is_not_asked(
    settings: Any, tmp_path: Path
) -> None:
    session, model, _ = _rig(settings, tmp_path, ["ticket IGN-1 is a regression"])

    reply = await WorkflowAgentBridge(session, RunGate()).answer(
        request({"id": "r1", "prompt": "Analyse IGN-1", "agent": "qa-ticket-analyst"})
    )

    assert reply.ok is True
    assert reply.result == "ticket IGN-1 is a regression"
    session.main_team.arun.assert_not_awaited()
    [call] = model.calls
    assert "You analyse QA tickets." in system_text(call)
    assert "Analyse IGN-1" in user_text(call)


async def test_it_runs_on_a_copy_carrying_the_sub_agent_hooks(
    settings: Any, tmp_path: Path
) -> None:
    session, _, analyst = _rig(settings, tmp_path, [])

    built = WorkflowSpecialist(session).build("qa-ticket-analyst", "Analyse IGN-1")

    # PreToolUse / PostToolUse, the safety lists and Bypass's last check
    # see its calls, as they see a spawned agent's.
    assert built.agent is not analyst
    assert any(isinstance(h, SubAgentToolHook) for h in built.agent.tool_hooks)
    # The pool's own instance does not collect a hook per call.
    assert not any(isinstance(h, SubAgentToolHook) for h in analyst.tool_hooks or [])
    assert built.task == "Analyse IGN-1"


async def test_an_unknown_name_is_refused_with_the_agents_there_are(
    settings: Any, tmp_path: Path
) -> None:
    session, model, _ = _rig(settings, tmp_path, [])

    reply = await WorkflowAgentBridge(session, RunGate()).answer(
        request({"id": "r1", "prompt": "p", "agent": "qa-tester"})
    )

    assert reply.ok is False
    assert reply.error == "unknown agent 'qa-tester'; available agents: qa-ticket-analyst"
    session.main_team.arun.assert_not_awaited()
    assert model.calls == []


async def test_a_named_call_needs_its_prompt_as_text(settings: Any, tmp_path: Path) -> None:
    session, model, _ = _rig(settings, tmp_path, [])

    reply = await WorkflowAgentBridge(session, RunGate()).answer(
        request({"id": "r1", "prompt": {"role": "user"}, "agent": "qa-ticket-analyst"})
    )

    assert reply.ok is False
    assert reply.error == "a call that names an agent takes its prompt as text"
    assert model.calls == []


async def test_a_named_call_gets_a_session_of_its_own(settings: Any, tmp_path: Path) -> None:
    session, model, _ = _rig(settings, tmp_path, ["STEP-ONE-ANSWER", "second"])
    bridge = WorkflowAgentBridge(session, RunGate())

    first = request({"id": "r1", "prompt": "p", "agent": "qa-ticket-analyst"})
    second = request({"id": "r2", "prompt": "p", "agent": "qa-ticket-analyst"})
    await bridge.answer(first)
    await bridge.answer(second)

    assert bridge.session_id_for(first) == "s-1:workflow:wf_1:r1"
    assert bridge.session_id_for(second) == "s-1:workflow:wf_1:r2"
    # The second step is not sent the first one's conversation.
    assert "STEP-ONE-ANSWER" not in str(model.calls[1]["messages"])


async def test_context_shared_keeps_a_named_call_in_the_runs_session(
    settings: Any, tmp_path: Path
) -> None:
    session, model, _ = _rig(settings, tmp_path, ["STEP-ONE-ANSWER", "second"])
    bridge = WorkflowAgentBridge(session, RunGate())

    first = request({"id": "r1", "prompt": "p", "agent": "qa-ticket-analyst", "context": "shared"})
    second = request({"id": "r2", "prompt": "p", "agent": "qa-ticket-analyst", "context": "shared"})
    await bridge.answer(first)
    await bridge.answer(second)

    assert bridge.session_id_for(second) == "s-1:workflow:wf_1"
    assert "STEP-ONE-ANSWER" in str(model.calls[1]["messages"])


async def test_the_main_team_keeps_the_shared_session_unless_asked(
    settings: Any, tmp_path: Path
) -> None:
    session, _, _ = _rig(settings, tmp_path, [])
    bridge = WorkflowAgentBridge(session, RunGate())

    await bridge.answer(request({"id": "r1", "prompt": "p"}))
    fresh = request({"id": "r2", "prompt": "p", "context": "fresh"})
    await bridge.answer(fresh)

    calls = session.main_team.arun.await_args_list
    assert calls[0].kwargs["session_id"] == "s-1:workflow:wf_1"
    assert calls[1].kwargs["session_id"] == "s-1:workflow:wf_1:r2"


async def test_an_unknown_context_is_refused(settings: Any, tmp_path: Path) -> None:
    session, _, _ = _rig(settings, tmp_path, [])

    reply = await WorkflowAgentBridge(session, RunGate()).answer(
        request({"id": "r1", "prompt": "p", "context": "private"})
    )

    assert reply.ok is False
    assert "context" in (reply.error or "")
    session.main_team.arun.assert_not_awaited()
