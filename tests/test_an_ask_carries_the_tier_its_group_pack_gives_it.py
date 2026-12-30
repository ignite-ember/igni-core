"""Each ask carries a risk tier from the group pack, fixed when it is raised.

The pack's ``approvals.tiers`` is an ordered list of ``{match, tier}``:
``match`` is a ``Tool(pattern)`` rule, matched as the permission rules are,
or a permission category; the first rule that matches wins. An ask no rule
matches is tier 1, and so is an ask whose rule says 0. A tier is a label:
it never changes whether a call is asked, allowed or refused. The ask also
names the pack it was raised under (``policy_etag``), and an open ask keeps
both when the pack changes — on every window it is shown to, and after a
restart reads it back from the journal.

The pack, the loader, the controller, the store and the journal are real;
the Agno requirements are real; the team is never run.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
import rfc8785
from agno.models.response import ToolExecution
from agno.run.requirement import RunRequirement

from igni_core.backend.hitl_controller import HitlController
from igni_core.backend.pending_requirements_store import PendingRequirementsStore
from igni_core.core.approvals.action_digest import ActionDigest
from igni_core.core.approvals.journal import ApprovalJournal
from igni_core.core.config.group_policy.pack import GroupPolicyPack, SignedPolicy
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.permission_eval import PermissionEvaluator, PermissionMode
from igni_core.core.config.schemas.permissions import PermissionsConfig
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.db.database import Database
from igni_core.core.db.urls import DatabaseUrl
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.live_session import LiveSessionPolicy
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy, TierRule
from igni_core.core.sandbox_approvals.tiers import ApprovalTiers
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.protocol import messages as msg
from tests.storage_backends import Scopes

SESSION = "s-1"
ETAG = 'W/"pack-7"'
TIERS = [
    {"match": "git_destructive", "tier": 3},
    {"match": "Bash(git status*)", "tier": 0},
    {"match": "shell_execute", "tier": 2},
    {"match": "edit_file(*.lock)", "tier": 3},
]


@pytest.fixture(autouse=True)
def _no_vm_policy(monkeypatch: pytest.MonkeyPatch):
    """No stray managed file, and no policy left behind by a test."""
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


def _pack(approvals: dict[str, Any] | None, etag: str | None = None) -> GroupPolicyPack:
    signed = SignedPolicy.model_validate(
        {
            "group_id": "g",
            "group_name": "QA",
            "fetched_at": datetime.now(UTC).isoformat(),
            "entries": [],
            "approvals": approvals,
        }
    )
    return GroupPolicyPack.from_signed(signed, etag=etag)


def _policy(tiers: list[dict[str, Any]], mode: str = "ask") -> ApprovalsPolicy:
    policy = ApprovalsPolicy.read({"mode": mode, "tiers": tiers})
    assert policy is not None
    return policy


def _requirement(tool: str = "run_shell_command", **args: Any) -> RunRequirement:
    return RunRequirement(
        tool_execution=ToolExecution(
            tool_name=tool, tool_args=args or {"command": "make"}, requires_confirmation=True
        )
    )


def _controller(
    store: PendingRequirementsStore | None = None,
    evaluator: PermissionEvaluator | None = None,
) -> tuple[HitlController, PendingRequirementsStore]:
    session = SimpleNamespace(
        session_id=SESSION,
        sub_agent_hitl=SubAgentHITLCoordinator(),
        permission_evaluator=evaluator,
    )
    store = store or PendingRequirementsStore()
    return HitlController(session, store), store  # type: ignore[arg-type]


async def _ask(controller: HitlController, *reqs: RunRequirement) -> list[msg.HITLRequest]:
    result = await controller.handle_pause(  # type: ignore[arg-type]
        SimpleNamespace(run_id="run-1", active_requirements=list(reqs))
    )
    return [r for m in result.messages if isinstance(m, msg.RunPaused) for r in m.requirements]


def _waiting(controller: HitlController) -> dict[str, msg.HITLRequest]:
    return {r.requirement_id: r for m in controller.waiting_messages() for r in m.requirements}


# ── The pack ──────────────────────────────────────────────────────


def test_the_pack_reads_its_tier_rules_in_order_and_the_signing_tier() -> None:
    pack = _pack({"mode": "ask", "tiers": TIERS, "require_signed_from_tier": 2})

    assert pack.approvals is not None
    assert pack.approvals.tiers == (
        TierRule(match="git_destructive", tier=3),
        TierRule(match="Bash(git status*)", tier=0),
        TierRule(match="shell_execute", tier=2),
        TierRule(match="edit_file(*.lock)", tier=3),
    )
    assert pack.approvals.require_signed_from_tier == 2


def test_a_pack_without_tiers_has_none_and_no_signing_tier() -> None:
    pack = _pack({"mode": "sandbox"})

    assert pack.approvals is not None
    assert pack.approvals.tiers == ()
    assert pack.approvals.require_signed_from_tier is None


@pytest.mark.parametrize("signing", [0, 4, "2", True, 2.0])
def test_a_tier_igni_cannot_read_is_left_out_and_the_policy_still_holds(
    signing: Any, caplog: pytest.LogCaptureFixture
) -> None:
    tiers = [
        {"match": "Bash(rm *)", "tier": 3},
        {"match": "Bash(", "tier": 2},
        {"match": "edit_file", "tier": 4},
        {"match": "edit_file", "tier": "2"},
        "shell_execute",
    ]
    with caplog.at_level(logging.WARNING):
        pack = _pack({"mode": "sandbox", "tiers": tiers, "require_signed_from_tier": signing})

    # The policy is not refused for a label: the VM keeps its mode.
    assert pack.approvals is not None and pack.approvals.mode is ApprovalsMode.SANDBOX
    assert pack.approvals.tiers == (TierRule(match="Bash(rm *)", tier=3),)
    assert pack.approvals.require_signed_from_tier is None
    assert caplog.text.count("approvals.tiers entry") == 4
    assert "require_signed_from_tier" in caplog.text


# ── The tier of an ask ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("tool", "args", "tier"),
    [
        # A category matches what it governs: the first rule wins over the
        # shell_execute rule that matches too.
        ("run_shell_command", {"command": "git reset --hard HEAD~1"}, 3),
        ("run_shell_command", {"command": "cd repo && git clean -fdx"}, 3),
        ("run_shell_command", {"command": "make test"}, 2),
        # A Tool(pattern) rule matches as the permission rules do, friendly
        # names included (Bash is run_shell_command); one that says 0 says 1.
        ("run_shell_command", {"command": "git status --short"}, 1),
        ("edit_file", {"file_path": "uv.lock"}, 3),
        # No rule matches.
        ("edit_file", {"file_path": "README.md"}, 1),
        ("fetch_url", {"url": "https://example.test"}, 1),
    ],
)
def test_the_first_rule_that_matches_gives_the_tier(
    tool: str, args: dict[str, Any], tier: int
) -> None:
    assert ApprovalTiers.of(_policy(TIERS)).tier_of(tool, args) == tier


def test_without_a_policy_or_its_tiers_every_ask_is_tier_1() -> None:
    call = ("run_shell_command", {"command": "git push --force"})
    assert ApprovalTiers.of(None).tier_of(*call) == 1
    assert ApprovalTiers.of(_policy([])).tier_of(*call) == 1


def test_a_rule_that_says_0_labels_its_asks_1_and_says_so_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tiers = ApprovalTiers.of(_policy([{"match": "Bash", "tier": 0}]))

    with caplog.at_level(logging.DEBUG, logger="igni_core.core.sandbox_approvals.tiers"):
        assert tiers.tier_of("run_shell_command", {"command": "ls"}) == 1

    (record,) = caplog.records
    assert record.levelno == logging.DEBUG and "says 0" in record.getMessage()


# ── An ask raised ─────────────────────────────────────────────────


async def test_a_paused_call_is_asked_with_its_tier_its_pack_and_its_call() -> None:
    SettingsLoader.load(
        group_policy_fetcher=lambda: _pack({"mode": "ask", "tiers": TIERS}, etag=ETAG)
    )
    controller, _ = _controller()

    (asked,) = await _ask(controller, _requirement(command="git push --force origin main"))

    assert asked.tier == 3
    assert asked.policy_etag == ETAG
    assert asked.action_digest == ActionDigest.of(
        "run_shell_command", {"command": "git push --force origin main"}
    )
    # 16 random bytes, base64url without padding.
    assert len(asked.nonce) == 22 and "=" not in asked.nonce


async def test_each_ask_has_a_nonce_of_its_own() -> None:
    controller, _ = _controller()

    one, two = await _ask(controller, _requirement(), _requirement())

    assert one.action_digest == two.action_digest
    assert one.nonce != two.nonce


def test_a_pack_without_an_etag_is_named_by_the_sha256_of_its_approvals_section() -> None:
    policy = _policy(TIERS)
    ApprovalsInEffect.publish(policy, None)

    section = rfc8785.dumps(policy.model_dump(mode="json"))
    assert ApprovalsInEffect.policy_etag() == hashlib.sha256(section).hexdigest()
    assert json.loads(section)["tiers"][0] == {"match": "git_destructive", "tier": 3}

    ApprovalsInEffect.publish(policy, None, etag=ETAG)
    assert ApprovalsInEffect.policy_etag() == ETAG
    ApprovalsInEffect.publish(None, None)
    assert ApprovalsInEffect.policy_etag() is None


async def test_without_a_pack_an_ask_is_tier_1_under_no_policy() -> None:
    controller, _ = _controller()

    (asked,) = await _ask(controller, _requirement(command="git reset --hard"))

    assert (asked.tier, asked.policy_etag) == (1, None)


@pytest.mark.parametrize(
    ("rules", "confirmed"),
    [({"allow": ["Bash(git reset*)"]}, True), ({"deny": ["Bash(git reset*)"]}, False)],
)
async def test_a_tier_never_changes_whether_a_call_is_asked(
    rules: dict[str, list[str]], confirmed: bool
) -> None:
    ApprovalsInEffect.publish(
        _policy([{"match": "git_destructive", "tier": 3}, {"match": "Bash", "tier": 0}]), None
    )
    controller, store = _controller(evaluator=PermissionEvaluator.from_strings(**rules))
    req = _requirement(command="git reset --hard")

    assert await _ask(controller, req) == []
    assert req.confirmation is confirmed
    assert store.pending_ids() == []


def test_a_change_to_the_tiers_alone_does_not_move_a_sessions_mode() -> None:
    perms = PermissionsConfig()
    moves: list[PermissionMode] = []
    live = LiveSessionPolicy(lambda: perms, chosen=lambda: None, on_move=moves.append)
    ApprovalsInEffect.publish(_policy([], mode="sandbox"), None)
    live.start()

    live.apply(_policy(TIERS, mode="sandbox"), None)
    live.apply(_policy([{"match": "Bash", "tier": 3}], mode="sandbox"), None)

    assert moves == [PermissionMode.BYPASS_PERMISSIONS]
    live.apply(_policy(TIERS, mode="rules"), None)
    assert moves == [PermissionMode.BYPASS_PERMISSIONS, PermissionMode.DONT_ASK]


# ── An open ask keeps its tier ────────────────────────────────────


async def test_an_open_ask_keeps_its_tier_and_pack_when_the_pack_changes() -> None:
    ApprovalsInEffect.publish(_policy(TIERS), None, etag=ETAG)
    controller, _ = _controller()
    (before,) = await _ask(controller, _requirement(command="make deploy"))
    assert before.tier == 2

    ApprovalsInEffect.publish(_policy([{"match": "Bash", "tier": 3}]), None, etag='W/"pack-8"')
    (after,) = await _ask(controller, _requirement(command="make deploy"))

    waiting = _waiting(controller)
    assert (waiting[before.requirement_id].tier, waiting[before.requirement_id].policy_etag) == (
        2,
        ETAG,
    )
    assert waiting[before.requirement_id].nonce == before.nonce
    assert (after.tier, after.policy_etag) == (3, 'W/"pack-8"')


async def test_an_ask_read_back_after_a_restart_carries_the_tier_it_was_raised_with(
    database_url: DatabaseUrl,
) -> None:
    db = Database(database_url, scope=Scopes.fresh())
    ApprovalsInEffect.publish(_policy(TIERS), None, etag=ETAG)
    controller, _ = _controller(
        PendingRequirementsStore(ApprovalJournal(db), session_id=lambda: SESSION)
    )
    (asked,) = await _ask(controller, _requirement(command="git branch -D old"))

    # The pack changes, and igni restarts.
    ApprovalsInEffect.publish(_policy([{"match": "Bash", "tier": 1}]), None, etag='W/"pack-9"')
    restarted = PendingRequirementsStore(ApprovalJournal(db), session_id=lambda: SESSION)
    restarted.restore(SESSION)
    replayed = _waiting(_controller(restarted)[0])[asked.requirement_id]

    assert replayed.tier == 3
    assert replayed.policy_etag == ETAG
    assert (replayed.action_digest, replayed.nonce) == (asked.action_digest, asked.nonce)


# ── From which tier a decision is to be signed ────────────────────


def _signing(tiers: list[dict[str, Any]], signed_from: int) -> ApprovalsPolicy:
    policy = ApprovalsPolicy.read(
        {"mode": "ask", "tiers": tiers, "require_signed_from_tier": signed_from}
    )
    assert policy is not None
    return policy


async def test_an_ask_keeps_the_tier_its_pack_wants_decisions_signed_from() -> None:
    ApprovalsInEffect.publish(_signing(TIERS, 2), None, etag=ETAG)
    controller, _ = _controller()

    (asked,) = await _ask(controller, _requirement(command="make deploy"))

    assert (asked.tier, asked.signed_from_tier) == (2, 2)


async def test_without_a_signing_tier_an_ask_says_none() -> None:
    ApprovalsInEffect.publish(_policy(TIERS), None, etag=ETAG)
    controller, _ = _controller()

    (asked,) = await _ask(controller, _requirement(command="make deploy"))

    assert asked.signed_from_tier is None


async def test_an_ask_read_back_after_a_restart_keeps_the_signing_tier_it_was_raised_with(
    database_url: DatabaseUrl,
) -> None:
    db = Database(database_url, scope=Scopes.fresh())
    ApprovalsInEffect.publish(_signing(TIERS, 2), None, etag=ETAG)
    controller, _ = _controller(
        PendingRequirementsStore(ApprovalJournal(db), session_id=lambda: SESSION)
    )
    (asked,) = await _ask(controller, _requirement(command="git branch -D old"))

    # The pack stops asking for signatures, and igni restarts.
    ApprovalsInEffect.publish(_policy(TIERS), None, etag='W/"pack-9"')
    restarted = PendingRequirementsStore(ApprovalJournal(db), session_id=lambda: SESSION)
    restarted.restore(SESSION)
    replayed = _waiting(_controller(restarted)[0])[asked.requirement_id]

    assert replayed.signed_from_tier == 2
