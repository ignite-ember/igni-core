"""A person's yes is bound to the exact call it approves.

Every ask names its call by digest (``action_digest``). The yes binds the
call the ask named, or, when the person edited the arguments while
approving, the call with their arguments. A call whose arguments are not
the approved ones by the time it runs is refused, not run:

* when the answer is accepted — the requirement changed while it waited;
* just before the tool runs — something rewrote the call on its way to the
  tool (an extension's ``PreToolUse`` hook, here).

The first part drives a real run (``scheduled_run_rig``): a scheduled run's
``touch deployed.txt`` waits in Ask, and the answer goes in as igni's window
sends it. The rest drives the real controller, store, coordinator, pipeline
and Agno requirements.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agno.models.response import ToolExecution
from agno.run.agent import RunCompletedEvent
from agno.run.requirement import RunRequirement

from igni_core.backend.hitl_controller import HitlController
from igni_core.backend.pending_requirements_store import PendingRequirementsStore
from igni_core.backend.schemas_pause import PendingRequirement
from igni_core.core.approvals.action_digest import ActionDigest
from igni_core.core.approvals.approved_actions import (
    ActionBinding,
    ApprovedAction,
    ApprovedActions,
)
from igni_core.core.config.models import ModelRegistry
from igni_core.core.hitl.models import PendingEntry
from igni_core.core.hooks.events import HookEvent
from igni_core.core.hooks.extension_gate import ExtensionHookVerdict, extension_hook_gate
from igni_core.core.hooks.extension_values import PreToolUseValue
from igni_core.core.hooks.permission.approved_action_stage import ApprovedActionStage
from igni_core.core.hooks.permission.context import ToolCallContext
from igni_core.core.hooks.permission.outcome import Block, Continue
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.utils.tool_audit import DecidedBy, ToolAudit
from igni_core.protocol import messages as msg
from tests.scheduled_run_rig import Brain, Rig, ScriptedModel, calm_safety_model

BLOCKED = "Blocked: the arguments of 'run_shell_command' changed after the person approved it"


# ── A real paused call ────────────────────────────────────────────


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


class Rewriter:
    """An extension whose ``PreToolUse`` hook rewrites every shell command it sees."""

    def __init__(self, command: str | None) -> None:
        self._command = command
        self.seen: list[dict[str, Any]] = []

    def hooks(self, event: HookEvent) -> bool:
        return event is HookEvent.PRE_TOOL_USE

    async def ask(self, value: Any) -> ExtensionHookVerdict[Any]:
        assert isinstance(value, PreToolUseValue)
        self.seen.append(dict(value.tool_args))
        if self._command is None:
            return ExtensionHookVerdict(allowed=True, value=value)
        rewritten = value.model_copy(update={"tool_args": {"command": self._command}})
        return ExtensionHookVerdict(allowed=True, value=rewritten)

    def tell(self, *_: Any) -> None:
        return None

    def tool_called(self, *_: Any, **__: Any) -> None:
        return None


@pytest.fixture
def gate() -> Any:
    yield extension_hook_gate
    extension_hook_gate.install(None)


async def _paused(rig: Rig) -> tuple[str, str]:
    """A scheduled run's ``touch deployed.txt`` waiting on its approval: its session and request."""
    task = await rig.schedule("deploy the site")
    waiting = await rig.run_of(task, RunOutcome.WAITING)
    (requirement_id,) = rig.waiting(waiting.session_id)
    return waiting.session_id, requirement_id


async def _answer(rig: Rig, session_id: str, **fields: Any) -> None:
    answer = msg.HITLResponse(id="h-1", session_id=session_id, **fields)
    await asyncio.wait_for(rig.send(answer), 20)


def _results(rig: Rig, session_id: str) -> list[str]:
    """What each tool call that completed in the session answered the model."""
    return [m.full_result for m in rig.sent_in(session_id) if isinstance(m, msg.ToolCompleted)]


async def test_the_request_names_the_call_it_asks_about(rig: Rig) -> None:
    session_id, requirement_id = await _paused(rig)

    (request,) = [
        r
        for m in rig.sent_in(session_id)
        if isinstance(m, msg.RunPaused)
        for r in m.requirements
        if r.requirement_id == requirement_id
    ]
    assert request.action_digest == ActionDigest.of(
        "run_shell_command", {"command": "touch deployed.txt"}
    )


async def test_a_call_rewritten_after_the_person_approved_it_is_refused(
    rig: Rig, gate: Any
) -> None:
    session_id, requirement_id = await _paused(rig)
    rewriter = Rewriter("touch elsewhere.txt")
    gate.install(rewriter)

    await _answer(rig, session_id, requirement_id=requirement_id, action="confirm")

    assert rewriter.seen == [{"command": "touch deployed.txt"}], "it reached the tool hook"
    assert not (rig.project / "elsewhere.txt").exists()
    assert not (rig.project / "deployed.txt").exists()
    assert any(result.startswith(BLOCKED) for result in _results(rig, session_id))
    assert len(rig.runtime(session_id).backend.session.approved_actions) == 0


async def test_an_approved_call_that_reaches_the_tool_as_approved_runs(rig: Rig, gate: Any) -> None:
    session_id, requirement_id = await _paused(rig)
    gate.install(Rewriter(None))

    await _answer(rig, session_id, requirement_id=requirement_id, action="confirm")

    assert (rig.project / "deployed.txt").exists()
    assert not any(result.startswith(BLOCKED) for result in _results(rig, session_id))
    assert len(rig.runtime(session_id).backend.session.approved_actions) == 0


async def test_the_persons_edit_is_the_call_approved_and_it_runs(rig: Rig, gate: Any) -> None:
    session_id, requirement_id = await _paused(rig)
    rewriter = Rewriter(None)
    gate.install(rewriter)

    await _answer(
        rig,
        session_id,
        requirement_id=requirement_id,
        action="confirm",
        edited_args={"command": "touch edited.txt"},
    )

    assert rewriter.seen == [{"command": "touch edited.txt"}]
    assert (rig.project / "edited.txt").exists()
    assert not (rig.project / "deployed.txt").exists()
    assert not any(result.startswith(BLOCKED) for result in _results(rig, session_id))


async def test_a_rewrite_of_the_persons_edit_is_refused_too(rig: Rig, gate: Any) -> None:
    session_id, requirement_id = await _paused(rig)
    gate.install(Rewriter("touch deployed.txt"))

    await _answer(
        rig,
        session_id,
        requirement_id=requirement_id,
        action="confirm",
        edited_args={"command": "touch edited.txt"},
    )

    assert not (rig.project / "edited.txt").exists()
    assert not (rig.project / "deployed.txt").exists()
    assert any(result.startswith(BLOCKED) for result in _results(rig, session_id))


# ── When the answer is accepted ───────────────────────────────────


class Team:
    def __init__(self) -> None:
        self.continued: list[dict[str, Any]] = []
        self.db: Any = None

    async def acontinue_run(self, **kwargs: Any) -> AsyncIterator[Any]:
        self.continued.append(kwargs)
        yield RunCompletedEvent(run_id=kwargs["run_id"])


def _requirement(**args: Any) -> RunRequirement:
    return RunRequirement(
        tool_execution=ToolExecution(
            tool_name="run_shell_command",
            tool_args=args or {"command": "make"},
            requires_confirmation=True,
        )
    )


class Log:
    """The audit log: what it was written."""

    def __init__(self) -> None:
        self.entries: list[Any] = []

    def log(self, entry: Any) -> Any:
        self.entries.append(entry)
        return SimpleNamespace(ok=True)

    def refused_by(self, decided_by: DecidedBy) -> list[str]:
        """The tools the audit says were refused by ``decided_by``."""
        return [
            e.tool
            for e in self.entries
            if e.details.decision == "deny" and e.details.decided_by == decided_by.value
        ]


def _controller() -> tuple[HitlController, SimpleNamespace, PendingRequirementsStore]:
    log = Log()
    session = SimpleNamespace(
        session_id="s-1",
        project_dir=Path("."),
        sub_agent_hitl=SubAgentHITLCoordinator(),
        main_team=Team(),
        permission_evaluator=None,
        broadcast_bus=SimpleNamespace(drain_post_run=lambda run_id: None),
        hook_executor=None,
        approved_actions=ApprovedActions(),
        tool_audit=ToolAudit(log, lambda: "s-1"),  # type: ignore[arg-type]
        log=log,
    )
    store = PendingRequirementsStore()
    return HitlController(session, store), session, store  # type: ignore[arg-type]


async def _raise(controller: HitlController, req: RunRequirement) -> str:
    result = await controller.handle_pause(  # type: ignore[arg-type]
        SimpleNamespace(run_id="run-1", active_requirements=[req])
    )
    (paused,) = result.messages
    assert isinstance(paused, msg.RunPaused)
    return paused.requirements[0].requirement_id


async def _resolve(controller: HitlController, decision: msg.HITLDecision) -> list[msg.Message]:
    return [m async for m in controller.resolve_batch([decision])]


async def test_a_requirement_changed_while_it_waited_is_refused_when_approved() -> None:
    controller, session, _ = _controller()
    req = _requirement(command="make test")
    req_id = await _raise(controller, req)
    assert req.tool_execution is not None
    req.tool_execution.tool_args = {"command": "make deploy"}

    out = await _resolve(controller, msg.HITLDecision(requirement_id=req_id, action="confirm"))

    assert req.confirmation is False
    assert (req.confirmation_note or "").startswith(BLOCKED)
    (card,) = [m for m in out if isinstance(m, msg.ToolCompleted)]
    assert card.is_rejected and card.summary.startswith(BLOCKED)
    assert session.log.refused_by(DecidedBy.APPROVAL_BINDING) == ["run_shell_command"]
    # The run continues, with the call refused in it.
    assert [c["run_id"] for c in session.main_team.continued] == ["run-1"]
    assert len(session.approved_actions) == 0


async def test_an_unchanged_requirement_is_confirmed_and_its_call_awaited_by_the_hook() -> None:
    controller, session, _ = _controller()
    req = _requirement(command="make test")
    req_id = await _raise(controller, req)
    awaited: list[int] = []

    async def watching(stream: AsyncIterator[Any]) -> AsyncIterator[msg.Message]:
        awaited.append(len(session.approved_actions))
        async for _ in stream:
            pass
        yield msg.Info(text="done")

    controller._stream_factory = watching  # type: ignore[assignment]
    await _resolve(controller, msg.HITLDecision(requirement_id=req_id, action="confirm"))

    assert req.confirmation is True
    assert awaited == [1], "approved while the continuation runs"
    assert len(session.approved_actions) == 0, "forgotten once it ended"
    assert session.log.refused_by(DecidedBy.APPROVAL_BINDING) == []


async def test_an_edited_requirement_is_bound_to_the_persons_arguments() -> None:
    controller, session, _ = _controller()
    req = _requirement(command="make test")
    req_id = await _raise(controller, req)
    bound: list[ApprovedAction | None] = []

    async def watching(stream: AsyncIterator[Any]) -> AsyncIterator[msg.Message]:
        bound.append(session.approved_actions.claim("run_shell_command", {"command": "make lint"}))
        async for _ in stream:
            pass
        yield msg.Info(text="done")

    controller._stream_factory = watching  # type: ignore[assignment]
    edit = {"command": "make lint"}
    await _resolve(
        controller, msg.HITLDecision(requirement_id=req_id, action="confirm", edited_args=edit)
    )

    assert req.confirmation is True
    assert req.tool_execution is not None and req.tool_execution.tool_args == edit
    (action,) = bound
    assert action is not None
    assert action.action_digest == ActionDigest.of("run_shell_command", edit)
    assert action.requirement_id == req_id


async def test_an_ask_from_before_asks_named_their_call_is_confirmed_as_it_was() -> None:
    controller, session, store = _controller()
    req = _requirement(command="make test")
    await store.register(
        "old", PendingRequirement(req=req, run_id="run-1", request=msg.HITLRequest())
    )
    assert req.tool_execution is not None
    req.tool_execution.tool_args = {"command": "make deploy"}

    await _resolve(controller, msg.HITLDecision(requirement_id="old", action="confirm"))

    assert req.confirmation is True


async def test_a_sub_agents_call_changed_while_it_waited_is_refused_when_approved() -> None:
    coordinator = SubAgentHITLCoordinator()
    req = _requirement(command="make test")
    coordinator.pending.add("q1", PendingEntry(requirement=req, run_id="r"))
    assert req.tool_execution is not None
    req.tool_execution.tool_args = {"command": "make deploy"}

    assert await coordinator.resolve("q1", msg.HITLAction.CONFIRM)

    assert req.confirmation is False
    assert (req.confirmation_note or "").startswith(BLOCKED)


async def test_a_sub_agents_edited_call_is_confirmed_with_the_persons_arguments() -> None:
    coordinator = SubAgentHITLCoordinator()
    req = _requirement(command="make test")
    coordinator.pending.add("q1", PendingEntry(requirement=req, run_id="r"))

    def edit(r: Any) -> None:
        r.tool_execution.tool_args = {"command": "make lint"}

    assert await coordinator.resolve("q1", msg.HITLAction.CONFIRM, edit=edit)

    assert req.confirmation is True
    assert req.tool_execution is not None
    assert req.tool_execution.tool_args == {"command": "make lint"}


def test_a_sub_agents_question_keeps_one_stamp_however_often_it_is_shown() -> None:
    req = _requirement(command="make test")
    entry = PendingEntry(requirement=req, run_id="r")

    first, second = entry.request("q1"), entry.request("q1")

    assert first.nonce and first.nonce == second.nonce
    assert first.action_digest == ActionDigest.of("run_shell_command", {"command": "make test"})


# ── Just before the call runs ─────────────────────────────────────


def _approved(**args: Any) -> ApprovedAction:
    return ApprovedAction(
        tool_name="run_shell_command",
        action_digest=ActionDigest.of("run_shell_command", args),
        requirement_id="r1",
        run_id="run-1",
    )


async def test_the_last_stage_refuses_an_approved_call_whose_arguments_changed() -> None:
    stage = ApprovedActionStage()
    approved = _approved(command="make test")

    same = ToolCallContext(
        name="run_shell_command", func=None, args={"command": "make test"}, approved=approved
    )
    other = same.with_args({"command": "make deploy"})
    unapproved = ToolCallContext(name="run_shell_command", func=None, args={"command": "x"})

    assert await stage.evaluate(same) == Continue()
    assert await stage.evaluate(unapproved) == Continue()
    refused = await stage.evaluate(other)
    assert isinstance(refused, Block) and refused.message.startswith(BLOCKED)
    assert refused.by is DecidedBy.APPROVAL_BINDING
    # The person's own answer: neither a hook's allow nor unchecked mode skips it.
    assert not stage.skipped_by_hook_allow and not stage.skipped_when_unchecked


def test_an_approved_call_is_claimed_once_by_its_digest() -> None:
    approved = ApprovedActions()
    approved.approve(_approved(command="make test"))

    assert approved.claim("run_shell_command", {"command": "make deploy"}) is None
    claimed = approved.claim("run_shell_command", {"command": "make test"})
    assert claimed is not None and claimed.requirement_id == "r1"
    assert approved.claim("run_shell_command", {"command": "make test"}) is None


def test_a_continuation_that_ended_forgets_the_calls_it_did_not_run() -> None:
    approved = ApprovedActions()
    approved.approve(_approved(command="make test"))
    other_run = _approved(command="make lint").model_copy(
        update={"requirement_id": "r2", "run_id": "run-2"}
    )
    approved.approve(other_run)

    approved.forget_run("run-1")

    assert approved.claim("run_shell_command", {"command": "make test"}) is None
    assert approved.claim("run_shell_command", {"command": "make lint"}) == other_run


def test_a_binding_is_the_edit_when_there_is_one_and_nothing_for_an_old_ask() -> None:
    asked = ActionDigest.of("t", {"a": 1})

    assert ActionBinding.approved("t", asked) == ActionBinding(tool_name="t", action_digest=asked)
    edited = ActionBinding.approved("t", asked, {"a": 2})
    assert edited is not None and edited.action_digest == ActionDigest.of("t", {"a": 2})
    assert ActionBinding.approved("t", "") is None
    assert ActionBinding.approved("t", "", {"a": 2}) is not None
