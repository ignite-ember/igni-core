"""A read of the organisation's policy that fails keeps the policy read last.

Any exception while reading published "no policy", so one disk hiccup
dropped every session of an Auto VM to Ask. A read that fails is not a
read that found nothing: it keeps what was read last, as an unreachable
server keeps the cached group. A pack that is not there at all still
means no policy.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from igni_core.core.config import organisation_tiers
from igni_core.core.config.group_policy.layout import GroupPolicyLayout
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.organisation_policy import OrganisationPolicy
from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from tests.session_factory import build_session

SANDBOX = ApprovalsPolicy(mode=ApprovalsMode.SANDBOX, set_on="app abb-qa")


@pytest.fixture(autouse=True)
def _no_stray_policy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


@pytest.fixture
def auto_session(tmp_path: Path):
    session = build_session(tmp_path)
    ApprovalsInEffect.publish(SANDBOX, None)
    assert session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value
    return session


def _stored_pack(session) -> Path:
    layout = GroupPolicyLayout.for_data_dir(session.settings.storage.data_dir)
    return layout.file(GroupPolicyLayout.SIGNED_PACK_FILE)


def test_a_read_that_raises_keeps_the_session_in_auto(auto_session, monkeypatch) -> None:
    def hiccup(*args, **kwargs):
        raise OSError("disk hiccup")

    monkeypatch.setattr(organisation_tiers.OrganisationTiers, "approvals_policy", hiccup)

    OrganisationPolicy.refresh(auto_session.settings)

    assert ApprovalsInEffect.vm() == SANDBOX
    assert auto_session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value


def test_a_stored_pack_that_cannot_be_read_keeps_the_policy(auto_session) -> None:
    stored = _stored_pack(auto_session)
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_bytes(b"\xff\xfe not utf-8")

    OrganisationPolicy.refresh(auto_session.settings)

    assert ApprovalsInEffect.vm() == SANDBOX
    assert auto_session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value


def test_a_pack_that_is_not_there_is_no_policy(auto_session) -> None:
    assert not _stored_pack(auto_session).exists()

    OrganisationPolicy.refresh(auto_session.settings)

    assert ApprovalsInEffect.vm() is None
    assert auto_session.permission_mode_value == PermissionMode.DEFAULT.value
