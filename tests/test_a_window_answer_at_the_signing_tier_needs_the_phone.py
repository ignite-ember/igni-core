"""A window may not allow an ask at the signing tier: only the person's phone can (CORE-6).

From the group pack's ``approvals.require_signed_from_tier`` up, an ask is
allowed only by a decision signed on the person's phone and read from
DocChain (CORE-4), which never comes through a window. A window's answer
that would allow it — once, always, similar, or with an edit — is refused
(``signature_required``) and the ask keeps waiting; the refusal says to
approve it on the phone, or, for an ask that is not in DocChain, that it can
only be rejected. A window may still reject it: stopping a call is never the
risk. Below that tier, and where the pack names no such tier, a window
answers as before.

The pack, the controller and the stores are real, as is the run in the last
tests (``scheduled_run_rig``): a scheduled run's shell call pauses, and the
answers go in as igni's window sends them.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agno.models.response import ToolExecution
from agno.run.requirement import RunRequirement

from igni_core.backend.docchain_approvals import DocChainApprovals
from igni_core.backend.hitl_controller import HitlController
from igni_core.backend.pending_requirements_store import PendingRequirementsStore
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.models import ModelRegistry
from igni_core.core.hitl.models import PendingEntry
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.protocol import messages as msg
from tests.scheduled_run_rig import Brain, Rig, ScriptedModel, calm_safety_model

SESSION = "s-1"
TIERS = [{"match": "shell_execute", "tier": 2}]
SIGNATURE_REQUIRED = "signature_required"


@pytest.fixture(autouse=True)
def _no_vm_policy(monkeypatch: pytest.MonkeyPatch):
    """No stray managed file, no policy and no DocChain left behind by a test."""
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)
    DocChainApprovals._current = None


def _policy(signed_from: int | None) -> ApprovalsPolicy:
    approvals: dict[str, Any] = {"mode": "ask", "tiers": TIERS}
    if signed_from is not None:
        approvals["require_signed_from_tier"] = signed_from
    policy = ApprovalsPolicy.read(approvals)
    assert policy is not None
    return policy


def _pack(signed_from: int | None) -> None:
    ApprovalsInEffect.publish(_policy(signed_from), None, etag='W/"pack-1"')


def _requirement(tool: str = "run_shell_command", **args: Any) -> RunRequirement:
    return RunRequirement(
        tool_execution=ToolExecution(
            tool_name=tool, tool_args=args or {"command": "make deploy"}, requires_confirmation=True
        )
    )


def _controller() -> HitlController:
    session = SimpleNamespace(
        session_id=SESSION, sub_agent_hitl=SubAgentHITLCoordinator(), permission_evaluator=None
    )
    return HitlController(session, PendingRequirementsStore())  # type: ignore[arg-type]


async def _ask(controller: HitlController, *reqs: RunRequirement) -> list[msg.HITLRequest]:
    result = await controller.handle_pause(  # type: ignore[arg-type]
        SimpleNamespace(run_id="run-1", active_requirements=list(reqs))
    )
    return [r for m in result.messages if isinstance(m, msg.RunPaused) for r in m.requirements]


def _answer(requirement_id: str, action: str = "confirm", **fields: Any) -> msg.HITLDecision:
    return msg.HITLDecision(requirement_id=requirement_id, action=action, **fields)


class _InDocChain:
    """The process's DocChain approvals, as much as the check reads: which asks it keeps."""

    def __init__(self, *kept: str) -> None:
        self.store = SimpleNamespace(get=lambda req_id: object() if req_id in kept else None)


# ── What a window may answer ──────────────────────────────────────


@pytest.mark.parametrize(
    "fields",
    [{}, {"choice": "once"}, {"choice": "always"}, {"choice": "similar"}],
)
async def test_a_window_may_not_allow_an_ask_at_the_signing_tier(fields: dict[str, Any]) -> None:
    _pack(signed_from=2)
    controller = _controller()
    (asked,) = await _ask(controller, _requirement())
    assert (asked.tier, asked.signed_from_tier) == (2, 2)

    check = controller.check_answers([_answer(asked.requirement_id, **fields)])

    assert [e.code for e in check.errors] == [SIGNATURE_REQUIRED]
    assert check.resolved == []


async def test_an_edit_does_not_get_round_it() -> None:
    _pack(signed_from=2)
    controller = _controller()
    (asked,) = await _ask(controller, _requirement())

    check = controller.check_answers(
        [_answer(asked.requirement_id, choice="once", edited_args={"command": "make deploy-dry"})]
    )

    assert [e.code for e in check.errors] == [SIGNATURE_REQUIRED]


async def test_the_refusal_sends_the_person_to_their_phone_when_the_ask_is_in_docchain() -> None:
    _pack(signed_from=2)
    controller = _controller()
    (asked,) = await _ask(controller, _requirement())
    DocChainApprovals._current = _InDocChain(asked.requirement_id)  # type: ignore[assignment]

    (error,) = controller.check_answers([_answer(asked.requirement_id)]).errors

    assert error.text == (
        "Allowing run_shell_command needs a decision signed on a phone: it is tier 2, and the "
        "group pack wants tier 2 and up signed there. Approve it in igni on your phone, or "
        "reject it here."
    )


async def test_an_ask_no_phone_can_see_can_only_be_rejected_and_says_so() -> None:
    _pack(signed_from=2)
    controller = _controller()
    (asked,) = await _ask(controller, _requirement())

    (error,) = controller.check_answers([_answer(asked.requirement_id)]).errors

    assert error.text.endswith(
        "and this ask is not in DocChain, where a phone could sign it, so it can only be rejected."
    )


@pytest.mark.parametrize("fields", [{}, {"choice": "deny"}])
async def test_a_window_may_still_reject_it(fields: dict[str, Any]) -> None:
    _pack(signed_from=2)
    controller = _controller()
    (asked,) = await _ask(controller, _requirement())

    check = controller.check_answers([_answer(asked.requirement_id, "reject", **fields)])

    assert check.errors == []
    assert [r.requirement_id for r in check.resolved] == [asked.requirement_id]


async def test_below_the_signing_tier_a_window_answers_as_before() -> None:
    _pack(signed_from=3)
    controller = _controller()
    (asked,) = await _ask(controller, _requirement())
    assert asked.tier == 2

    check = controller.check_answers([_answer(asked.requirement_id, choice="always")])

    assert check.errors == [] and len(check.resolved) == 1


async def test_without_a_signing_tier_a_window_answers_as_before() -> None:
    _pack(signed_from=None)
    controller = _controller()
    (asked,) = await _ask(controller, _requirement())

    assert controller.check_answers([_answer(asked.requirement_id)]).errors == []


async def test_a_batch_allowing_one_ask_at_the_signing_tier_answers_none_of_it() -> None:
    _pack(signed_from=2)
    controller = _controller()
    shell, fetch = await _ask(
        controller, _requirement(), _requirement("fetch_url", url="https://example.test")
    )
    assert (shell.tier, fetch.tier) == (2, 1)

    check = controller.check_answers([_answer(shell.requirement_id), _answer(fetch.requirement_id)])

    assert [e.code for e in check.errors] == [SIGNATURE_REQUIRED]
    assert check.resolved == []


async def test_the_tier_the_ask_was_raised_with_holds_when_the_pack_changes() -> None:
    _pack(signed_from=2)
    controller = _controller()
    (asked,) = await _ask(controller, _requirement())

    _pack(signed_from=None)

    assert [e.code for e in controller.check_answers([_answer(asked.requirement_id)]).errors] == [
        SIGNATURE_REQUIRED
    ]


async def test_a_sub_agents_ask_at_the_signing_tier_is_refused_too() -> None:
    _pack(signed_from=2)
    controller = _controller()
    coordinator: SubAgentHITLCoordinator = controller._session.sub_agent_hitl  # type: ignore[attr-defined]
    coordinator.pending.add("sub-1", PendingEntry(requirement=_requirement(), run_id="run-2"))

    (error,) = controller.check_answers([_answer("sub-1")]).errors

    assert error.code == SIGNATURE_REQUIRED
    assert "can only be rejected" in error.text


# ── Through igni's window, on a real paused call ──────────────────


@pytest.fixture
def brain(monkeypatch: pytest.MonkeyPatch) -> Brain:
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    calm_safety_model(monkeypatch)
    return brain


@pytest.fixture
async def rig(tmp_path: Path, brain: Brain, monkeypatch: pytest.MonkeyPatch):
    # The rig loads its settings again as the run starts, which would publish no pack.
    signing = _policy(signed_from=2)
    monkeypatch.setattr(ApprovalsInEffect, "vm", classmethod(lambda cls: signing))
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


async def _send(rig: Rig, session_id: str, **fields: Any) -> None:
    await asyncio.wait_for(
        rig.send(msg.HITLResponse(id="h-1", session_id=session_id, **fields)), 20
    )


async def test_a_windows_yes_is_refused_and_the_call_waits_for_the_phone(rig: Rig) -> None:
    session_id, requirement_id = await _paused(rig)

    await _send(rig, session_id, requirement_id=requirement_id, action="confirm", choice="once")

    errors = [m for m in rig.sent_in(session_id) if isinstance(m, msg.Error)]
    assert [e.code for e in errors] == [SIGNATURE_REQUIRED]
    assert rig.waiting(session_id) == [requirement_id]
    assert not [m for m in rig.sent_in(session_id) if isinstance(m, msg.RequirementResolved)]
    assert not (rig.project / "deployed.txt").exists()

    # The phone's signed approval, read from DocChain, settles it with no window.
    approvals = object.__new__(DocChainApprovals)
    approvals._orchestrator = rig.orchestrator
    assert await approvals._settle(session_id, requirement_id, True, "approved in DocChain")
    for _ in range(200):
        if (rig.project / "deployed.txt").exists():
            break
        await asyncio.sleep(0.05)
    assert (rig.project / "deployed.txt").exists()


async def test_a_windows_no_stops_the_call(rig: Rig) -> None:
    session_id, requirement_id = await _paused(rig)

    await _send(rig, session_id, requirement_id=requirement_id, action="reject")

    assert not [m for m in rig.sent_in(session_id) if isinstance(m, msg.Error)]
    assert rig.waiting(session_id) == []
    assert not (rig.project / "deployed.txt").exists()
