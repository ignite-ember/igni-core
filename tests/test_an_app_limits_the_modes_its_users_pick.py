"""An app's signed pack limits the modes the people using it may switch to.

igni server signs ``user_mode_limit`` into the pack an app's VM and its
spaces' poll: ``default`` (Ask), ``acceptEdits`` or ``bypassPermissions``
(Auto). igni puts it in effect with the rest of the organisation's policy,
and every switch a person makes — the RPC, the slash commands, the chip —
is refused past it; Strict and Plan stay open. A person's pack carries none,
so nothing changes for them. The VM's own approvals policy is not a switch
and is not limited by it.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from igni_core.backend.schemas_permission_mode import PermissionModeState
from igni_core.core.config.group_policy.pack import GroupPolicyPack, SignedPolicy
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.organisation_tiers import OrganisationTiers
from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.sandbox_approvals.user_mode_limit import UserModeLimit
from igni_core.protocol.schemas.rpc import RpcErrorCode
from tests.scheduled_run_rig import Brain, Rig, ScriptedModel, calm_safety_model
from tests.test_a_host_reads_and_sets_a_sessions_permission_mode import _call, _told


@pytest.fixture(autouse=True)
def no_limit_after() -> Iterator[None]:
    yield
    UserModeLimit.set(None)


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    calm_safety_model(monkeypatch)
    rig = Rig(tmp_path)
    await rig.start()
    try:
        yield rig
    finally:
        await rig.stop()


def _signed(**policy: Any) -> GroupPolicyPack:
    return GroupPolicyPack.from_signed(SignedPolicy.model_validate({"group_id": "g", **policy}))


class TestThePackCarriesIt:
    @pytest.mark.parametrize("value", ["default", "acceptEdits", "bypassPermissions"])
    def test_each_limit_an_app_may_set_is_read(self, value: str) -> None:
        assert _signed(user_mode_limit=value).user_mode_limit is PermissionMode(value)

    def test_a_persons_pack_and_an_older_servers_have_none(self) -> None:
        assert _signed().user_mode_limit is None

    @pytest.mark.parametrize("value", ["unchecked", "plan", "auto", "", 3])
    def test_anything_else_reads_as_ask(self, value: object) -> None:
        assert _signed(user_mode_limit=value).user_mode_limit is PermissionMode.DEFAULT

    def test_the_tiers_hand_it_on(self) -> None:
        tiers = OrganisationTiers(
            managed_path_provider=lambda: None,
            group_policy_fetcher=lambda: _signed(user_mode_limit="acceptEdits"),
        )
        assert tiers.user_mode_limit() is PermissionMode.ACCEPT_EDITS
        none = OrganisationTiers(
            managed_path_provider=lambda: None, group_policy_fetcher=lambda: None
        )
        assert none.user_mode_limit() is None


class TestTheLimitInEffect:
    def test_ask_leaves_ask_strict_and_plan(self) -> None:
        UserModeLimit.set(PermissionMode.DEFAULT)
        open_modes = [m for m in PermissionMode if UserModeLimit.refusal(m) is None]
        assert set(open_modes) == {
            PermissionMode.DEFAULT,
            PermissionMode.DONT_ASK,
            PermissionMode.PLAN,
        }

    def test_accept_edits_adds_accept_edits_but_not_auto(self) -> None:
        UserModeLimit.set(PermissionMode.ACCEPT_EDITS)
        assert UserModeLimit.refusal(PermissionMode.ACCEPT_EDITS) is None
        assert UserModeLimit.refusal(PermissionMode.BYPASS_PERMISSIONS) is not None

    def test_auto_opens_auto_and_never_unchecked(self) -> None:
        UserModeLimit.set(PermissionMode.BYPASS_PERMISSIONS)
        assert UserModeLimit.refusal(PermissionMode.BYPASS_PERMISSIONS) is None
        assert UserModeLimit.refusal(PermissionMode.UNCHECKED) is not None

    def test_no_limit_refuses_nothing(self) -> None:
        UserModeLimit.set(None)
        assert all(UserModeLimit.refusal(m) is None for m in PermissionMode)

    def test_a_limit_it_may_not_set_is_none(self) -> None:
        UserModeLimit.set(PermissionMode.UNCHECKED)
        assert UserModeLimit.current() is None

    def test_the_refusal_names_no_organisation(self) -> None:
        UserModeLimit.set(PermissionMode.DEFAULT)
        reason = UserModeLimit.refusal(PermissionMode.BYPASS_PERMISSIONS) or ""
        assert "organisation" not in reason and "group" not in reason


async def test_a_person_cannot_switch_past_the_apps_limit_and_nothing_moves(rig: Rig) -> None:
    UserModeLimit.set(PermissionMode.DEFAULT)
    changes = _told(rig)

    reply = await _call(rig, "set_permission_mode", {"mode": "bypassPermissions"})

    assert reply.code == RpcErrorCode.MODE_REFUSED
    assert rig.backend.session.permission_mode_value == "default"
    assert changes == []
    state = PermissionModeState.model_validate((await _call(rig, "get_permission_mode")).result)
    assert "bypassPermissions" not in state.allowed and "acceptEdits" not in state.allowed
    assert {"default", "dontAsk", "plan"} <= set(state.allowed)
    assert state.locked_by == "group"


async def test_strict_stays_open_under_the_limit(rig: Rig) -> None:
    UserModeLimit.set(PermissionMode.DEFAULT)
    reply = await _call(rig, "set_permission_mode", {"mode": "dontAsk"})
    assert reply.error is None
    assert rig.backend.session.permission_mode_value == "dontAsk"


async def test_auto_allowed_by_the_app_is_a_normal_switch(rig: Rig) -> None:
    UserModeLimit.set(PermissionMode.BYPASS_PERMISSIONS)
    reply = await _call(rig, "set_permission_mode", {"mode": "bypassPermissions"})
    assert reply.error is None
    state = PermissionModeState.model_validate((await _call(rig, "get_permission_mode")).result)
    assert state.locked_by is None


def test_reading_the_organisations_policy_puts_it_in_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from igni_core.core.config.organisation_policy import OrganisationPolicy

    monkeypatch.setattr(
        OrganisationPolicy,
        "_verified_pack",
        staticmethod(lambda settings: _signed(user_mode_limit="acceptEdits")),
    )
    settings = SimpleNamespace(storage=SimpleNamespace(data_dir=Path("/nonexistent")))
    monkeypatch.setattr(
        "igni_core.core.config.organisation_policy.PackTrust.from_settings",
        lambda settings: SimpleNamespace(expects_pack=True),
    )
    OrganisationPolicy.refresh(settings)  # type: ignore[arg-type]
    assert UserModeLimit.current() is PermissionMode.ACCEPT_EDITS

    monkeypatch.setattr(OrganisationPolicy, "_verified_pack", staticmethod(lambda settings: None))
    OrganisationPolicy.refresh(settings)  # type: ignore[arg-type]
    assert UserModeLimit.current() is None, "a person's VM, or no pack, has no limit"
