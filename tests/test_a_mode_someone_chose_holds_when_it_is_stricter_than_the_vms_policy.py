"""The stricter of the mode someone chose and the VM's approvals policy holds.

A sandbox pack landing moved every session to ``bypassPermissions``: a
person in Strict, Ask or Plan, and a scheduled run whose task asked for
Strict or Ask, all ran in Auto once the pack arrived. The session's mode
is now the stricter of what was chosen for it and the VM's policy, in
the ranking ``mode_policy`` keeps. The ``default`` a session starts in
only because no policy was read yet is no choice: a fresh VM still goes
to Auto when its pack lands.

Real sessions on throwaway projects; only the published policy is given.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.permission_eval.mode_policy import ModePolicy
from igni_core.core.config.permission_eval.schemas import PermissionDecision, PermissionMode
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from tests.session_factory import build_session

APP = "app abb-qa"
SHELL = ("run_shell_command", {"command": "deploy --prod"})


@pytest.fixture(autouse=True)
def _no_stray_policy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


def _policy(mode: ApprovalsMode) -> ApprovalsPolicy:
    return ApprovalsPolicy(mode=mode, set_on=APP)


def _decide(session) -> PermissionDecision:
    return session.permission_evaluator.evaluate_outcome(*SHELL).decision


@pytest.mark.parametrize(
    "chosen", [PermissionMode.DONT_ASK, PermissionMode.DEFAULT, PermissionMode.PLAN]
)
def test_a_sandbox_pack_does_not_loosen_a_mode_someone_chose(tmp_path: Path, chosen) -> None:
    session = build_session(tmp_path)
    session.mode.set_permission_mode(chosen.value)

    ApprovalsInEffect.publish(_policy(ApprovalsMode.SANDBOX), None)

    assert session.permission_mode_value == chosen.value
    assert _decide(session) is not PermissionDecision.ALLOW


def test_a_session_nobody_chose_a_mode_for_goes_to_auto_when_the_pack_lands(
    tmp_path: Path,
) -> None:
    """The default before any policy was read is not a choice: a fresh VM reaches Auto."""
    session = build_session(tmp_path)
    assert session.permission_mode_value == PermissionMode.DEFAULT.value

    ApprovalsInEffect.publish(_policy(ApprovalsMode.SANDBOX), None)

    assert session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value
    assert _decide(session) is PermissionDecision.ALLOW


def test_loosening_the_policy_never_loosens_a_chosen_stricter_mode(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_policy(ApprovalsMode.RULES), None)
    session.mode.set_permission_mode(PermissionMode.DONT_ASK.value)

    ApprovalsInEffect.publish(_policy(ApprovalsMode.SANDBOX), None)

    assert session.permission_mode_value == PermissionMode.DONT_ASK.value


def test_tightening_the_policy_tightens_a_looser_chosen_mode(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_policy(ApprovalsMode.SANDBOX), None)
    session.mode.set_permission_mode(PermissionMode.BYPASS_PERMISSIONS.value)

    ApprovalsInEffect.publish(_policy(ApprovalsMode.RULES), None)

    assert session.permission_mode_value == PermissionMode.DONT_ASK.value
    assert _decide(session) is PermissionDecision.DENY


def test_a_chosen_mode_comes_back_when_a_tightened_policy_loosens_again(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_policy(ApprovalsMode.SANDBOX), None)
    session.mode.set_permission_mode(PermissionMode.ACCEPT_EDITS.value)
    ApprovalsInEffect.publish(_policy(ApprovalsMode.RULES), None)
    assert session.permission_mode_value == PermissionMode.DONT_ASK.value

    ApprovalsInEffect.publish(_policy(ApprovalsMode.SANDBOX), None)

    assert session.permission_mode_value == PermissionMode.ACCEPT_EDITS.value


def test_the_organisations_limits_still_hold_a_chosen_mode(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    session.mode.set_permission_mode(PermissionMode.BYPASS_PERMISSIONS.value)

    ApprovalsInEffect.publish(_policy(ApprovalsMode.SANDBOX), ModePolicy(allow_bypass=False))

    assert session.permission_mode_value == PermissionMode.DEFAULT.value
