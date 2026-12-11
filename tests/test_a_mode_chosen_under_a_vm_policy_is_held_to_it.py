"""A mode chosen while the VM's approvals policy is in effect is held to that policy.

``/bypass`` on a Strict VM, ``/unchecked`` on an Auto VM and a scheduled
task's Auto on a Strict VM all ran looser than the VM's policy: the
stricter of the two held only once the policy later changed. Now it
holds at the moment of choosing too. The choice is remembered and comes
back when the policy loosens; the person is answered in the words a
floor's refusal already uses; a stricter choice still wins, and a
session with no VM policy is unchanged.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from igni_core.backend.cmd_modes import ModesCommand
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.organisation_policy import OrganisationPolicy
from igni_core.core.config.permission_eval.mode_policy import ModePolicy
from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_outcome import RunOutcome
from tests.scheduled_run_rig import Brain, Rig, ScriptedModel, calm_safety_model
from tests.session_factory import build_session

APP = "app abb-qa"
UNCHECKED_OPEN = ModePolicy(allow_unchecked=True)


@pytest.fixture(autouse=True)
def _no_stray_policy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


def _policy(mode: ApprovalsMode) -> ApprovalsPolicy:
    return ApprovalsPolicy(mode=mode, set_on=APP)


def _told(session) -> list[str]:
    changes: list[str] = []
    session.broadcast_bus.register(
        lambda e: changes.append(e.mode.value) if e.channel == "permission_mode_changed" else None
    )
    return changes


def test_bypass_on_a_strict_vm_stays_strict_and_says_why(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_policy(ApprovalsMode.RULES), None)

    switch = session.mode.set_permission_mode(PermissionMode.BYPASS_PERMISSIONS.value)

    assert session.permission_mode_value == PermissionMode.DONT_ASK.value
    assert switch.refused
    assert switch.text == (
        "Error: bypassPermissions is looser than the dontAsk mode set by your "
        "organisation's group policy; this session cannot leave dontAsk for a looser mode."
    )


def test_the_held_choice_comes_back_when_the_policy_loosens(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_policy(ApprovalsMode.RULES), None)
    session.mode.set_permission_mode(PermissionMode.ACCEPT_EDITS.value)
    assert session.permission_mode_value == PermissionMode.DONT_ASK.value

    ApprovalsInEffect.publish(_policy(ApprovalsMode.SANDBOX), None)

    assert session.permission_mode_value == PermissionMode.ACCEPT_EDITS.value


def test_unchecked_on_an_auto_vm_stays_auto(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_policy(ApprovalsMode.SANDBOX), UNCHECKED_OPEN)

    session.mode.set_permission_mode(PermissionMode.UNCHECKED.value)

    assert session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value


async def test_the_slash_command_answers_with_the_refusal(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_policy(ApprovalsMode.RULES), None)

    result = await ModesCommand(session).bypass("on")

    assert "looser than the dontAsk mode" in result.content
    assert "You are now in **bypassPermissions mode**" not in result.content


def test_a_client_is_told_the_mode_the_choice_was_held_to(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_policy(ApprovalsMode.SANDBOX), UNCHECKED_OPEN)
    session.mode.set_permission_mode(PermissionMode.DEFAULT.value)
    changes = _told(session)

    session.mode.set_permission_mode(PermissionMode.UNCHECKED.value)

    assert changes == [PermissionMode.BYPASS_PERMISSIONS.value]


def test_a_stricter_choice_still_wins(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_policy(ApprovalsMode.SANDBOX), None)

    switch = session.mode.set_permission_mode(PermissionMode.DONT_ASK.value)

    assert not switch.refused
    assert session.permission_mode_value == PermissionMode.DONT_ASK.value


def test_without_a_vm_policy_a_choice_is_taken_as_it_is(tmp_path: Path) -> None:
    session = build_session(tmp_path)

    switch = session.mode.set_permission_mode(PermissionMode.BYPASS_PERMISSIONS.value)

    assert switch.changed and not switch.refused
    assert session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value


@pytest.fixture
def brain(monkeypatch) -> Brain:
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    calm_safety_model(monkeypatch)
    return brain


async def test_a_scheduled_auto_run_on_a_strict_vm_runs_strict(
    tmp_path: Path, brain, monkeypatch: pytest.MonkeyPatch
) -> None:
    strict = _policy(ApprovalsMode.RULES)
    # The VM's stored pack, as every read of it finds it.
    monkeypatch.setattr(
        OrganisationPolicy,
        "refresh",
        classmethod(lambda cls, s: ApprovalsInEffect.publish(strict, None)),
    )
    rig = await Rig(tmp_path).start()
    try:
        ApprovalsInEffect.publish(strict, None)
        task = await rig.schedule("deploy the site", mode=TaskRunMode.AUTO)

        run = await rig.run_of(task)

        assert not (rig.project / "deployed.txt").exists()
        assert (run.effective_mode, run.clamped) == ("dontAsk", True)
        assert run.outcome is RunOutcome.SUCCEEDED
        assert "ran as Strict" in run.detail
    finally:
        await rig.stop()
