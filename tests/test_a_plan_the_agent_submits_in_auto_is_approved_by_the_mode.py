"""A plan the agent submits in an Auto session is approved by Auto, as every ask there is.

An unattended Auto VM whose agent entered plan mode waited on the plan
card for ever: only a person's click left plan mode. Now the plan's own
approval follows the mode the session returns to. In Auto it is approved
without a person, audited, the session goes back to Auto, and the turn
the app sends after a person's approval is queued so the work goes on.
In Ask the card still waits for a person, and a plan a person asked for
with ``/plan`` is the person's to approve.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from igni_core.backend.cmd_modes import ModesCommand
from igni_core.backend.plan_approval_by_mode import PlanApprovalByMode
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.core.tools.plan.schemas import PlanSubmittedEvent
from igni_core.core.tools.plan.tool import PlanTool
from igni_core.core.utils.tool_audit import ToolAudit
from tests.session_factory import build_session

APP = "app abb-qa"
APPROVED = "Plan approved — execute it now."


@pytest.fixture(autouse=True)
def _no_stray_policy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


class Log:
    def __init__(self) -> None:
        self.entries: list[object] = []

    def log(self, entry: object) -> SimpleNamespace:
        self.entries.append(entry)
        return SimpleNamespace(ok=True)


class Rig:
    """A real session, a window watching its broadcasts, and the backend's queue."""

    def __init__(self, tmp_path: Path, *, policy: ApprovalsMode | None) -> None:
        self.session = build_session(tmp_path)
        if policy is not None:
            ApprovalsInEffect.publish(ApprovalsPolicy(mode=policy, set_on=APP), None)
        self.log = Log()
        self.session.tool_audit = ToolAudit(self.log, lambda: "s-1")  # type: ignore[arg-type]
        self.window: list[str] = []
        self.session.broadcast_bus.register(lambda e: self.window.append(e.channel))
        self.queue: list[str] = []
        PlanApprovalByMode(self.session, self.queue).wire()

    async def agent_plans(self) -> None:
        tool = PlanTool(self.session)
        await tool.enter_plan_mode("refactor the parser")
        await tool.exit_plan_mode("1. read 2. change 3. test")
        self.session.broadcast_bus.drain_post_run(run_id="r1")

    def decision(self) -> str | None:
        return self.session.plan_store.get_decision("r1")


async def test_auto_approves_the_agents_plan_and_queues_the_work(tmp_path: Path) -> None:
    rig = Rig(tmp_path, policy=ApprovalsMode.SANDBOX)

    await rig.agent_plans()

    assert rig.decision() == "approved"
    assert rig.session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value
    assert rig.queue == [APPROVED]
    plan_events = [c for c in rig.window if c.startswith("plan_")]
    assert plan_events == ["plan_submitted", "plan_decided"]


async def test_the_approval_is_audited_under_the_vms_policy(tmp_path: Path) -> None:
    rig = Rig(tmp_path, policy=ApprovalsMode.SANDBOX)

    await rig.agent_plans()

    [entry] = [e for e in rig.log.entries if e.details.decided_by == "mode"]  # type: ignore[attr-defined]
    assert entry.tool == "exit_plan_mode"  # type: ignore[attr-defined]
    assert entry.details.approvals == f"sandbox, {APP}"  # type: ignore[attr-defined]


async def test_ask_leaves_the_plan_to_a_person(tmp_path: Path) -> None:
    rig = Rig(tmp_path, policy=None)

    await rig.agent_plans()

    assert rig.decision() is None
    assert rig.session.permission_mode_value == PermissionMode.PLAN.value
    assert rig.queue == []


async def test_strict_leaves_the_plan_to_a_person(tmp_path: Path) -> None:
    rig = Rig(tmp_path, policy=ApprovalsMode.RULES)

    await rig.agent_plans()

    assert rig.decision() is None
    assert rig.queue == []


async def test_a_plan_a_person_asked_for_is_the_persons_to_approve(tmp_path: Path) -> None:
    rig = Rig(tmp_path, policy=ApprovalsMode.SANDBOX)
    await ModesCommand(rig.session).plan("on")

    await PlanTool(rig.session).exit_plan_mode("1. read 2. change")
    rig.session.broadcast_bus.drain_post_run(run_id="r1")

    assert rig.decision() is None
    assert rig.session.permission_mode_value == PermissionMode.PLAN.value
    assert rig.queue == []


async def test_a_plan_announced_again_is_not_approved_again(tmp_path: Path) -> None:
    rig = Rig(tmp_path, policy=ApprovalsMode.SANDBOX)
    await rig.agent_plans()

    rig.session.broadcast_bus.emit(PlanSubmittedEvent(run_id="r1", plan="1. read"))

    assert rig.queue == [APPROVED]


async def test_a_plan_a_person_decided_is_not_decided_again_by_the_mode(tmp_path: Path) -> None:
    rig = Rig(tmp_path, policy=None)
    await rig.agent_plans()
    await rig.session.plan.dismiss("r1")

    result = rig.session.plan.approve_by_mode("r1")

    assert not result.ok
    assert rig.decision() == "dismissed"
    assert rig.session.permission_mode_value == PermissionMode.PLAN.value
