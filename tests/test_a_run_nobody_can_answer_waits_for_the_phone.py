"""A run nobody here can answer waits for the person's phone, when the pack says so (CORE-8).

A scheduled run with no window open — or any session under an unattended
approvals policy nobody is connected to — refused every ask at once. With the
group pack's ``approvals.remote`` on and a phone the person can decide on,
the ask waits instead: it is published to DocChain, decided there, and the
decision read back (CORE-4) answers it, so the run goes on. Off, or no phone
— none listed, or igni server unable to say — it is refused at once, as before.

The backend parts are real: the app's orchestrator, whose pool opens a real
session for each scheduled run, with its agent, tools, Bypass guard and
approvals; the main agent's pause on a real backend; the app's DocChain
approvals over an HTTP fake of DocChain. Only the language model is a script,
and igni server's list of the person's phone keys a stand-in.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from agno.models.message import Message
from agno.models.response import ModelResponse

from igni_core.backend.docchain_approvals import DocChainApprovals
from igni_core.core import sub_agent_hitl
from igni_core.core.approvals.docchain.client import DocChainClient
from igni_core.core.approvals.docchain.device_signatures import DeviceKey, DeviceKeysUnavailable
from igni_core.core.approvals.docchain.store import EXPIRED
from igni_core.core.approvals.remote import RemoteApproval
from igni_core.core.config.group_policy.pack import GroupPolicyPack, SignedPolicy
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.organisation_policy import OrganisationPolicy
from igni_core.core.config.permission_eval import PermissionEvaluator, PermissionMode
from igni_core.core.db.database import Database
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import DEFAULT_ASK_TTL_SECONDS, ApprovalsPolicy
from igni_core.core.scheduler.models import ScheduledTask
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.session.tool_approval import GuardRequirement, GuardToolExecution
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.tools.orchestrate_symbols import NO_BRIDGE
from igni_core.protocol import messages as msg
from tests.scheduled_run_rig import (
    Brain,
    Rig,
    ScriptedModel,
    _call,
    _said,
    calm_safety_model,
    eventually,
)
from tests.test_a_mode_change_continues_the_main_agents_waiting_run import _Rig
from tests.test_an_approval_at_the_signing_tier_needs_a_valid_phone_signature import Phone
from tests.test_an_ask_is_decided_in_docchain import AGENT_TOKEN, FakeDocChain

PERSON = "u-ada"
#: Who the pack names to decide the person's asks.
APPROVERS = ("u-bea", "u-cy")
PROJECT = "p-remote"
CLEARED = "Cleared the old scratch."


@pytest.fixture(autouse=True)
def _no_stray_policy():
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


@pytest.fixture
def pack(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The VM's signed group pack, with the ``approvals`` section a test gives it.

    An app VM's, unattended: every call runs, and the Bypass guard stops a
    dangerous one. Read as igni reads it, at start and again whenever the
    organisation's policy is refreshed (a session of the pool opening).
    """

    def given(**approvals: Any) -> ApprovalsPolicy:
        section = {"mode": "sandbox", "set_on": "app x", "docchain_project": PROJECT, **approvals}
        signed = GroupPolicyPack.from_signed(
            SignedPolicy.model_validate({"group_id": "g", "approvals": section})
        )
        monkeypatch.setattr(
            OrganisationPolicy, "_verified_pack", staticmethod(lambda settings: signed)
        )
        assert signed.approvals is not None
        ApprovalsInEffect.publish(signed.approvals, None)
        return signed.approvals

    return given


class Keys:
    """igni server's lists of active phone keys: ``listed`` for anyone, unless ``of_person`` says otherwise."""

    def __init__(self) -> None:
        self.listed: list[DeviceKey] = [Phone().listed()]
        self.unavailable = False
        #: One person's keys, or ``None`` where igni server cannot say.
        self.of_person: dict[str, list[DeviceKey] | None] = {}
        self.asked: list[str] = []

    async def of(self, person: str) -> list[DeviceKey]:
        self.asked.append(person)
        listed = self.of_person.get(person, self.listed)
        if listed is None or (self.unavailable and person not in self.of_person):
            raise DeviceKeysUnavailable("igni server could not be reached")
        return listed


class Cleaner(Brain):
    """The scripted model: a run asked to clear the scratch deletes a folder outside the project.

    The Bypass guard stops that, in Auto too: it needs a person's yes.
    """

    def __init__(self, scratch: Path) -> None:
        super().__init__()
        self.scratch = scratch

    async def answer(self, messages: list[Message]) -> ModelResponse:
        last = messages[-1]
        if last.role == "user" and "clear the scratch" in str(last.content):
            self.prompts.append(str(last.content))
            return _call("shell-1", "run_shell_command", command=f"rm -r {self.scratch}")
        if last.role == "tool" and last.tool_call_id == "shell-1":
            result = str(last.content)
            return _said("Not run." if result.startswith(("Blocked:", "Not run:")) else CLEARED)
        return await super().answer(messages)


class Remote:
    """The app's DocChain approvals over a fake DocChain, started as the app starts them."""

    def __init__(self, tmp_path: Path, orchestrator: Any, keys: Keys) -> None:
        self.fake = FakeDocChain()
        self.keys = keys

        async def access() -> tuple[str, str]:
            return "https://docchain.test", AGENT_TOKEN

        self.approvals = DocChainApprovals(
            db=Database(tmp_path / "docchain-asks.db"),
            access=access,
            orchestrator=orchestrator,
            person=lambda: PERSON,
            keys=keys,
        )
        client = DocChainClient(access, transport=httpx.MockTransport(self.fake.handler))
        self.approvals.client = client
        self.approvals.publisher._client = client
        self.approvals.intake._client = client

    async def published(self, requirement_id: str) -> dict[str, Any]:
        """The ask's DocChain document, once the publisher has written it."""
        slug = self.fake.slug_of(requirement_id)

        async def written() -> dict[str, Any] | None:
            doc = self.fake.docs.get(slug)
            return doc if doc is not None and doc.get("versions") else None

        found: dict[str, Any] = await eventually(written)
        return found

    async def decide(self, requirement_id: str, state: str) -> str:
        """The phone decides the ask in DocChain, and igni reads the decision as its event brings it."""
        self.fake.decide(requirement_id, state)
        return await self.approvals.intake.on_item({"slug": self.fake.slug_of(requirement_id)})


@pytest.fixture
def scratch(tmp_path: Path) -> Path:
    """A folder outside the project the run is asked to delete."""
    folder = tmp_path / "old-scratch"
    folder.mkdir()
    (folder / "left.txt").write_text("x")
    return folder


@pytest.fixture
def keys() -> Keys:
    return Keys()


@pytest.fixture
async def scheduled(
    tmp_path: Path, scratch: Path, keys: Keys, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[Rig, Remote]]:
    brain = Cleaner(scratch)
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    calm_safety_model(monkeypatch)
    rig = await Rig(tmp_path).start()
    remote = Remote(tmp_path, rig.orchestrator, keys)
    remote.approvals.start()
    try:
        yield rig, remote
    finally:
        await remote.approvals.stop()
        await rig.stop()


async def _clear(rig: Rig) -> ScheduledTask:
    return await rig.schedule("clear the scratch", mode=TaskRunMode.AUTO)


async def _refused_at_once(rig: Rig, remote: Remote, scratch: Path) -> ScheduledRun:
    task = await _clear(rig)
    run = await rig.run_of(task, RunOutcome.SUCCEEDED, RunOutcome.WAITING)
    assert run.outcome is RunOutcome.SUCCEEDED, "nothing waited"
    assert run.detail == "Not run."
    assert scratch.exists(), "the call did not run"
    assert remote.fake.docs == {}, "nothing reached DocChain"
    return run


# ── A scheduled run's ask reaches the phone, and the run resumes ──


async def test_a_scheduled_runs_ask_waits_for_the_phone_and_the_run_resumes_on_approval(
    scheduled: tuple[Rig, Remote], scratch: Path, pack: Any
) -> None:
    rig, remote = scheduled
    pack(remote=True)
    task = await _clear(rig)

    waiting = await rig.run_of(task, RunOutcome.WAITING)
    (asked,) = rig.waiting(waiting.session_id)
    doc = await remote.published(asked)

    assert scratch.exists(), "nothing runs before the phone decides"
    assert remote.keys.asked == [PERSON], "the person's own phone keys were read"
    kept = remote.approvals.store.get(asked)
    assert kept is not None and kept.session_id == waiting.session_id
    fields = kept.document.fields
    assert (fields["tool"], fields["chat_id"]) == ("run_shell_command", waiting.session_id)
    assert fields["input"] == {"command": f"rm -r {scratch}"}, "the phone is shown the call"
    assert "outside this project" in fields["summary"], "and why it needs a yes"
    assert f'"requirement_id":"{asked}"' in doc["versions"][1]["content"]

    assert await remote.decide(asked, "approved") == "settled: approve"

    done = await rig.run_of(task, RunOutcome.SUCCEEDED)
    assert not scratch.exists(), "the approved call ran"
    assert done.detail == CLEARED, "the run went on to its reply"
    assert rig.waiting(done.session_id) == []
    resolved = [
        m.requirement_id
        for m in rig.sent_in(done.session_id)
        if isinstance(m, msg.RequirementResolved)
    ]
    assert asked in resolved, "a window showing the ask closes it"


async def test_a_scheduled_runs_ask_the_phone_declines_is_not_run(
    scheduled: tuple[Rig, Remote], scratch: Path, pack: Any
) -> None:
    rig, remote = scheduled
    pack(remote=True)
    task = await _clear(rig)
    waiting = await rig.run_of(task, RunOutcome.WAITING)
    (asked,) = rig.waiting(waiting.session_id)
    await remote.published(asked)

    assert await remote.decide(asked, "rejected") == "settled: decline"

    done = await rig.run_of(task, RunOutcome.SUCCEEDED)
    assert scratch.exists()
    assert done.detail == "Not run."


async def test_an_ask_sent_to_the_phone_that_expires_is_refused_and_a_late_approval_runs_nothing(
    scheduled: tuple[Rig, Remote], scratch: Path, pack: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, remote = scheduled
    pack(remote=True, tiers=[{"match": "run_shell_command", "tier": 2, "ttl_seconds": 3600}])
    task = await _clear(rig)
    waiting = await rig.run_of(task, RunOutcome.WAITING)
    (asked,) = rig.waiting(waiting.session_id)
    await remote.published(asked)
    kept = remote.approvals.store.get(asked)
    assert kept is not None and kept.expires_at is not None

    # The hour passes for the wait, which reads the wall clock.
    expires_at = kept.expires_at
    monkeypatch.setattr(SubAgentHITLCoordinator, "ATTENDANCE_POLL_SECONDS", 0.05)
    monkeypatch.setattr(sub_agent_hitl, "time", SimpleNamespace(time=lambda: float(expires_at)))
    done = await rig.run_of(task, RunOutcome.SUCCEEDED)

    assert done.detail == "Not run.", "nobody answered in time"
    kept = remote.approvals.store.get(asked)
    assert kept is not None and kept.settled == EXPIRED
    assert await remote.decide(asked, "approved") == "settled before"
    assert scratch.exists(), "the late approval ran nothing"


# ── Off, or no phone: refused at once, as before ─────────────────


async def test_with_remote_off_a_scheduled_runs_ask_is_refused_at_once(
    scheduled: tuple[Rig, Remote], scratch: Path, pack: Any
) -> None:
    rig, remote = scheduled
    pack()

    await _refused_at_once(rig, remote, scratch)

    assert remote.keys.asked == [], "off: no phone is looked for"


async def test_a_person_with_no_active_phone_has_the_ask_refused_at_once(
    scheduled: tuple[Rig, Remote], scratch: Path, pack: Any, keys: Keys
) -> None:
    rig, remote = scheduled
    pack(remote=True)
    keys.listed = []

    await _refused_at_once(rig, remote, scratch)

    assert keys.asked == [PERSON]


async def test_when_igni_server_cannot_say_there_is_taken_to_be_no_phone(
    scheduled: tuple[Rig, Remote],
    scratch: Path,
    pack: Any,
    keys: Keys,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    rig, remote = scheduled
    pack(remote=True)
    keys.unavailable = True

    await _refused_at_once(rig, remote, scratch)

    assert "cannot say whether the person has a phone" in caplog.text


# ── With approvers named, their phones are looked for ──


async def _waits(rig: Rig, remote: Remote, scratch: Path) -> list[str]:
    """The ask is published and the run waits on it; whom the published ask names to decide."""
    task = await _clear(rig)
    waiting = await rig.run_of(task, RunOutcome.WAITING)
    (asked,) = rig.waiting(waiting.session_id)
    await remote.published(asked)
    kept = remote.approvals.store.get(asked)
    assert kept is not None
    assert scratch.exists(), "nothing runs before a phone decides"
    return [a["id"] for a in kept.document.approvers]


async def test_with_approvers_named_the_ask_waits_when_one_of_them_has_a_phone(
    scheduled: tuple[Rig, Remote], scratch: Path, pack: Any, keys: Keys
) -> None:
    rig, remote = scheduled
    pack(remote=True, approvers=list(APPROVERS))
    keys.of_person = {PERSON: [], "u-bea": []}

    deciders = await _waits(rig, remote, scratch)

    assert deciders == list(APPROVERS)
    assert keys.asked == list(APPROVERS), "the approvers' phones were read, not the person's"


async def test_with_approvers_named_and_none_with_a_phone_the_ask_is_refused_though_the_person_has_one(
    scheduled: tuple[Rig, Remote], scratch: Path, pack: Any, keys: Keys
) -> None:
    rig, remote = scheduled
    pack(remote=True, approvers=list(APPROVERS))
    keys.of_person = {"u-bea": [], "u-cy": []}

    await _refused_at_once(rig, remote, scratch)

    assert keys.asked == list(APPROVERS), (
        "the person does not decide, so their phone is not looked for"
    )


async def test_an_approver_igni_server_cannot_say_about_is_passed_over_for_one_it_can(
    scheduled: tuple[Rig, Remote], scratch: Path, pack: Any, keys: Keys
) -> None:
    rig, remote = scheduled
    pack(remote=True, approvers=list(APPROVERS))
    keys.of_person = {"u-bea": None}

    assert await _waits(rig, remote, scratch) == list(APPROVERS)
    assert keys.asked == list(APPROVERS)


async def test_when_igni_server_cannot_say_for_any_approver_there_is_taken_to_be_no_phone(
    scheduled: tuple[Rig, Remote],
    scratch: Path,
    pack: Any,
    keys: Keys,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    rig, remote = scheduled
    pack(remote=True, approvers=list(APPROVERS))
    keys.of_person = {"u-bea": None, "u-cy": []}

    await _refused_at_once(rig, remote, scratch)

    assert "cannot say whether the ask's approvers have a phone" in caplog.text


async def test_without_a_docchain_project_remote_sends_nothing_and_refuses(
    scheduled: tuple[Rig, Remote], scratch: Path, pack: Any
) -> None:
    rig, remote = scheduled
    pack(remote=True, docchain_project=None)

    await _refused_at_once(rig, remote, scratch)


async def test_a_process_with_no_docchain_approvals_refuses_as_a_headless_run_does(
    pack: Any,
) -> None:
    pack(remote=True)

    assert RemoteApproval._decider is None
    assert await RemoteApproval.available() is False


async def test_a_call_sent_to_the_phone_waits_through_nobody_here_but_no_longer_than_docchain_is_told(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nobody connected ends a question's wait at once, but not one sent to the phone; its expiry does."""
    monkeypatch.setattr(SubAgentHITLCoordinator, "ATTENDANCE_POLL_SECONDS", 0.01)
    now = [1_000.0]
    monkeypatch.setattr(sub_agent_hitl, "time", SimpleNamespace(time=lambda: now[0]))
    coordinator = SubAgentHITLCoordinator()
    evaluator = PermissionEvaluator.from_strings(mode=PermissionMode.BYPASS_PERMISSIONS.value)
    coordinator.use_policy(lambda: evaluator)
    coordinator.attend_by(lambda: False)
    assert coordinator.nobody_to_ask
    question = GuardRequirement(
        tool_execution=GuardToolExecution(tool_name="run_shell_command", tool_args={}),
        details="deletes a folder outside this project",
    )
    req_id = await coordinator.push_requirement(question, run_id="bypass-guard-run_shell_command")
    entry = coordinator.pending.entry(req_id)
    assert entry is not None and entry.raised_with.expires_at is None, "raised with no pack"

    assert await coordinator.wait_answered([req_id]) is False, "on a window: refused at once"
    waiting = asyncio.ensure_future(coordinator.wait_answered([req_id], remote=True))
    await asyncio.sleep(0.1)
    assert not waiting.done(), "sent to the phone: nobody here is what it waits through"

    now[0] = 1_000 + DEFAULT_ASK_TTL_SECONDS
    assert await asyncio.wait_for(waiting, timeout=2) is False


# ── The main agent's pause in an unattended session ─────────────


@pytest.fixture
async def unattended(tmp_path: Path, keys: Keys) -> AsyncIterator[tuple[_Rig, Remote]]:
    """A real backend in Ask under a VM policy that runs without a client, nobody connected."""
    rig = await _Rig(tmp_path, [("deploy", {"target": "prod"})]).start()
    rig.backend._session.sub_agent_hitl.attend_by(lambda: False)
    remote = Remote(tmp_path, rig.orchestrator, keys)
    remote.approvals.start()
    try:
        yield rig, remote
    finally:
        await remote.approvals.stop()
        await rig.stop()


def _in_ask(rig: _Rig) -> None:
    """The session's own mode, stricter than its VM's: a call it asks about pauses the run."""
    session = rig.backend._session
    session.mode.set_permission_mode("default")
    assert session.permission_mode_value == "default"


async def test_the_main_agents_pause_nobody_can_answer_waits_for_the_phone_and_runs_on_approval(
    unattended: tuple[_Rig, Remote], pack: Any
) -> None:
    rig, remote = unattended
    pack(remote=True)
    _in_ask(rig)

    await rig.ask("ship it")

    (asked,) = rig.waiting()
    await remote.published(asked)
    assert rig.side.calls == []

    assert await remote.decide(asked, "approved") == "settled: approve"

    await rig.until(lambda: rig.side.calls == ["deploy prod"])
    assert rig.waiting() == []
    assert rig.resolved() == [asked], "a window showing the ask closes it"


async def test_with_remote_off_the_main_agents_pause_is_refused_at_once(
    unattended: tuple[_Rig, Remote], pack: Any
) -> None:
    rig, remote = unattended
    pack()
    _in_ask(rig)

    await rig.ask("ship it")

    assert rig.waiting() == []
    assert rig.side.calls == []
    assert remote.fake.docs == {}
    replies = "".join(m.text for m in rig.windows.of(msg.ContentDelta))
    assert NO_BRIDGE in replies, "the model read that nobody could be asked"


# ── The pack's key ───────────────────────────────────────────────


@pytest.mark.parametrize("unreadable", ["yes", 1, ["on"]])
def test_a_remote_igni_cannot_read_is_off(
    unreadable: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)

    policy = ApprovalsPolicy.model_validate({"mode": "sandbox", "remote": unreadable})

    assert policy.remote is False
    assert "approvals.remote" in caplog.text


def test_remote_off_is_left_out_of_the_section_an_ask_is_named_by() -> None:
    assert "remote" not in ApprovalsPolicy(remote=False).model_dump()
    assert ApprovalsPolicy(remote=True).model_dump()["remote"] is True
    assert ApprovalsPolicy(remote=True).unlabelled().remote is False, "it decides no mode"
