"""A session built while a policy is in effect decides its calls in that policy's mode.

With ``sandbox`` published before the session was built, its settings said
``bypassPermissions`` but the evaluator built during setup stayed in
``default``; the policy applied was already recorded as sandbox, so no
later publish moved it. Every call asked, on a VM set to Auto.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.permission_eval.schemas import PermissionDecision, PermissionMode
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from tests.session_factory import build_session

SANDBOX = ApprovalsPolicy(mode=ApprovalsMode.SANDBOX, set_on="app abb-qa")
SHELL = ("run_shell_command", {"command": "deploy --prod"})


@pytest.fixture(autouse=True)
def _no_stray_policy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


def test_the_evaluator_of_a_session_built_under_sandbox_runs_in_auto(tmp_path: Path) -> None:
    ApprovalsInEffect.publish(SANDBOX, None)

    session = build_session(tmp_path)

    assert session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value
    assert session.permission_mode_value == PermissionMode(session.settings.permissions.mode).value
    decision = session.permission_evaluator.evaluate_outcome(*SHELL).decision
    assert decision is PermissionDecision.ALLOW


def test_the_same_policy_published_again_keeps_it_in_auto(tmp_path: Path) -> None:
    ApprovalsInEffect.publish(SANDBOX, None)
    session = build_session(tmp_path)

    ApprovalsInEffect.publish(SANDBOX, None)

    assert session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value
