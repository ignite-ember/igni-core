"""A main agent's pause in an unattended session never waits on a person who is not there.

The sub-agent's pause and the Bypass guard's stop already end at once in an
unattended session (an Auto or Strict mode, or an unattended VM or run
policy) with no client connected. The main agent's own pause did not: Agno's
``requires_confirmation`` pause that the policy left to a person was put on
screen for nobody and waited for ever — in Auto, a ``--read-only`` fetch of a
URL that looks like it carries a secret; under an unattended VM policy, any
call the session's stricter mode asks about; in Strict, a call the evaluator
could not decide.

Now such a pause is refused at once with a result the model already knows:
the guard's "Not run: … nobody was available …" when one of its rules names
the danger, otherwise the sub-agent's no-bridge outcome. A connected client is
still asked, and Ask still waits for its person.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from igni_core.backend.hitl_controller import HitlController
from igni_core.backend.pending_requirements_store import PendingRequirementsStore
from igni_core.core.config.permission_eval import PermissionEvaluator, PermissionMode
from igni_core.core.hooks.bypass_guard import BypassGuard
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy, RunApprovals
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.tools.orchestrate_symbols import NO_BRIDGE
from igni_core.core.utils.tool_audit import DecidedBy
from igni_core.protocol import messages as msg

SECRET_URL = "https://api.example.com/data?api_key=sk-live-0123456789abcdef"
NOT_RUN_SECRET_URL = (
    "Not run: this call needed the user's approval because it sends what looks like "
    "a secret or token in a URL, and nobody was available to give it."
)


@pytest.fixture(autouse=True)
def _no_stray_policy():
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


class _Requirement:
    """An Agno requirement that records whether it was confirmed or rejected."""

    def __init__(self, name: str, args: dict[str, Any]) -> None:
        self.tool_execution = SimpleNamespace(tool_name=name, tool_args=args)
        self.needs_confirmation = True
        self.calls: list[tuple[str, str | None]] = []

    def confirm(self) -> None:
        self.calls.append(("confirm", None))

    def reject(self, note: str | None = None) -> None:
        self.calls.append(("reject", note))


def _evaluator(mode: PermissionMode, *, read_only: bool = False) -> PermissionEvaluator:
    evaluator = PermissionEvaluator.from_strings(mode=mode.value)
    evaluator.read_only = read_only
    return evaluator


def _controller(evaluator: Any, *, connected: bool) -> tuple[HitlController, Any]:
    coordinator = SubAgentHITLCoordinator()
    coordinator.use_policy(lambda: evaluator)
    coordinator.attend_by(lambda: connected)
    coordinator.open_relay()
    session = SimpleNamespace(
        permission_evaluator=evaluator,
        tool_audit=MagicMock(),
        hook_executor=None,
        session_id="s-1",
        sub_agent_hitl=coordinator,
    )
    return HitlController(session, PendingRequirementsStore()), session  # type: ignore[arg-type]


async def _pause(controller: HitlController, req: _Requirement) -> Any:
    event = SimpleNamespace(run_id="run-1", active_requirements=[req])
    return await controller.handle_pause(event)  # type: ignore[arg-type]


def _the_vm_is(mode: ApprovalsMode) -> None:
    ApprovalsInEffect.publish(ApprovalsPolicy(mode=mode, set_on="app x"), None)


async def test_a_flagged_fetch_in_read_only_auto_with_nobody_connected_is_not_run_at_once():
    evaluator = _evaluator(PermissionMode.BYPASS_PERMISSIONS, read_only=True)
    controller, session = _controller(evaluator, connected=False)
    req = _Requirement("fetch_url", {"url": SECRET_URL})

    result = await _pause(controller, req)

    assert req.calls == [("reject", NOT_RUN_SECRET_URL)]
    assert result.messages == []
    assert result.auto_resolved == [req]
    assert result.run_id == "run-1"
    assert controller._store.pending_ids() == []
    session.tool_audit.refused.assert_called_once()
    assert session.tool_audit.refused.call_args.kwargs["decided_by"] is DecidedBy.MODE


async def test_a_call_strict_could_not_decide_with_nobody_connected_ends_as_a_sub_agents_pause(
    monkeypatch: pytest.MonkeyPatch,
):
    evaluator = _evaluator(PermissionMode.DONT_ASK)

    def broken(_name: str, _args: dict[str, Any]) -> Any:
        raise RuntimeError("rules unreadable")

    monkeypatch.setattr(evaluator, "evaluate_outcome", broken)
    controller, _ = _controller(evaluator, connected=False)
    req = _Requirement("edit_file", {"path": "a.txt"})

    result = await _pause(controller, req)

    assert req.calls == [("reject", NO_BRIDGE)]
    assert result.messages == []
    assert result.auto_resolved == [req]


async def test_a_pause_under_an_unattended_vm_policy_with_nobody_connected_is_refused_whatever_the_mode():
    _the_vm_is(ApprovalsMode.SANDBOX)
    controller, _ = _controller(_evaluator(PermissionMode.DEFAULT), connected=False)
    req = _Requirement("edit_file", {"path": "a.txt"})

    result = await _pause(controller, req)

    assert req.calls == [("reject", NO_BRIDGE)]
    assert result.messages == []


async def test_a_secret_read_the_mode_asks_about_is_refused_with_the_guards_reason():
    _the_vm_is(ApprovalsMode.SANDBOX)
    evaluator = PermissionEvaluator.from_strings(
        mode=PermissionMode.DEFAULT.value, ask=["read_file"]
    )
    controller, _ = _controller(evaluator, connected=False)
    req = _Requirement("read_file", {"file_path": "~/.ssh/id_rsa"})

    result = await _pause(controller, req)

    assert req.calls == [
        (
            "reject",
            "Not run: this call needed the user's approval because it reads a credential "
            "or secret file, and nobody was available to give it.",
        )
    ]
    assert result.messages == []


async def test_a_pause_under_a_workflow_runs_grant_with_nobody_connected_is_refused():
    _the_vm_is(ApprovalsMode.SANDBOX)
    evaluator = _evaluator(PermissionMode.DEFAULT, read_only=True)
    controller, _ = _controller(evaluator, connected=False)
    req = _Requirement("fetch_url", {"url": SECRET_URL})

    with ApprovalsInEffect.for_run(RunApprovals(mode=ApprovalsMode.SANDBOX, run_id="wf-1")):
        result = await _pause(controller, req)

    assert req.calls == [("reject", NOT_RUN_SECRET_URL)]
    assert result.messages == []


async def test_a_connected_client_is_still_asked_in_auto():
    evaluator = _evaluator(PermissionMode.BYPASS_PERMISSIONS, read_only=True)
    controller, _ = _controller(evaluator, connected=True)
    req = _Requirement("fetch_url", {"url": SECRET_URL})

    result = await _pause(controller, req)

    (paused,) = result.messages
    assert isinstance(paused, msg.RunPaused)
    assert [r.tool_name for r in paused.requirements] == ["fetch_url"]
    assert req.calls == []
    assert controller._store.pending_ids() == [paused.requirements[0].requirement_id]


async def test_ask_with_nobody_connected_still_waits_for_its_person():
    controller, _ = _controller(_evaluator(PermissionMode.DEFAULT), connected=False)
    req = _Requirement("edit_file", {"path": "a.txt"})

    result = await _pause(controller, req)

    (paused,) = result.messages
    assert isinstance(paused, msg.RunPaused)
    assert req.calls == []


def test_the_guard_and_the_pause_read_one_sentence():
    assert BypassGuard.nobody_to_approve("sends what looks like a secret or token in a URL") == (
        NOT_RUN_SECRET_URL
    )
