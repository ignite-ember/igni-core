"""A pack that lands after a session started reaches it (D-FR2, docs/design/sandbox-approvals.md).

A client that connects as soon as its VM is running gets a session
before the VM's token, so the signed group pack arrives a moment after
the session exists. The session's mode was written once, when it
started, and nothing rewrote it: the pack's ``sandbox`` policy never
reached the session, and a workflow run started ten seconds later still
asked for every call. The policy in effect now is what decides.

The sessions here are real :class:`Session` objects on throwaway
projects; only the server's answer — the published policy — is given.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from igni_core.backend.server_context import ContextController
from igni_core.core.config.group_policy.layout import GroupPolicyLayout
from igni_core.core.config.group_policy.meta import PackMetaStore
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.permission_eval.schemas import PermissionDecision, PermissionMode
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.core.utils.tool_audit import DecidedBy, ToolAudit
from tests.session_factory import build_session

APP = "app abb-qa"
SHELL = ("run_shell_command", {"command": "deploy --prod"})


@pytest.fixture(autouse=True)
def _no_stray_policy(monkeypatch: pytest.MonkeyPatch):
    """No managed file on the machine, and no policy left behind by another test."""
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


class Log:
    """The audit log: every entry written."""

    def __init__(self) -> None:
        self.entries: list[object] = []

    def log(self, entry: object) -> SimpleNamespace:
        self.entries.append(entry)
        return SimpleNamespace(ok=True)


def _sandbox() -> ApprovalsPolicy:
    return ApprovalsPolicy(mode=ApprovalsMode.SANDBOX, set_on=APP)


def _decide(session) -> PermissionDecision:
    """The decision the session's own evaluator makes for a call that needs a person."""
    return session.permission_evaluator.evaluate_outcome(*SHELL).decision


# ── a session that started before the pack ──────────────────────────


def test_a_session_that_started_before_the_pack_moves_to_the_packs_mode(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    assert session.permission_mode_value == PermissionMode.DEFAULT.value
    assert _decide(session) is PermissionDecision.DEFER, "without a pack the session asks"

    ApprovalsInEffect.publish(_sandbox(), None)

    assert session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value
    assert session.settings.permissions.mode == PermissionMode.BYPASS_PERMISSIONS
    assert _decide(session) is PermissionDecision.ALLOW


def test_the_calls_of_a_session_the_pack_reached_are_audited_under_the_packs_policy(
    tmp_path: Path,
) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_sandbox(), None)
    log = Log()
    audit = ToolAudit(log, lambda: "s-1")  # type: ignore[arg-type]

    audit.ran(
        agent="igni",
        tool=SHELL[0],
        args=SHELL[1],
        decided_by=DecidedBy.POLICY,
        mode=session.permission_mode_value,
        duration_ms=1.0,
    )

    [details] = [e.details for e in log.entries if e.tool == SHELL[0]]  # type: ignore[attr-defined]
    assert details.mode == PermissionMode.BYPASS_PERMISSIONS.value
    assert details.approvals == f"sandbox, {APP}"


def test_a_pack_that_goes_away_puts_the_session_back_to_asking(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_sandbox(), None)

    ApprovalsInEffect.publish(None, None)

    assert session.permission_mode_value == PermissionMode.DEFAULT.value
    assert _decide(session) is PermissionDecision.DEFER


def test_a_pack_that_cannot_be_verified_is_no_pack_and_the_session_asks(tmp_path: Path) -> None:
    """Nothing published: the mode is the configured one, which asks."""
    session = build_session(tmp_path)

    ApprovalsInEffect.publish(None, ApprovalsInEffect.limits())

    assert session.permission_mode_value == PermissionMode.DEFAULT.value
    assert _decide(session) is PermissionDecision.DEFER


def test_an_unchanged_policy_leaves_the_mode_the_person_chose_alone(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_sandbox(), None)
    assert session.mode.set_permission_mode(PermissionMode.PLAN.value).changed

    ApprovalsInEffect.publish(_sandbox(), None)

    assert session.permission_mode_value == PermissionMode.PLAN.value


def test_a_client_can_see_the_mode_a_session_is_in_once_the_pack_landed(tmp_path: Path) -> None:
    """What a runner reads before it starts an unattended run: already on the wire."""
    session = build_session(tmp_path)
    status = ContextController(
        session=session,
        settings=session.settings,
        pending_store=MagicMock(),
        models=ModelRegistry(session.settings),
        pack_meta=PackMetaStore(GroupPolicyLayout(root=tmp_path / "gp")),
    )
    assert status.get_status().permission_mode == PermissionMode.DEFAULT.value

    ApprovalsInEffect.publish(_sandbox(), None)

    assert status.get_status().permission_mode == PermissionMode.BYPASS_PERMISSIONS.value


# ── workflow runs ───────────────────────────────────────────────────


def test_a_run_started_after_the_pack_ran_is_decided_in_the_packs_mode(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_sandbox(), None)

    with ApprovalsInEffect.for_run(None):
        assert _decide(session) is PermissionDecision.ALLOW
    assert ApprovalsInEffect.attribution(session.permission_mode_value) == f"sandbox, {APP}"


def test_a_run_in_flight_when_the_pack_lands_moves_to_it(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    with ApprovalsInEffect.for_run(None):
        assert _decide(session) is PermissionDecision.DEFER, "the run started before the pack"

        ApprovalsInEffect.publish(_sandbox(), None)

        assert _decide(session) is PermissionDecision.ALLOW


def test_a_run_granted_more_than_the_pack_now_allows_is_held_to_the_pack(tmp_path: Path) -> None:
    """The run was granted sandbox; the app's policy is rules now, and the run cannot be looser."""
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_sandbox(), None)
    grant = ApprovalsInEffect.grant(ApprovalsMode.SANDBOX, "wf_1")
    ApprovalsInEffect.publish(ApprovalsPolicy(mode=ApprovalsMode.RULES, set_on=APP), None)

    with ApprovalsInEffect.for_run(grant):
        assert ApprovalsInEffect.run() is None, "the grant no longer holds"
        assert session.permission_mode_value == PermissionMode.DONT_ASK.value
        assert _decide(session) is PermissionDecision.DENY


def test_a_run_at_most_as_permissive_as_the_pack_keeps_its_own_policy(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(_sandbox(), None)
    grant = ApprovalsInEffect.grant(ApprovalsMode.RULES, "wf_2")

    with ApprovalsInEffect.for_run(grant):
        assert ApprovalsInEffect.run() is grant
        assert _decide(session) is PermissionDecision.DENY
