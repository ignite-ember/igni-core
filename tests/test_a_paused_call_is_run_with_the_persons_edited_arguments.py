"""A person approves a paused tool call with arguments of their own, and it runs with them.

An answer's ``edited_args`` (``confirm`` and ``once`` only) replace the call's
arguments when the request is ``editable``: an agent's own paused call whose
tool is not the question itself. The edit must fit the tool's argument schema
and the rules must not refuse the edited call, or the whole answer is refused
(``edit_refused``) and the request keeps waiting. Every view is told the call
was edited, with the arguments before and after; the audit names the arguments
the person changed; the model reads the tool's result as for any call.

The run here is real (``scheduled_run_rig``): a scheduled run's shell call in
Ask pauses, and the answer goes in as igni's window sends it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from agno.models.response import ToolExecution
from agno.run.requirement import RunRequirement
from agno.tools.function import Function
from agno.tools.toolkit import Toolkit

from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.permission_eval.schemas import PermissionDecision
from igni_core.core.hitl.editable_call import EditableCall
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.utils.audit_schemas import EditedCall
from igni_core.core.utils.person_edited_calls import PersonEditedCalls
from igni_core.core.utils.tool_audit import DecidedBy, ToolAudit
from igni_core.extensions.host.members.approvals import ApprovalAnswer
from igni_core.extensions.host.state.approvals import Approval
from igni_core.protocol import messages as msg
from tests.scheduled_run_rig import Brain, Rig, ScriptedModel, calm_safety_model

# ── A real paused call ───────────────────────────────────────────


@pytest.fixture
def brain(monkeypatch: pytest.MonkeyPatch) -> Brain:
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    calm_safety_model(monkeypatch)
    return brain


@pytest.fixture
async def rig(tmp_path: Path, brain: Brain):
    rig = Rig(tmp_path)
    await rig.start()
    try:
        yield rig
    finally:
        await rig.stop()


async def _paused(rig: Rig) -> tuple[str, str]:
    """A scheduled run's ``touch deployed.txt`` waiting on its approval: its session and request."""
    task = await rig.schedule("deploy the site")
    waiting = await rig.run_of(task, RunOutcome.WAITING)
    (requirement_id,) = rig.waiting(waiting.session_id)
    return waiting.session_id, requirement_id


async def _answer(rig: Rig, session_id: str, **fields: Any) -> None:
    answer = msg.HITLResponse(id="h-1", session_id=session_id, **fields)
    await asyncio.wait_for(rig.send(answer), 20)


def _requests(rig: Rig, session_id: str) -> list[msg.HITLRequest]:
    return [
        r for m in rig.sent_in(session_id) if isinstance(m, msg.RunPaused) for r in m.requirements
    ]


async def test_an_agents_own_paused_call_is_offered_for_editing(rig: Rig) -> None:
    session_id, requirement_id = await _paused(rig)

    (request,) = [r for r in _requests(rig, session_id) if r.requirement_id == requirement_id]
    assert request.editable is True
    assert request.tool_args == {"command": "touch deployed.txt"}


async def test_the_call_runs_with_the_edited_arguments_and_every_view_is_told(rig: Rig) -> None:
    session_id, requirement_id = await _paused(rig)

    await _answer(
        rig,
        session_id,
        requirement_id=requirement_id,
        action="confirm",
        choice="once",
        edited_args={"command": "touch edited.txt"},
    )

    assert (rig.project / "edited.txt").exists()
    assert not (rig.project / "deployed.txt").exists()
    (resolved,) = [
        m
        for m in rig.sent_in(session_id)
        if isinstance(m, msg.RequirementResolved) and m.requirement_id == requirement_id
    ]
    assert resolved.edited is True
    assert resolved.original_args == {"command": "touch deployed.txt"}
    assert resolved.edited_args == {"command": "touch edited.txt"}


async def test_an_answer_without_an_edit_runs_the_call_as_asked(rig: Rig) -> None:
    session_id, requirement_id = await _paused(rig)

    await _answer(rig, session_id, requirement_id=requirement_id, action="confirm")

    assert (rig.project / "deployed.txt").exists()
    resolved = [m for m in rig.sent_in(session_id) if isinstance(m, msg.RequirementResolved)]
    assert resolved and resolved[0].edited is False and resolved[0].edited_args is None


@pytest.mark.parametrize(
    ("fields", "why"),
    [
        (
            {"edited_args": {"command": 5}},
            "do not fit run_shell_command: command: 5 is not of type",
        ),
        ({"edited_args": {"timeout": 3}}, "'command' is a required property"),
        ({"action": "reject", "edited_args": {"command": "ls"}}, "an edit goes with `confirm`"),
        ({"choice": "always", "edited_args": {"command": "ls"}}, "approved `once`"),
    ],
)
async def test_a_refused_edit_answers_nothing_and_the_request_keeps_waiting(
    rig: Rig, fields: dict[str, Any], why: str
) -> None:
    session_id, requirement_id = await _paused(rig)
    answer: dict[str, Any] = {"action": "confirm", "choice": "once", **fields}

    await _answer(rig, session_id, requirement_id=requirement_id, **answer)

    errors = [m for m in rig.sent_in(session_id) if isinstance(m, msg.Error)]
    assert errors and errors[-1].code == "edit_refused"
    assert why in errors[-1].text
    assert rig.waiting(session_id) == [requirement_id]
    assert not [m for m in rig.sent_in(session_id) if isinstance(m, msg.RequirementResolved)]
    assert not (rig.project / "deployed.txt").exists()

    # The person answers again, and it goes through.
    await _answer(rig, session_id, requirement_id=requirement_id, action="confirm")
    assert (rig.project / "deployed.txt").exists()


async def test_a_batch_with_one_refused_edit_answers_none_of_it(rig: Rig) -> None:
    session_id, requirement_id = await _paused(rig)
    batch = msg.HITLResponseBatch(
        id="h-2",
        session_id=session_id,
        decisions=[
            msg.HITLDecision(
                requirement_id=requirement_id, action="confirm", edited_args={"command": 1}
            )
        ],
    )

    await asyncio.wait_for(rig.send(batch), 20)

    assert rig.waiting(session_id) == [requirement_id]
    assert [m.code for m in rig.sent_in(session_id) if isinstance(m, msg.Error)] == ["edit_refused"]


# ── The rules for an edit ────────────────────────────────────────


def _requirement(tool: str = "run_shell_command", **args: Any) -> RunRequirement:
    return RunRequirement(
        tool_execution=ToolExecution(
            tool_name=tool, tool_args=args or {"command": "ls"}, requires_confirmation=True
        )
    )


async def run_shell_command(command: str, timeout: int = 7) -> str:
    """Run.

    Args:
        command: The command.
        timeout: Seconds.
    """
    return command


class Team:
    def __init__(self, tools: list[Any], members: list[Any] | None = None) -> None:
        self.tools = tools
        self.members = members or []


class Outcome:
    def __init__(self, decision: PermissionDecision, reason: str = "") -> None:
        self.decision = decision
        self.reason = reason


class Evaluator:
    def __init__(self, decision: PermissionDecision) -> None:
        self.decision = decision
        self.asked: list[tuple[str, dict[str, Any]]] = []

    def evaluate_outcome(self, name: str, args: dict[str, Any]) -> Outcome:
        self.asked.append((name, args))
        return Outcome(self.decision, "deny rule Bash(rm *)")


def _shell_kit() -> Toolkit:
    kit = Toolkit(name="shell")
    kit.register(run_shell_command)
    return kit


def test_only_an_agno_paused_call_whose_tool_is_not_the_question_is_editable() -> None:
    class Question:
        tool_execution = ToolExecution(tool_name="run_shell_command", tool_args={})

    assert EditableCall.editable(_requirement())
    assert not EditableCall.editable(Question()), "a hook's single-call question is not"
    assert not EditableCall.editable(_requirement("exit_plan_mode", plan="x"))
    assert not EditableCall.editable(object())


def test_an_edit_that_fits_and_that_the_rules_allow_holds() -> None:
    evaluator = Evaluator(PermissionDecision.ASK)

    why = EditableCall.refusal(_requirement(), {"command": "pwd"}, Team([_shell_kit()]), evaluator)

    assert why == ""
    assert evaluator.asked == [("run_shell_command", {"command": "pwd"})]


def test_an_edit_the_rules_refuse_is_refused_saying_why() -> None:
    why = EditableCall.refusal(
        _requirement(),
        {"command": "rm -rf /"},
        Team([_shell_kit()]),
        Evaluator(PermissionDecision.DENY),
    )

    assert why == "the edited call is refused: deny rule Bash(rm *)"


def test_a_tool_found_in_a_member_is_checked_and_one_found_nowhere_is_refused() -> None:
    team = Team([], members=[Team([_shell_kit()])])

    assert EditableCall.refusal(_requirement(), {"command": "x"}, team, None) == ""
    assert EditableCall.refusal(_requirement("mcp_isora_list"), {}, team, None) == (
        "igni cannot check edited arguments for mcp_isora_list"
    )


def test_a_tool_with_its_own_schema_is_checked_against_it() -> None:
    tool = Function(
        name="mcp_isora_list",
        parameters={
            "type": "object",
            "properties": {"limit": {"type": "integer", "maximum": 50}},
            "required": ["limit"],
        },
    )
    team = Team([tool])

    assert EditableCall.refusal(_requirement("mcp_isora_list"), {"limit": 10}, team, None) == ""
    assert "limit: 99 is greater than the maximum of 50" in EditableCall.refusal(
        _requirement("mcp_isora_list"), {"limit": 99}, team, None
    )


def test_a_non_editable_request_refuses_any_edit() -> None:
    assert EditableCall.refusal(
        _requirement("exit_plan_mode", plan="x"), {"plan": "y"}, Team([]), None
    ) == ("this request's arguments cannot be edited")


async def test_a_sub_agents_paused_call_takes_the_edit_before_it_is_confirmed() -> None:
    coordinator = SubAgentHITLCoordinator()
    requirement = _requirement(command="rm -rf build")
    edits: list[RunRequirement] = []
    import uuid

    from igni_core.core.hitl.models import PendingEntry

    req_id = uuid.uuid4().hex[:8]
    coordinator.pending._entries[req_id] = PendingEntry(  # noqa: SLF001 — a registered entry
        requirement=requirement, run_id="r", event=asyncio.Event()
    )

    def edit(r: Any) -> None:
        edits.append(r)
        r.tool_execution.tool_args = {"command": "ls build"}

    assert await coordinator.resolve(req_id, msg.HITLAction.CONFIRM, edit=edit)

    assert edits == [requirement]
    assert requirement.tool_execution.tool_args == {"command": "ls build"}
    assert requirement.confirmation is True


# ── The record of an edit ────────────────────────────────────────


def test_an_edit_names_the_arguments_it_changed_added_or_removed() -> None:
    calls = PersonEditedCalls()

    call = calls.record("t", {"a": 1, "b": 2, "c": 3}, {"a": 1, "b": 9, "d": 4})

    assert call == EditedCall(changed=["b", "c", "d"])
    assert calls.take("t", {"a": 1, "b": 9, "d": 4}) == call
    assert calls.take("t", {"a": 1, "b": 9, "d": 4}) is None, "taken once"
    assert calls.take("t", {"a": 1, "b": 2, "c": 3}) is None, "found by the edited arguments"


class Log:
    def __init__(self) -> None:
        self.entries: list[Any] = []

    def log(self, entry: Any) -> Any:
        self.entries.append(entry)

        class Written:
            ok = True

        return Written()


def test_the_audit_entry_of_an_edited_call_names_what_the_person_changed() -> None:
    log = Log()
    audit = ToolAudit(log, lambda: "s")  # type: ignore[arg-type]
    audit.edited.record(
        "run_shell_command", {"command": "value-before"}, {"command": "value-after"}
    )

    audit.ran(
        agent="main",
        tool="run_shell_command",
        args={"command": "value-after"},
        decided_by=DecidedBy.PERSON,
        duration_ms=1.0,
    )
    audit.ran(
        agent="main",
        tool="run_shell_command",
        args={"command": "value-after"},
        decided_by=DecidedBy.RULE,
        duration_ms=1.0,
    )

    first, second = (entry.details for entry in log.entries)
    assert first.edited_arg_names == ["command"]
    assert second.edited_arg_names is None
    assert "value-" not in str(first.model_dump()), "no argument value is written"


def test_the_host_answer_carries_the_edit_and_an_approval_says_it_is_editable() -> None:
    answer = ApprovalAnswer.of(
        {"requirement_id": "r", "action": "confirm", "edited_args": {"command": "ls"}}
    )
    assert answer.decision().edited_args == {"command": "ls"}
    assert answer.response().edited_args == {"command": "ls"}
    approval = Approval.requested(
        "s", msg.HITLRequest(requirement_id="r", tool_name="x", editable=True)
    )
    assert approval.editable is True

    from igni_core.extensions.host.errors import HostModelError

    with pytest.raises(HostModelError, match="edited_args"):
        ApprovalAnswer.of({"requirement_id": "r", "action": "confirm", "edited_args": "ls"})


async def test_a_check_with_any_refused_edit_announces_no_answer_at_all(rig: Rig) -> None:
    session_id, requirement_id = await _paused(rig)
    hitl = rig.runtime(session_id).backend.controllers.hitl

    check = hitl.check_answers(
        [
            msg.HITLDecision(requirement_id="someone-else", action="confirm"),
            msg.HITLDecision(
                requirement_id=requirement_id, action="confirm", edited_args={"command": 1}
            ),
        ]
    )

    assert [e.code for e in check.errors] == ["edit_refused"]
    assert check.resolved == []
