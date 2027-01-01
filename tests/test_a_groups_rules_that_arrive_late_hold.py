"""A group's rules hold in a session that started before its pack arrived.

A fresh cloud VM loads its settings before it has a token, so its session starts without the group's pack. When the
pack came, only the agents were rebuilt: its allow, ask and deny rules, its limits and its hooks reached nobody until
igni restarted, and a command the organisation denies ran. The sessions here are real, and so are the signed packs.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from igni_core.backend.server import BackendServer
from igni_core.core.config.cli_overrides import CliOverrides, PermissionOverrides
from igni_core.core.config.group_policy.entry import GroupPolicyEntry
from igni_core.core.config.group_policy.pack import GroupPolicyPack
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.organisation_policy import OrganisationPolicy
from igni_core.core.config.permission_eval import PermissionEvaluator
from igni_core.core.config.permission_eval.schemas import (
    PermissionDecision,
    PermissionMode,
    PermissionRule,
)
from igni_core.core.config.settings import Settings
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.hooks.events import HookEvent
from igni_core.core.paths import CONFIG_DIR
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.core.session.core import Session
from tests.group_policy_signing import ISSUER, sign_in, store
from tests.session_factory import STUB_MODEL, stub_project

ALLOW, ASK, DENY, DEFER = (
    PermissionDecision.ALLOW,
    PermissionDecision.ASK,
    PermissionDecision.DENY,
    PermissionDecision.DEFER,
)


@pytest.fixture(autouse=True)
def _no_stray_policy(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


class Vm:
    """One igni: its data directory, its person's own settings, and the sessions it runs."""

    def __init__(self, root: Path, own: dict[str, Any], cli: CliOverrides | None = None) -> None:
        self.data = root / "data"
        self._cli = cli
        self._project = stub_project(root / "proj")
        self._version = int(time.time() * 1000)
        self.credentials = root / "credentials.json"
        config = Path.home() / CONFIG_DIR / "config.yaml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            yaml.safe_dump(
                {
                    "api_url": ISSUER,
                    "auth": {"credentials_file": str(self.credentials)},
                    "models": STUB_MODEL,
                    "storage": {"data_dir": str(self.data)},
                    **own,
                }
            )
        )
        self.settings = self.load()

    def load(self) -> Settings:
        return SettingsLoader.load(cli_overrides=self._cli, project_dir=self._project)

    def session(self, settings: Settings | None = None) -> Session:
        return Session(settings or self.settings, project_dir=self._project)

    def pack_arrives(
        self,
        settings: dict[str, Any],
        *,
        hooks: dict[str, Any] | None = None,
        approvals: ApprovalsPolicy | None = None,
    ) -> None:
        """The token and the group's signed pack come, as a hydrate leaves them."""
        sign_in(self.credentials)
        entries = [_entry("settings", settings)]
        if hooks is not None:
            entries.append(_entry("hooks", hooks))
        self._version += 1
        store(
            self.data / "group-policy",
            GroupPolicyPack(
                group_id="g",
                group_name="G",
                fetched_at=datetime.now(timezone.utc),
                entries=entries,
                approvals=approvals,
            ),
            version=self._version,
        )
        OrganisationPolicy.refresh(self.settings)


def _entry(kind: str, content: dict[str, Any]) -> GroupPolicyEntry:
    return GroupPolicyEntry(
        kind=kind, entry_name=kind, content=json.dumps(content), content_type="json"
    )


@pytest.fixture
def vm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Vm]:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))

    def make(own: dict[str, Any] | None = None, cli: CliOverrides | None = None) -> Vm:
        return Vm(tmp_path, own or {}, cli)

    return make


def _decide(session: Session, command: str) -> PermissionDecision:
    return session.permission_evaluator.evaluate("run_shell_command", {"command": command})


# ── the rules ────────────────────────────────────────────────────────


def test_a_deny_rule_that_arrives_late_is_applied(vm) -> None:
    igni = vm()
    session = igni.session()
    assert _decide(session, "curl https://x") is DEFER

    igni.pack_arrives({"permissions": {"deny": ["Bash(curl *)"]}})

    assert _decide(session, "curl https://x") is DENY


def test_allow_and_ask_rules_and_levels_that_arrive_late_are_applied(vm) -> None:
    igni = vm()
    session = igni.session()

    igni.pack_arrives(
        {
            "permissions": {
                "allow": ["Bash(ls *)"],
                "ask": ["Bash(make *)"],
                "web_fetch": "deny",
            }
        }
    )

    assert _decide(session, "ls src") is ALLOW
    assert _decide(session, "make all") is ASK
    evaluator = session.permission_evaluator
    assert evaluator.evaluate("fetch_url", {"url": "https://x"}) is DENY


def test_the_deny_holds_before_the_packs_looser_mode_does(vm) -> None:
    """The same pack opens Auto: no call waiting on a person may slip out between the two."""
    igni = vm()
    session = igni.session()
    seen: list[PermissionDecision] = []
    session.mode.on_changed(lambda: seen.append(_decide(session, "curl https://x")))

    igni.pack_arrives(
        {"permissions": {"deny": ["Bash(curl *)"]}},
        approvals=ApprovalsPolicy(mode=ApprovalsMode.SANDBOX, set_on="app a"),
    )

    assert session.permission_mode_value == PermissionMode.BYPASS_PERMISSIONS.value
    assert _decide(session, "echo hi") is ALLOW
    assert seen and set(seen) == {DENY}


def test_a_rule_the_pack_no_longer_has_is_gone(vm) -> None:
    igni = vm()
    session = igni.session()
    igni.pack_arrives(
        {"permissions": {"deny": ["Bash(curl *)"], "allow": ["Bash(ls *)"], "read_only": True}}
    )
    assert _decide(session, "touch x") is DENY

    igni.pack_arrives({"permissions": {"allow": ["Bash(pwd)"]}})

    assert _decide(session, "curl https://x") is DEFER
    assert _decide(session, "ls src") is DEFER
    assert _decide(session, "touch x") is DEFER
    assert _decide(session, "pwd") is ALLOW


def test_every_session_of_the_process_is_held_to_it_and_so_is_one_made_later(vm) -> None:
    igni = vm()
    sessions = [igni.session(), igni.session(igni.settings.model_copy(deep=True))]

    igni.pack_arrives({"permissions": {"deny": ["Bash(curl *)"]}})

    assert [_decide(s, "curl https://x") for s in sessions] == [DENY, DENY]
    # A session made later starts on a copy of the process's settings.
    later = PermissionEvaluator.from_permissions(igni.settings.model_copy(deep=True).permissions)
    assert later.evaluate("run_shell_command", {"command": "curl https://x"}) is DENY


def test_a_pack_that_stops_verifying_leaves_the_rules_as_they_were(vm) -> None:
    igni = vm()
    session = igni.session()
    igni.pack_arrives({"permissions": {"deny": ["Bash(curl *)"]}})

    sign_in(igni.credentials, "somebody-else")
    OrganisationPolicy.refresh(igni.settings)
    assert _decide(session, "curl https://x") is DENY

    (igni.data / "group-policy" / "pack.jws").unlink()
    OrganisationPolicy.refresh(igni.settings)
    assert _decide(session, "curl https://x") is DENY


def test_settings_that_do_not_load_open_nothing(vm) -> None:
    igni = vm()
    session = igni.session()

    igni.pack_arrives(
        {"permissions": {"web_fetch": "perhaps"}},
        approvals=ApprovalsPolicy(mode=ApprovalsMode.SANDBOX, set_on="app a"),
    )

    assert session.permission_mode_value == PermissionMode.DEFAULT.value


# ── the person's own, stricter rules ─────────────────────────────────


def test_the_persons_own_stricter_rules_stay(vm) -> None:
    igni = vm(
        {"permissions": {"deny": ["Bash(ssh *)"], "ask": ["Bash(make *)"]}},
        CliOverrides(permissions=PermissionOverrides(web_search="deny")),
    )
    session = igni.session()

    igni.pack_arrives(
        {
            "permissions": {
                "deny": ["Bash(curl *)"],
                "ask": ["Bash(npm *)"],
                "allow": ["Bash(make *)", "Bash(ssh *)"],
                "web_search": "allow",
            }
        }
    )

    assert _decide(session, "curl https://x") is DENY
    assert _decide(session, "ssh host") is DENY
    assert _decide(session, "make all") is ASK
    assert _decide(session, "npm i") is ASK
    assert session.permission_evaluator.evaluate("web_search", {"query": "x"}) is DENY


def test_what_the_person_answered_in_a_dialog_stays(vm) -> None:
    igni = vm()
    session = igni.session()
    for raw, deny in (("Bash(ssh *)", True), ("Bash(ls *)", False)):
        rule = PermissionRule.parse(raw)
        assert rule is not None
        session.permission_evaluator.remember(rule, deny=deny)

    igni.pack_arrives({"permissions": {"deny": ["Bash(curl *)"], "allow": ["Bash(ssh *)"]}})

    assert _decide(session, "ssh host") is DENY
    assert _decide(session, "ls src") is ALLOW


async def test_a_trust_answer_keeps_what_the_command_line_tightened(vm) -> None:
    igni = vm({}, CliOverrides(permissions=PermissionOverrides(web_search="deny")))
    session = igni.session()
    backend = SimpleNamespace(
        project_dir=session.project_dir,
        _session=session,
        controllers=SimpleNamespace(context=SimpleNamespace(use_settings=lambda settings: None)),
    )

    await BackendServer.apply_workspace_trust(backend)  # type: ignore[arg-type]

    assert session.permission_evaluator.evaluate("web_search", {"query": "x"}) is DENY


def test_the_mode_the_person_chose_stays(vm) -> None:
    igni = vm()
    session = igni.session()
    assert session.mode.set_permission_mode(PermissionMode.PLAN.value).changed

    igni.pack_arrives({"permissions": {"deny": ["Bash(curl *)"]}})

    assert session.permission_mode_value == PermissionMode.PLAN.value


# ── the rest of what the pack sets ───────────────────────────────────


async def test_limits_and_safety_that_arrive_late_are_applied(vm) -> None:
    igni = vm()
    session = igni.session()
    limits = session.settings.limits

    igni.pack_arrives(
        {
            "limits": {"max_tool_calls": 3},
            "safety": {"blocked_commands": ["shutdown now"], "protected_paths": ["*.sealed"]},
            "orchestration": {"max_total_agents": 2},
        }
    )

    assert limits.max_tool_calls == 3, "what a turn is measured against is the same object"
    hook = session.main_team.tool_hooks[-1]

    def run_shell_command(command: str) -> str:
        return "ran"

    answer = await hook("run_shell_command", run_shell_command, {"command": "shutdown now"})
    assert "ran" not in str(answer)
    await session.refresh_group_for_step()
    assert session.spawn_budget.max_agents == 2


async def test_a_groups_hook_that_arrives_late_fires_and_one_withdrawn_does_not(vm) -> None:
    igni = vm()
    session = igni.session()
    event = HookEvent.PRE_TOOL_USE.value

    def commands() -> list[str]:
        return [hook.command for hook in session.hooks_map.get(event, [])]

    own = commands()
    hook = {"event": event, "type": "command", "command": "exit 2"}
    igni.pack_arrives({}, hooks=hook)
    await session.refresh_group_for_step()
    assert commands() == [*own, "exit 2"]
    assert session.hook_executor is session.hooks.executor

    igni.pack_arrives({})
    await session.refresh_group_for_step()
    assert commands() == own
