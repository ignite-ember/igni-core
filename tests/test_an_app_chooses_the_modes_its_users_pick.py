"""An app's signed pack chooses the modes the people using it may switch to.

igni server signs ``user_modes`` into the pack an app's VM and its spaces'
poll: the modes besides Ask (always open) its admin switched on — Strict
(``dontAsk``), Plan, Accept edits and Auto (``bypassPermissions``). igni puts
the set in effect with the rest of the organisation's policy, and every
switch a person makes — the RPC, the slash commands, the chip — is refused
for a mode not in it. The agent's own move into plan mode is not a person's
pick and is not refused. A person's pack carries none, so nothing changes
for them.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from igni_core.backend.schemas_permission_mode import PermissionModeState
from igni_core.core.config.group_policy.pack import GroupPolicyPack, SignedPolicy
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.organisation_policy import OrganisationPolicy
from igni_core.core.config.organisation_tiers import OrganisationTiers
from igni_core.core.config.permission_eval.schemas import PermissionMode as M
from igni_core.core.sandbox_approvals.user_modes import SWITCHABLE, UserModes
from igni_core.protocol.schemas.rpc import RpcErrorCode
from tests.scheduled_run_rig import Brain, Rig, ScriptedModel, calm_safety_model
from tests.test_a_host_reads_and_sets_a_sessions_permission_mode import _call, _told


@pytest.fixture(autouse=True)
def no_set_after() -> Iterator[None]:
    yield
    UserModes.set(None)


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


class TestThePackCarriesThem:
    def test_the_modes_an_app_switched_on_are_read(self) -> None:
        pack = _signed(user_modes=["dontAsk", "bypassPermissions"])
        assert pack.user_modes == frozenset({M.DONT_ASK, M.BYPASS_PERMISSIONS})

    def test_a_persons_pack_and_an_older_servers_have_none(self) -> None:
        assert _signed().user_modes is None

    def test_an_empty_set_opens_only_ask(self) -> None:
        assert _signed(user_modes=[]).user_modes == frozenset()

    @pytest.mark.parametrize("value", [["unchecked", "plan"], ["default", "plan"]])
    def test_names_it_may_not_open_are_dropped(self, value: list[str]) -> None:
        assert _signed(user_modes=value).user_modes == frozenset({M.PLAN})

    @pytest.mark.parametrize("value", ["bypassPermissions", 3, {"plan": True}])
    def test_anything_but_a_list_opens_nothing(self, value: object) -> None:
        assert _signed(user_modes=value).user_modes == frozenset()

    def test_the_tiers_hand_them_on(self) -> None:
        tiers = OrganisationTiers(
            managed_path_provider=lambda: None,
            group_policy_fetcher=lambda: _signed(user_modes=["acceptEdits"]),
        )
        assert tiers.user_modes() == frozenset({M.ACCEPT_EDITS})
        none = OrganisationTiers(
            managed_path_provider=lambda: None, group_policy_fetcher=lambda: None
        )
        assert none.user_modes() is None


class TestTheSetInEffect:
    def test_ask_is_always_open(self) -> None:
        UserModes.set(frozenset())
        assert UserModes.refusal(M.DEFAULT) is None
        assert all(UserModes.refusal(m) is not None for m in SWITCHABLE)

    @pytest.mark.parametrize("mode", list(SWITCHABLE))
    def test_each_mode_opens_on_its_own(self, mode: M) -> None:
        UserModes.set(frozenset({mode}))
        assert UserModes.refusal(mode) is None
        assert all(
            UserModes.refusal(other) is not None for other in SWITCHABLE if other is not mode
        )

    def test_unchecked_never_opens(self) -> None:
        UserModes.set(frozenset({M.UNCHECKED, *SWITCHABLE}))
        assert UserModes.refusal(M.UNCHECKED) is not None

    def test_no_set_refuses_nothing(self) -> None:
        UserModes.set(None)
        assert all(UserModes.refusal(m) is None for m in M)
        assert not UserModes.limits()

    def test_every_mode_open_limits_nothing(self) -> None:
        UserModes.set(frozenset(SWITCHABLE))
        assert not UserModes.limits()
        UserModes.set(frozenset({M.PLAN}))
        assert UserModes.limits()

    def test_the_refusal_names_no_organisation(self) -> None:
        UserModes.set(frozenset())
        reason = UserModes.refusal(M.BYPASS_PERMISSIONS) or ""
        assert "organisation" not in reason and "group" not in reason


async def test_a_person_cannot_switch_to_a_mode_the_app_left_off(rig: Rig) -> None:
    UserModes.set(frozenset({M.DONT_ASK}))
    changes = _told(rig)

    for mode in ("bypassPermissions", "acceptEdits", "plan"):
        reply = await _call(rig, "set_permission_mode", {"mode": mode})
        assert reply.code == RpcErrorCode.MODE_REFUSED, mode
    assert rig.backend.session.permission_mode_value == "default"
    assert changes == []
    state = PermissionModeState.model_validate((await _call(rig, "get_permission_mode")).result)
    assert set(state.allowed) == {"default", "dontAsk"}
    assert state.locked_by == "group"


async def test_a_mode_the_app_switched_on_is_a_normal_switch(rig: Rig) -> None:
    UserModes.set(frozenset({M.DONT_ASK, M.BYPASS_PERMISSIONS}))
    reply = await _call(rig, "set_permission_mode", {"mode": "bypassPermissions"})
    assert reply.error is None
    assert rig.backend.session.permission_mode_value == "bypassPermissions"


async def test_the_agents_own_move_into_plan_is_not_refused(rig: Rig) -> None:
    UserModes.set(frozenset())
    switch = rig.backend.session.mode.enter_plan()
    assert not switch.refused
    assert rig.backend.session.permission_mode_value == "plan"


async def test_every_mode_open_says_nobody_limits_it(rig: Rig) -> None:
    UserModes.set(frozenset(SWITCHABLE))
    state = PermissionModeState.model_validate((await _call(rig, "get_permission_mode")).result)
    assert state.locked_by is None


def test_reading_the_organisations_policy_puts_them_in_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        OrganisationPolicy,
        "_verified_pack",
        staticmethod(lambda settings: _signed(user_modes=["plan"])),
    )
    monkeypatch.setattr(
        "igni_core.core.config.organisation_policy.PackTrust.from_settings",
        lambda settings: SimpleNamespace(expects_pack=True),
    )
    settings = SimpleNamespace(storage=SimpleNamespace(data_dir=Path("/nonexistent")))
    OrganisationPolicy.refresh(settings)  # type: ignore[arg-type]
    assert UserModes.current() == frozenset({M.PLAN})

    monkeypatch.setattr(OrganisationPolicy, "_verified_pack", staticmethod(lambda settings: None))
    OrganisationPolicy.refresh(settings)  # type: ignore[arg-type]
    assert UserModes.current() is None, "a person's VM, or no pack, has no set"
