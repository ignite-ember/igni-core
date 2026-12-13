"""Leaving plan mode returns to the mode in effect before it was entered.

Approving a plan returned to the mode the session *started* in: on a VM
whose pack landed after the session started that was Ask, so an Auto
session that planned came back asking for every call. A policy change
while in plan moved the session out of plan straight to the policy's
mode. Now every way out of plan (an approval, ``/plan off``) returns to
the mode before it, held to the VM's policy as it is at that moment, and
a policy change while in plan keeps the session in plan and remembers
where it returns to.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from igni_core.backend.cmd_modes import ModesCommand
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.core.tools.plan.tool import PlanTool
from tests.session_factory import build_session

APP = "app abb-qa"


@pytest.fixture(autouse=True)
def _no_stray_policy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


def _policy(mode: ApprovalsMode) -> ApprovalsPolicy:
    return ApprovalsPolicy(mode=mode, set_on=APP)


@pytest.fixture
def auto_session(tmp_path: Path):
    """An Auto session whose pack landed after it started, as on a fresh VM."""
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_policy(ApprovalsMode.SANDBOX), None)
    assert session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value
    return session


async def test_approving_the_agents_plan_returns_an_auto_session_to_auto(auto_session) -> None:
    await PlanTool(auto_session).enter_plan_mode("refactor")
    assert auto_session.permission_mode_value == PermissionMode.PLAN.value

    result = await auto_session.plan.approve("r1")

    assert result.ok
    assert auto_session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value


async def test_plan_off_returns_to_the_mode_the_person_chose(auto_session) -> None:
    auto_session.mode.set_permission_mode(PermissionMode.ACCEPT_EDITS.value)
    modes = ModesCommand(auto_session)
    await modes.plan("on")

    await modes.plan("off")

    assert auto_session.permission_mode_value == PermissionMode.ACCEPT_EDITS.value


async def test_a_policy_change_while_in_plan_keeps_plan_and_the_way_back(auto_session) -> None:
    await PlanTool(auto_session).enter_plan_mode("refactor")

    ApprovalsInEffect.publish(_policy(ApprovalsMode.RULES), None)
    assert auto_session.permission_mode_value == PermissionMode.PLAN.value
    ApprovalsInEffect.publish(_policy(ApprovalsMode.SANDBOX), None)
    assert auto_session.permission_mode_value == PermissionMode.PLAN.value

    await auto_session.plan.approve("r1")

    assert auto_session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value


async def test_leaving_plan_is_held_to_the_policy_in_effect_then(auto_session) -> None:
    await PlanTool(auto_session).enter_plan_mode("refactor")
    ApprovalsInEffect.publish(_policy(ApprovalsMode.RULES), None)

    await auto_session.plan.approve("r1")

    assert auto_session.permission_mode_value == PermissionMode.DONT_ASK.value


async def test_a_person_in_ask_returns_to_ask(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    await PlanTool(session).enter_plan_mode("refactor")

    await session.plan.approve("r1")

    assert session.permission_mode_value == PermissionMode.DEFAULT.value


async def test_a_dismissed_plan_stays_in_plan(auto_session) -> None:
    await PlanTool(auto_session).enter_plan_mode("refactor")

    await auto_session.plan.dismiss("r1")

    assert auto_session.permission_mode_value == PermissionMode.PLAN.value


async def test_entering_plan_again_keeps_the_way_back(auto_session) -> None:
    auto_session.mode.set_permission_mode(PermissionMode.ACCEPT_EDITS.value)
    await ModesCommand(auto_session).plan("on")
    await PlanTool(auto_session).enter_plan_mode("refactor")

    await auto_session.plan.approve("r1")

    assert auto_session.permission_mode_value == PermissionMode.ACCEPT_EDITS.value
