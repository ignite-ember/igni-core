"""``unchecked`` runs every tool call with no check at all, and only where allowed.

Closed unless every organisation tier that reaches the machine allows it:
a verified group pack's ``allow_unchecked`` when igni is set up for an igni
server, the managed file's ``permissions.allow_unchecked`` where one is
deployed. A desktop with neither may enter it. It is never a starting mode,
and no workflow, scheduled task or the agent itself can select it.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from igni_core.backend.cmd_help import help_overview
from igni_core.backend.command_handler import CommandHandler
from igni_core.backend.schemas_workflows import WorkflowRunRequest
from igni_core.core.config.group_policy.pack import GroupPolicyPack, SignedPolicy
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.organisation_policy import OrganisationPolicy
from igni_core.core.config.organisation_tiers import OrganisationTiers
from igni_core.core.config.permission_eval import (
    PermissionDecision,
    PermissionEvaluator,
    PermissionMode,
)
from igni_core.core.config.permission_eval.mode_policy import ModePolicy
from igni_core.core.config.schemas.safety import SafetyConfig
from igni_core.core.config.settings import Settings
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.hooks.executor import HookExecutor
from igni_core.core.hooks.subagent_tool_hook import SubAgentToolHook
from igni_core.core.hooks.tool_hook import ToolEventHook
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.session.broadcast import BroadcastBus
from igni_core.core.session.core import Session
from igni_core.core.tools.slash import SlashCommandTool
from igni_core.core.utils.audit import AuditLogger
from igni_core.core.utils.tool_audit import ToolAudit
from igni_core.protocol.messages import CommandResultKind
from tests.session_coordinators import wire_coordinators

UNCHECKED = PermissionMode.UNCHECKED
OPEN = ModePolicy(allow_unchecked=True)


@pytest.fixture(autouse=True)
def _no_managed_file(monkeypatch):
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))


def _managed(tmp_path: Path, monkeypatch, text: str) -> None:
    path = tmp_path / "managed-settings.yaml"
    path.write_text(text)
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: path))


def _pack(*, allow_unchecked: Any = None, settings: dict | None = None) -> GroupPolicyPack:
    fields: dict[str, Any] = {}
    if allow_unchecked is not None:
        fields["allow_unchecked"] = allow_unchecked
    entries = []
    if settings is not None:
        entries = [
            {
                "kind": "settings",
                "entry_name": "modes",
                "content": json.dumps(settings),
                "content_type": "json",
            }
        ]
    return GroupPolicyPack(
        group_id="g", group_name="Ops", fetched_at=datetime.now(UTC), entries=entries, **fields
    )


def _session(settings: Settings) -> Session:
    session = Session.__new__(Session)
    session.settings = settings
    session.broadcast_bus = BroadcastBus()
    session.permission_evaluator = PermissionEvaluator.from_strings(mode=settings.permissions.mode)
    wire_coordinators(session)
    return session


def _load(tmp_path: Path, *, api_url: str = "", pack: GroupPolicyPack | None = None) -> Settings:
    if api_url:
        home = Path.home() / ".igni"
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text(f"api_url: {api_url}\n")
    return SettingsLoader.load(project_dir=tmp_path, group_policy_fetcher=lambda: pack)


class TestThePolicy:
    def test_the_empty_policy_refuses_it(self):
        assert ModePolicy().refusal(UNCHECKED) is not None
        assert "allow_unchecked" in ModePolicy().refusal(UNCHECKED)

    def test_with_no_organisation_at_all_it_is_open(self):
        assert ModePolicy.from_tiers({}, {}, expects_pack=False).refusal(UNCHECKED) is None

    def test_by_default_a_group_is_assumed_and_nothing_allows_it(self):
        assert ModePolicy.from_tiers({}, {}).refusal(UNCHECKED) is not None

    def test_a_server_without_a_verified_pack_refuses_it(self):
        policy = ModePolicy.from_tiers({}, {}, expects_pack=True, pack_allows_unchecked=False)
        assert "group policy" in policy.refusal(UNCHECKED)

    def test_a_verified_pack_that_allows_it_opens_it(self):
        policy = ModePolicy.from_tiers({}, {}, expects_pack=True, pack_allows_unchecked=True)
        assert policy.refusal(UNCHECKED) is None

    @pytest.mark.parametrize("value", [None, False, "true", 1])
    def test_a_managed_file_must_say_true_itself(self, value):
        managed = {"permissions": {"allow_unchecked": value}}
        policy = ModePolicy.from_tiers(managed, {}, expects_pack=False)
        assert "managed settings" in policy.refusal(UNCHECKED)

    def test_a_managed_true_opens_it_where_no_server_is_set_up(self):
        managed = {"permissions": {"allow_unchecked": True}}
        assert ModePolicy.from_tiers(managed, {}, expects_pack=False).refusal(UNCHECKED) is None

    def test_a_managed_true_does_not_stand_in_for_the_pack(self):
        managed = {"permissions": {"allow_unchecked": True}}
        policy = ModePolicy.from_tiers(managed, {}, expects_pack=True)
        assert policy.refusal(UNCHECKED) is not None

    @pytest.mark.parametrize("tier", ["managed", "group"])
    def test_bypass_turned_off_closes_it_even_when_allowed(self, tier):
        off = {"permissions": {"allow_bypass": False, "allow_unchecked": True}}
        managed, group = (off, {}) if tier == "managed" else ({}, off)
        policy = ModePolicy.from_tiers(
            managed, group, expects_pack=True, pack_allows_unchecked=True
        )
        assert "allow_bypass" in policy.refusal(UNCHECKED)

    def test_any_floor_closes_it(self):
        policy = ModePolicy.from_tiers(
            {}, {"permissions": {"mode": "bypassPermissions"}}, pack_allows_unchecked=True
        )
        assert policy.refusal(UNCHECKED) is not None

    def test_it_is_never_a_starting_mode(self):
        assert OPEN.clamp_start(UNCHECKED) is PermissionMode.DEFAULT
        assert OPEN.clamp(UNCHECKED) is UNCHECKED

    def test_refused_while_running_it_falls_back_to_ask(self):
        assert ModePolicy().clamp(UNCHECKED) is PermissionMode.DEFAULT


class TestThePack:
    @pytest.mark.parametrize(("value", "allows"), [(True, True), ("true", False), (1, False)])
    def test_only_a_literal_true_allows_it(self, value, allows):
        assert _pack(allow_unchecked=value).allow_unchecked is allows
        assert SignedPolicy(allow_unchecked=value).allow_unchecked is allows

    def test_a_pack_without_it_does_not_allow_it(self):
        assert _pack().allow_unchecked is False

    def test_the_signed_content_carries_it(self):
        pack = GroupPolicyPack.from_signed(SignedPolicy(group_id="g", allow_unchecked=True))
        assert pack.allow_unchecked is True

    def test_a_settings_entry_cannot_allow_it(self):
        tiers = OrganisationTiers(
            managed_path_provider=lambda: None,
            group_policy_fetcher=lambda: _pack(settings={"permissions": {"allow_unchecked": True}}),
        )
        assert tiers.mode_policy(expects_pack=True).refusal(UNCHECKED) is not None

    def test_the_tiers_read_the_pack_s_switch(self):
        tiers = OrganisationTiers(
            managed_path_provider=lambda: None,
            group_policy_fetcher=lambda: _pack(allow_unchecked=True),
        )
        assert tiers.mode_policy(expects_pack=True).refusal(UNCHECKED) is None


class TestEnteringIt:
    async def test_refused_without_the_organisation_s_permission(self, tmp_path):
        settings = _load(tmp_path, api_url="https://igni.example", pack=_pack())
        session = _session(settings)

        result = await CommandHandler(session).handle("/unchecked on")

        assert result.kind is CommandResultKind.ERROR
        assert "allow_unchecked" in result.content
        assert session.permission_evaluator.mode is PermissionMode.DEFAULT

    async def test_refused_when_the_pack_cannot_be_verified(self, tmp_path):
        settings = _load(tmp_path, api_url="https://igni.example", pack=None)
        session = _session(settings)

        result = await CommandHandler(session).handle("/unchecked on")

        assert result.kind is CommandResultKind.ERROR
        assert session.permission_evaluator.mode is PermissionMode.DEFAULT

    async def test_refused_when_the_stored_pack_does_not_verify(self, tmp_path):
        settings = Settings(api_url="https://igni.example")
        settings.storage.data_dir = str(tmp_path / "data")
        ApprovalsInEffect.publish(None, OPEN)

        OrganisationPolicy.refresh(settings)

        assert ApprovalsInEffect.limits().refusal(UNCHECKED) is not None

    async def test_entered_with_the_organisation_s_permission(self, tmp_path):
        settings = _load(tmp_path, api_url="https://igni.example", pack=_pack(allow_unchecked=True))
        session = _session(settings)

        result = await CommandHandler(session).handle("/unchecked on")

        assert result.kind is CommandResultKind.MARKDOWN
        assert session.permission_evaluator.mode is UNCHECKED
        await CommandHandler(session).handle("/unchecked off")
        assert session.permission_evaluator.mode is PermissionMode.DEFAULT

    async def test_entered_on_a_desktop_with_no_organisation(self, tmp_path):
        settings = _load(tmp_path)
        session = _session(settings)

        await CommandHandler(session).handle("/unchecked on")

        assert session.permission_evaluator.mode is UNCHECKED

    def test_a_configured_mode_never_starts_a_session_in_it(self, tmp_path):
        (tmp_path / ".igni").mkdir()
        home = Path.home() / ".igni"
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("permissions:\n  mode: unchecked\n")

        settings = SettingsLoader.load(project_dir=tmp_path, group_policy_fetcher=lambda: None)

        assert settings.permissions.mode == "default"

    async def test_revoked_mid_session_the_next_call_is_asked_about(self, tmp_path):
        session = _session(_load(tmp_path))
        await CommandHandler(session).handle("/unchecked on")
        assert session.permission_evaluator.mode is UNCHECKED

        ApprovalsInEffect.publish(None, ModePolicy())

        assert session.permission_evaluator.mode is PermissionMode.DEFAULT

    async def test_the_agent_cannot_enter_it(self, tmp_path):
        session = _session(_load(tmp_path))

        reply = await SlashCommandTool(session).slash_command("/unchecked on")

        assert reply.startswith("Error: /unchecked is not invocable")
        assert session.permission_evaluator.mode is PermissionMode.DEFAULT

    def test_help_does_not_list_it(self):
        assert "/unchecked" not in help_overview()
        assert "/bypass" in help_overview()

    def test_a_workflow_cannot_select_it(self):
        with pytest.raises(ValidationError):
            WorkflowRunRequest.model_validate({"name": "w", "approvals": "unchecked"})

    def test_a_scheduled_task_cannot_select_it(self):
        with pytest.raises(ValueError):
            TaskRunMode("unchecked")


class TestWhatItRuns:
    @pytest.fixture(autouse=True)
    def _allowed(self):
        ApprovalsInEffect.publish(None, OPEN)

    def test_deny_ask_and_confirmation_rules_are_not_read(self):
        settings = Settings()
        evaluator = PermissionEvaluator.from_permissions(settings.permissions)
        evaluator.deny.extend(PermissionEvaluator.from_strings(deny=["Bash(rm *)"]).deny)
        evaluator.set_mode(UNCHECKED)

        for command in ("rm -rf build", "git push origin main", "terraform apply"):
            outcome = evaluator.evaluate_outcome("run_shell_command", {"command": command})
            assert outcome.decision is PermissionDecision.ALLOW, command

    def test_the_same_rules_still_hold_in_bypass(self):
        evaluator = PermissionEvaluator.from_strings(
            mode=PermissionMode.BYPASS_PERMISSIONS, deny=["Bash(rm *)"]
        )
        decision = evaluator.evaluate("run_shell_command", {"command": "rm -rf build"})
        assert decision is PermissionDecision.DENY

    async def test_a_protected_path_write_and_a_blocked_command_run_and_name_the_mode(
        self, tmp_path
    ):
        log = tmp_path / "audit.log"
        audit_settings = Settings()
        audit_settings.storage.audit_log = str(log)
        audit = ToolAudit(AuditLogger(audit_settings), lambda: "s-1")
        evaluator = PermissionEvaluator.from_strings(mode=UNCHECKED)
        safety = SafetyConfig()
        hook = ToolEventHook(
            HookExecutor({}),
            session_id="s-1",
            protected_paths=list(safety.protected_paths),
            blocked_commands=list(safety.blocked_commands),
            permission_evaluator=evaluator,
            audit=audit,
        )
        ran: list[str] = []

        await hook(
            name="save_file", func=lambda **_: ran.append("save"), args={"file_name": ".env"}
        )
        await hook(
            name="run_shell_command",
            func=lambda **_: ran.append("shell"),
            args={"command": "rm -rf /"},
        )

        assert ran == ["save", "shell"]
        entries = [json.loads(line) for line in log.read_text().splitlines()]
        assert [e["details"]["mode"] for e in entries] == ["unchecked", "unchecked"]
        assert {e["details"]["decided_by"] for e in entries} == {"mode"}

    async def test_out_of_it_the_same_calls_are_blocked(self):
        safety = SafetyConfig()
        hook = ToolEventHook(
            HookExecutor({}),
            session_id="s-1",
            protected_paths=list(safety.protected_paths),
            blocked_commands=list(safety.blocked_commands),
            permission_evaluator=PermissionEvaluator.from_strings(
                mode=PermissionMode.BYPASS_PERMISSIONS
            ),
        )
        ran: list[str] = []

        await hook(
            name="save_file", func=lambda **_: ran.append("save"), args={"file_name": ".env"}
        )
        await hook(
            name="run_shell_command",
            func=lambda **_: ran.append("shell"),
            args={"command": "rm -rf /"},
        )

        assert ran == []

    async def test_refused_by_the_policy_the_safety_stages_hold(self):
        ApprovalsInEffect.publish(None, ModePolicy())
        safety = SafetyConfig()
        hook = ToolEventHook(
            HookExecutor({}),
            session_id="s-1",
            protected_paths=list(safety.protected_paths),
            blocked_commands=list(safety.blocked_commands),
            permission_evaluator=PermissionEvaluator.from_strings(mode=UNCHECKED),
        )
        ran: list[str] = []

        await hook(
            name="run_shell_command",
            func=lambda **_: ran.append("shell"),
            args={"command": "rm -rf /"},
        )

        assert ran == []

    async def test_a_sub_agent_s_calls_skip_the_safety_lists_exactly_when_unchecked(self):
        mode = {"unchecked": True}
        hook = SubAgentToolHook(
            None, "s-1", safety=SafetyConfig(), unchecked=lambda: mode["unchecked"]
        )
        ran: list[str] = []

        await hook(
            name="run_shell_command", func=lambda **_: ran.append("a"), args={"command": "rm -rf /"}
        )
        mode["unchecked"] = False
        blocked = await hook(
            name="run_shell_command", func=lambda **_: ran.append("b"), args={"command": "rm -rf /"}
        )

        assert ran == ["a"]
        assert "Blocked" in str(blocked)
