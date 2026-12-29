"""A person's asks expire (CORE-7).

Guard asks under an unattended policy were declined after
``guard_wait_seconds``; a person's asks waited for ever. Now each tier rule
of the group pack's ``approvals.tiers`` may carry ``ttl_seconds``, every ask
carries ``expires_at`` (on its ``hitl_request`` and its journal row), and an
ask nobody answered by then is declined: the call does not run, every window
is told the ask is resolved, and the model reads that the request expired.
An ask kept for DocChain is settled ``expired`` there first, so a decision
read afterwards is never acted on.

With no ``ttl_seconds``, a pack that sends asks to DocChain gives the 24
hours an ask published there always had; any other ask waits until it is
answered, as before.

The backend parts are real: the app's orchestrator over a real backend whose
main agent, a real Agno agent with a scripted model, pauses on tools that
need confirmation; the journal is the project's database; DocChain is an
HTTP fake behind the real client. Only the clock is the test's.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from agno.models.response import ToolExecution
from agno.run.requirement import RunRequirement

from igni_core.backend.ask_expiry import AskExpiry
from igni_core.backend.docchain_approvals import ASK_LIFETIME_SECONDS, DocChainApprovals
from igni_core.core.activity import ActivityRegistry
from igni_core.core.approvals.ask_stamp import AskStamp
from igni_core.core.approvals.declined import expired_note
from igni_core.core.approvals.docchain.client import DocChainClient
from igni_core.core.approvals.docchain.store import EXPIRED
from igni_core.core.approvals.journal import ApprovalJournal
from igni_core.core.approvals.records import ApprovalOrigin
from igni_core.core.config.permission_eval import PermissionEvaluator, PermissionMode
from igni_core.core.db.database import Database
from igni_core.core.db.locator import StorageLocator
from igni_core.core.hitl.models import PushedQuestion
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import (
    DEFAULT_ASK_TTL_SECONDS,
    ApprovalsPolicy,
    TierRule,
)
from igni_core.core.session.tool_approval import ToolCallApprovalChannel
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.utils.tool_audit import DecidedBy
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.envelope import Standing
from tests.test_a_mode_change_continues_the_main_agents_waiting_run import _Rig
from tests.test_an_ask_is_decided_in_docchain import AGENT_TOKEN, FakeDocChain

PERSON = "u-ada"
PROJECT = "p-asks"
TTL = 600


class Clock:
    """The test's clock: now, or later."""

    def __init__(self) -> None:
        self.now = float(int(time.time()))

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _no_stray_policy():
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


def _pack(*rules: dict[str, Any], docchain_project: str | None = None) -> ApprovalsPolicy:
    policy = ApprovalsPolicy.model_validate(
        {"mode": "ask", "tiers": list(rules), "docchain_project": docchain_project}
    )
    ApprovalsInEffect.publish(policy, None)
    return policy


# ── The pack's ttl_seconds, and each ask's expires_at ────────────


def test_an_ask_expires_its_tier_rules_ttl_after_it_was_raised() -> None:
    _pack({"match": "Bash(rm *)", "tier": 3, "ttl_seconds": TTL}, {"match": "edit_file", "tier": 2})

    stamp = AskStamp.raise_for("run_shell_command", {"command": "rm -rf build"}, now=1_000)

    assert (stamp.tier, stamp.expires_at) == (3, 1_000 + TTL)
    edit = AskStamp.raise_for("edit_file", {"path": "a.py"}, now=1_000)
    assert (edit.tier, edit.expires_at) == (2, None), "no ttl, no DocChain: it waits as before"


def test_without_a_ttl_an_ask_the_pack_sends_to_docchain_keeps_its_24_hours() -> None:
    _pack({"match": "edit_file", "tier": 2}, docchain_project=PROJECT)

    stamp = AskStamp.raise_for("edit_file", {"path": "a.py"}, now=1_000)

    assert stamp.expires_at == 1_000 + DEFAULT_ASK_TTL_SECONDS == 1_000 + ASK_LIFETIME_SECONDS


def test_without_a_pack_an_ask_never_expires() -> None:
    assert AskStamp.raise_for("edit_file", {"path": "a.py"}).expires_at is None


@pytest.mark.parametrize("unreadable", [0, -60, "1h", 1.5, True, [60]])
def test_a_ttl_igni_cannot_read_is_ignored_and_the_rule_keeps_its_tier(
    unreadable: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    _pack({"match": "Bash(rm *)", "tier": 3, "ttl_seconds": unreadable})

    stamp = AskStamp.raise_for("run_shell_command", {"command": "rm -rf build"}, now=1_000)

    assert (stamp.tier, stamp.expires_at) == (3, None), "the tier, and its signature, stay"
    assert "ttl_seconds" in caplog.text


def test_a_rule_without_a_ttl_is_dumped_as_the_pack_wrote_it() -> None:
    """A pack with no ``ttl_seconds`` names its asks as it did before the field existed."""
    assert TierRule(match="edit_file", tier=2).model_dump() == {"match": "edit_file", "tier": 2}
    assert TierRule(match="edit_file", tier=2, ttl_seconds=60).model_dump() == {
        "match": "edit_file",
        "tier": 2,
        "ttl_seconds": 60,
    }


def test_a_ttl_changes_the_policy_an_ask_says_it_was_raised_under() -> None:
    _pack({"match": "edit_file", "tier": 2})
    without = ApprovalsInEffect.policy_etag()
    _pack({"match": "edit_file", "tier": 2, "ttl_seconds": 60})

    assert ApprovalsInEffect.policy_etag() != without


async def test_the_journal_keeps_when_an_ask_expires_and_a_restart_reads_it_back(
    tmp_path: Path,
) -> None:
    journal = ApprovalJournal(tmp_path / "state.db")
    request = AskStamp(tier=2, action_digest="ab", nonce="n", expires_at=5_000).on(
        msg.HITLRequest(requirement_id="q1", tool_name="deploy")
    )
    await journal.record(
        requirement_id="q1",
        session_id="s1",
        run_id="r1",
        origin=ApprovalOrigin.MAIN,
        requirement=RunRequirement(tool_execution=ToolExecution(tool_name="deploy")),
        request=request,
    )

    (stored,) = ApprovalJournal(tmp_path / "state.db").waiting("s1")
    assert stored.request is not None and stored.request.expires_at == 5_000
    assert journal.expired(4_999) == []
    assert [(a.session_id, a.requirement_id) for a in journal.expired(5_000)] == [("s1", "q1")]
    assert journal.next_expiry(4_000) == 5_000
    assert journal.next_expiry(5_000) is None


# ── The main agent's ask, declined once it expired ───────────────


class Expiring:
    """A real backend paused on the person, and the app's expiry loop over its project."""

    def __init__(self, rig: _Rig, clock: Clock) -> None:
        self.rig = rig
        self.clock = clock
        self.journal = ApprovalJournal(
            StorageLocator.from_settings(rig.backend.settings).project_database(rig.project)
        )
        self.expiry = AskExpiry(journal=self.journal, orchestrator=rig.orchestrator, clock=clock)

    async def sweep_at(self, at: float) -> list[str]:
        """The loop's look at ``at``; once something was declined, until its run has gone on."""
        self.clock.now = at
        ended = len(self.rig.windows.of(msg.StreamEnd))
        declined = await self.expiry.expire_due()
        if declined:
            await self.rig.until(lambda: len(self.rig.windows.of(msg.StreamEnd)) > ended)
        return declined

    def asked(self) -> list[msg.HITLRequest]:
        return [r for m in self.rig.windows.of(msg.RunPaused) for r in m.requirements]


@pytest.fixture
async def paused(tmp_path: Path, request: pytest.FixtureRequest) -> AsyncIterator[Expiring]:
    """A deploy that expires ``TTL`` seconds after it is asked, waiting on the person."""
    calls = getattr(request, "param", [("deploy", {"target": "prod"})])
    clock = Clock()
    _pack({"match": "deploy", "tier": 2, "ttl_seconds": TTL})
    rig = await _Rig(tmp_path, calls).start()
    await rig.ask("ship it")
    assert len(rig.waiting()) == len(calls)
    try:
        yield Expiring(rig, clock)
    finally:
        ActivityRegistry.shared().wake(AskExpiry.HOLDER, None)
        await rig.stop()


async def test_the_ask_carries_its_expiry_to_the_window_and_into_the_journal(
    paused: Expiring,
) -> None:
    (asked,) = paused.asked()

    assert asked.expires_at is not None
    assert abs(asked.expires_at - (paused.clock.now + TTL)) <= 2
    (stored,) = paused.journal.waiting(paused.rig.backend.session_id)
    assert stored.request is not None and stored.request.expires_at == asked.expires_at


async def test_an_ask_before_its_expiry_keeps_waiting(paused: Expiring) -> None:
    (asked,) = paused.asked()
    assert asked.expires_at is not None

    assert await paused.sweep_at(asked.expires_at - 1) == []

    assert paused.rig.waiting() == [asked.requirement_id]
    assert paused.rig.resolved() == []


async def test_an_expired_ask_is_declined_closed_everywhere_and_its_call_never_runs(
    paused: Expiring,
) -> None:
    (asked,) = paused.asked()
    assert asked.expires_at is not None

    assert await paused.sweep_at(asked.expires_at) == [asked.requirement_id]

    rig = paused.rig
    assert rig.side.calls == [], "the expired call did not run"
    assert rig.waiting() == []
    assert rig.resolved() == [asked.requirement_id], "every window closes the dialog"
    assert paused.journal.waiting(rig.backend.session_id) == [], "a restart asks nothing again"
    note = expired_note("deploy")
    assert note == "Blocked: the approval request for 'deploy' expired before anyone answered it."
    cards = [m for m in rig.windows.of(msg.ToolCompleted) if m.is_rejected]
    assert [c.summary for c in cards] == [note], "the window marks the call not run, and why"
    replies = "".join(m.text for m in rig.windows.of(msg.ContentDelta))
    assert note in replies, "the model read that the request expired, not that anyone declined it"


async def test_an_expired_ask_is_audited_as_expired_not_as_the_persons_refusal(
    paused: Expiring, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused: list[dict[str, Any]] = []
    audit = paused.rig.backend._session.tool_audit
    monkeypatch.setattr(audit, "refused", lambda **kwargs: refused.append(kwargs))
    (asked,) = paused.asked()
    assert asked.expires_at is not None

    await paused.sweep_at(asked.expires_at + 5)

    assert [(r["tool"], r["decided_by"]) for r in refused] == [("deploy", DecidedBy.EXPIRY)]


@pytest.mark.parametrize(
    "paused",
    [[("save_file", {"path": "notes.md", "content": "x"}), ("deploy", {"target": "prod"})]],
    indirect=True,
)
async def test_an_expired_ask_waits_refused_beside_one_still_waiting_on_the_person(
    paused: Expiring,
) -> None:
    rig = paused.rig
    ids = {r.tool_name: r for r in paused.asked()}
    assert ids["save_file"].expires_at is None, "no rule gives it a ttl, and no DocChain"
    deploy = ids["deploy"]
    assert deploy.expires_at is not None
    paused.clock.now = deploy.expires_at

    assert await paused.expiry.expire_due() == [deploy.requirement_id]

    await rig.until(lambda: rig.resolved() == [deploy.requirement_id])
    assert rig.waiting() == [ids["save_file"].requirement_id], "the run waits on the other"
    assert rig.side.calls == []

    answer = msg.HITLResponse(
        id="a-1", requirement_id=ids["save_file"].requirement_id, action="confirm"
    )
    answer.mark_from("ws-1", Standing.WINDOW)
    assert rig.orchestrator is not None
    await rig.orchestrator.dispatch(answer)
    await rig.until(lambda: rig.side.calls == ["write notes.md"])
    replies = "".join(m.text for m in rig.windows.of(msg.ContentDelta))
    assert expired_note("deploy") in replies, "the deploy went with the run, refused"


async def test_a_suspended_vm_is_woken_for_the_next_expiry_and_let_sleep_after(
    paused: Expiring,
) -> None:
    (asked,) = paused.asked()
    assert asked.expires_at is not None

    await paused.sweep_at(asked.expires_at - 10)
    wake = ActivityRegistry.shared().wakes()
    assert [(w.holder, int(w.at.timestamp())) for w in wake if w.holder == AskExpiry.HOLDER] == [
        (AskExpiry.HOLDER, asked.expires_at)
    ]

    await paused.sweep_at(asked.expires_at)
    assert AskExpiry.HOLDER not in {w.holder for w in ActivityRegistry.shared().wakes()}


async def test_the_loop_declines_an_expired_ask_by_itself(paused: Expiring) -> None:
    (asked,) = paused.asked()
    assert asked.expires_at is not None
    paused.clock.now = asked.expires_at + 1

    paused.expiry.start()
    try:
        await paused.rig.until(lambda: paused.rig.resolved() == [asked.requirement_id])
    finally:
        await paused.expiry.stop()
    assert paused.rig.side.calls == []


# ── An ask kept for DocChain ─────────────────────────────────────


class DocChainOf:
    """The app's DocChain approvals over a fake DocChain, as the process's one."""

    def __init__(self, tmp_path: Path, rig: _Rig, clock: Clock) -> None:
        self.fake = FakeDocChain()

        async def access() -> tuple[str, str]:
            return "https://docchain.test", AGENT_TOKEN

        self.approvals = DocChainApprovals(
            db=Database(tmp_path / "docchain-asks.db"),
            access=access,
            orchestrator=rig.orchestrator,
            person=lambda: PERSON,
            clock=clock,
        )
        self.approvals.client = DocChainClient(
            access, transport=httpx.MockTransport(self.fake.handler)
        )
        self.approvals.publisher._client = self.approvals.client
        self.approvals.intake._client = self.approvals.client
        DocChainApprovals._current = self.approvals

    def stop(self) -> None:
        DocChainApprovals._current = None


@pytest.fixture
async def published(tmp_path: Path) -> AsyncIterator[tuple[Expiring, DocChainOf]]:
    """A deploy asked under a pack that sends asks to DocChain, and published there."""
    clock = Clock()
    _pack({"match": "deploy", "tier": 2, "ttl_seconds": TTL}, docchain_project=PROJECT)
    rig = await _Rig(tmp_path, [("deploy", {"target": "prod"})]).start()
    docchain = DocChainOf(tmp_path, rig, clock)
    try:
        await rig.ask("ship it")
        assert len(rig.waiting()) == 1
        yield Expiring(rig, clock), docchain
    finally:
        docchain.stop()
        ActivityRegistry.shared().wake(AskExpiry.HOLDER, None)
        await rig.stop()


async def test_docchain_is_told_the_asks_own_expiry(
    published: tuple[Expiring, DocChainOf],
) -> None:
    expiring, docchain = published
    (asked,) = expiring.asked()

    assert await docchain.approvals.publisher.publish_due() == 1

    kept = docchain.approvals.store.get(asked.requirement_id)
    assert kept is not None and kept.expires_at == asked.expires_at
    version = docchain.fake.docs[docchain.fake.slug_of(asked.requirement_id)]["versions"][1]
    assert f'"expires_at":{asked.expires_at}' in version["content"], "the approval binds it"


async def test_an_expired_ask_is_settled_so_a_later_approval_in_docchain_never_runs_it(
    published: tuple[Expiring, DocChainOf],
) -> None:
    expiring, docchain = published
    (asked,) = expiring.asked()
    assert asked.expires_at is not None
    await docchain.approvals.publisher.publish_due()

    await expiring.sweep_at(asked.expires_at)

    kept = docchain.approvals.store.get(asked.requirement_id)
    assert kept is not None and kept.settled == EXPIRED
    docchain.fake.decide(asked.requirement_id, "approved")
    slug = docchain.fake.slug_of(asked.requirement_id)
    assert await docchain.approvals.intake.on_item({"slug": slug}) == "settled before"
    assert expiring.rig.side.calls == [], "the late approval ran nothing"


async def test_an_ask_that_expired_before_docchain_had_it_is_never_published(
    published: tuple[Expiring, DocChainOf],
) -> None:
    expiring, docchain = published
    (asked,) = expiring.asked()
    assert asked.expires_at is not None
    docchain.fake.down = True
    assert await docchain.approvals.publisher.publish_due() == 0

    await expiring.sweep_at(asked.expires_at)
    docchain.fake.down = False
    docchain.approvals.store._clock = lambda: asked.expires_at + 3600  # past every backoff

    assert await docchain.approvals.publisher.publish_due() == 0
    assert docchain.fake.docs == {}, "the phone is never shown an ask igni no longer waits on"


# ── A question a run waits on in this process ────────────────────


async def test_a_question_waited_on_here_ends_at_its_expiry_as_a_guard_ask_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call put to a connected person in their own Auto, which waits for ever without a ttl."""
    monkeypatch.setattr(SubAgentHITLCoordinator, "ATTENDANCE_POLL_SECONDS", 0.05)
    _pack({"match": "Bash(rm *)", "tier": 3, "ttl_seconds": 1})
    coordinator = SubAgentHITLCoordinator()
    evaluator = PermissionEvaluator.from_strings(mode=PermissionMode.BYPASS_PERMISSIONS.value)
    coordinator.use_policy(lambda: evaluator)
    coordinator.attend_by(lambda: True)
    coordinator.open_relay()

    started = time.perf_counter()
    answer = await asyncio.wait_for(
        ToolCallApprovalChannel(coordinator).ask(
            "run_shell_command", {"command": "rm -rf build"}, "deletes files", []
        ),
        timeout=5,
    )

    assert answer is None, "nobody answered in time: refused as an unanswered guard ask is"
    assert time.perf_counter() - started < 2.5
    assert coordinator.pending.ids() == [], "the question is gone from every window"


async def test_a_sub_agents_question_read_back_after_a_restart_is_declined_once_it_expired(
    tmp_path: Path,
) -> None:
    journal = ApprovalJournal(tmp_path / "state.db")
    first = SubAgentHITLCoordinator()
    first.attach_journal(journal, session_id=lambda: "s1")
    _pack({"match": "deploy", "tier": 2, "ttl_seconds": TTL})
    requirement = RunRequirement(
        tool_execution=ToolExecution(
            tool_name="deploy", tool_args={"target": "prod"}, requires_confirmation=True
        )
    )
    (req_id,) = await first.push_requirements(
        [PushedQuestion(requirement=requirement, agent_path=["igni", "deployer"])],
        run_id="sub-run",
        session_id="agent-s",
    )
    expires_at = first.pending.entry(req_id).raised_with.expires_at  # type: ignore[union-attr]
    assert expires_at is not None

    after = SubAgentHITLCoordinator()
    after.attach_journal(journal, session_id=lambda: "s1")
    after.restore("s1")

    assert after.expired_unawaited(expires_at - 1) == []
    assert after.expired_unawaited(expires_at) == [req_id]
    assert await after.resolve(req_id, msg.HITLAction.REJECT, expired=True)
    restored = after.pending.entry(req_id)
    assert restored is not None
    assert restored.requirement.confirmation_note == expired_note("deploy")
    assert journal.waiting("s1") == []
