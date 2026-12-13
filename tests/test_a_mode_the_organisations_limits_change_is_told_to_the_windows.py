"""When the organisation's limits change the mode calls are decided in, the session moves and says so.

``allow_bypass`` turning off while the VM's policy stayed ``sandbox`` only
clamped each call: the session's own mode stayed ``bypassPermissions`` and
no ``permission_mode_changed`` went out, so a window showed Auto while
every call asked. The session's mode now moves with the limits, and the
windows are told, both ways.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.permission_eval.mode_policy import ModePolicy
from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from tests.session_factory import build_session

SANDBOX = ApprovalsPolicy(mode=ApprovalsMode.SANDBOX, set_on="app abb-qa")
OPEN = ModePolicy()
NO_BYPASS = ModePolicy(allow_bypass=False, bypass_source="group policy")


@pytest.fixture(autouse=True)
def _no_stray_policy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


@pytest.fixture
def told(tmp_path: Path):
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(SANDBOX, OPEN)
    changes: list[tuple[str, str]] = []
    session.broadcast_bus.register(
        lambda e: (
            changes.append((e.previous.value, e.mode.value))
            if e.channel == "permission_mode_changed"
            else None
        )
    )
    return session, changes


def test_bypass_turned_off_moves_the_session_and_tells_the_windows(told) -> None:
    session, changes = told

    ApprovalsInEffect.publish(SANDBOX, NO_BYPASS)

    assert changes == [("bypassPermissions", "default")]
    assert session.permission_evaluator.session_mode is PermissionMode.DEFAULT


def test_bypass_allowed_again_moves_it_back_and_tells_the_windows(told) -> None:
    session, changes = told
    ApprovalsInEffect.publish(SANDBOX, NO_BYPASS)

    ApprovalsInEffect.publish(SANDBOX, OPEN)

    assert session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value
    assert changes == [("bypassPermissions", "default"), ("default", "bypassPermissions")]


def test_a_policy_this_igni_cannot_read_moves_the_session_to_ask_and_says_so(told) -> None:
    session, changes = told

    ApprovalsInEffect.publish(ApprovalsPolicy.read({"mode": "a-newer-mode"}), OPEN)

    assert session.permission_mode_value == PermissionMode.DEFAULT.value
    assert changes == [("bypassPermissions", "default")]
