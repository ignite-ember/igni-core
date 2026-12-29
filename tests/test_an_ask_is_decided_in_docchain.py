"""Asks recorded in DocChain and decided there (CORE-3, CORE-4, CORE-5).

DocChain is played by an HTTP fake behind the real client, so what igni
sends is what DocChain would be sent. The backend's ``settle`` is a
recording stand-in: that it continues a run as a window's answer does is
``HitlController.resolve_batch``'s, tested where it lives.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from igni_core.backend.docchain_approvals import ASK_LIFETIME_SECONDS, DocChainApprovals
from igni_core.backend.schemas_pause import PendingRequirement
from igni_core.core.approvals.approved_actions import ApprovedAction, ApprovedActions
from igni_core.core.approvals.docchain.client import DocChainClient
from igni_core.core.approvals.docchain.documents import Binding
from igni_core.core.approvals.docchain.intake import DecisionIntake, DocChainDecisionEvents
from igni_core.core.approvals.docchain.publisher import DocChainPublisher
from igni_core.core.approvals.docchain.secret_values import hashed, redacted
from igni_core.core.db.database import Database
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.extensions.service_events import EventHandling, ServiceEvent
from igni_core.protocol import messages as msg

PERSON = "u-ada"
PROJECT = "p-asks"
SECRET = "ghp_" + "a" * 36


def _token(**claims: str) -> str:
    """A token shaped as igni server issues one for DocChain; nothing here checks its signature."""
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{payload}.sig"


#: The token a person's own igni holds for DocChain: their agent's, an app's kind (igni server's §9.3).
AGENT_TOKEN = _token(sub=f"agent-{PERSON}", token_use="app", kind="app", agent_of=PERSON)
#: The person's own token: what they decide with, and what an igni server without agents gives their igni.
PERSON_TOKEN = _token(sub=PERSON, token_use="user")
#: The token an app's igni holds for DocChain.
APP_TOKEN = _token(sub="app-ci", token_use="app", kind="app")
#: Somebody the group names to decide.
CFO = "u-cfo"
CFO_TOKEN = _token(sub=CFO, token_use="user")


class FakeDocChain:
    """DocChain's client API, as much as igni's asks use: in memory."""

    def __init__(self) -> None:
        self.down = False
        #: Answer 503 after writing a version: the answer is lost, the write is not.
        self.lose_next_answer = False
        self.docs: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str, dict[str, str]]] = []

    def slug_of(self, doc_id: str) -> str:
        return f"s-{doc_id}"

    @staticmethod
    def _claims(request: httpx.Request) -> dict[str, Any]:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        payload = token.split(".")[1] if token.count(".") == 2 else ""
        return dict(
            json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)) or b"{}")
        )

    @classmethod
    def _from_an_app(cls, request: httpx.Request) -> bool:
        """Whether the bearer token is an app's: DocChain lets only an app say whom it acts for."""
        return cls._claims(request).get("kind") == "app"

    @classmethod
    def _who(cls, request: httpx.Request) -> str:
        """Whom DocChain takes the caller for: a person by their id, an app as ``app:<its id>``."""
        claims = cls._claims(request)
        sub = str(claims.get("sub", ""))
        return f"app:{sub}" if claims.get("token_use") == "app" else sub

    def decide(self, doc_id: str, state: str) -> None:
        self.docs[self.slug_of(doc_id)]["state"] = state

    def _decision(self, request: httpx.Request, doc: dict[str, Any], n: int) -> httpx.Response:
        """DocChain's rule: a listed approver who did not write the version decides it."""
        who = self._who(request)
        named = {approver["id"] for approver in doc.get("approval_policy", {}).get("approvers", [])}
        if who not in named:
            return httpx.Response(403, json={"detail": "You are not an approver of this document."})
        if doc["written"][n]["writer"] == who:
            return httpx.Response(
                403, json={"detail": "You wrote this version, so you cannot decide on it."}
            )
        doc["state"] = "approved" if request.url.path.endswith("/approve") else "rejected"
        return httpx.Response(200, json={"n": n, "state": doc["state"]})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path, dict(request.headers)))
        if self.down:
            raise httpx.ConnectError("DocChain is down")
        if "x-docchain-acting-for" in request.headers and not self._from_an_app(request):
            return httpx.Response(
                422, json={"detail": "X-DocChain-Acting-For: only an app acts for somebody."}
            )
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if request.method == "POST" and path == "/v1/docchain/shared":
            slug = self.slug_of(body["doc_id"])
            doc = self.docs.setdefault(slug, {"versions": {}, "state": "pending"})
            doc.update({k: v for k, v in body.items() if k != "version"})
            return httpx.Response(
                200, json={"url": f"https://dc/{slug}", "slug": slug, "version": 1}
            )
        slug = path.split("/")[4]
        doc = self.docs.get(slug)
        if doc is None:
            return httpx.Response(404, json={"detail": "no such document"})
        if request.method == "POST" and path.endswith("/versions"):
            if 1 in doc["versions"]:
                return httpx.Response(409, json={"detail": "the base moved"})
            for pin in body.get("sources", {}).get("pins", []):
                ask = self.docs[self.slug_of(pin["doc_id"])]
                if ask["state"] in ("rejected", "withdrawn"):
                    return httpx.Response(409, json={"detail": f"its source was {ask['state']}"})
            doc["versions"][1] = body
            doc.setdefault("written", {})[1] = {
                "writer": self._who(request),
                "acting_for": request.headers.get("x-docchain-acting-for", ""),
            }
            if self.lose_next_answer:
                self.lose_next_answer = False
                return httpx.Response(503)
            return httpx.Response(200, json={"n": 1})
        if request.method == "POST" and path.endswith(("/approve", "/reject")):
            return self._decision(request, doc, int(path.split("/")[6]))
        if request.method == "GET" and path.endswith("/decisions"):
            return httpx.Response(
                200,
                json={"head_n": 1, "versions": [{"n": 1, "state": doc["state"]}], "entries": []},
            )
        if request.method == "GET" and "/versions/" in path:
            n = int(path.rsplit("/", 1)[1])
            version = doc["versions"].get(n)
            if version is None:
                return httpx.Response(404, json={"detail": "no such version"})
            return httpx.Response(
                200, json={"n": n, "base_n": 0, "content": version["content"], "sources": {}}
            )
        return httpx.Response(405)


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class Settled:
    """The backend's ``settle``, recorded: ``(session, requirement, approve)``."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bool]] = []
        self.waiting = True

    async def __call__(
        self, session_id: str, requirement_id: str, approve: bool, reason: str
    ) -> bool:
        self.calls.append((session_id, requirement_id, approve))
        return self.waiting


@pytest.fixture
def docchain() -> FakeDocChain:
    return FakeDocChain()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def settled() -> Settled:
    return Settled()


@pytest.fixture
def approvals(tmp_path: Path, docchain: FakeDocChain, clock: Clock, settled: Settled):
    async def access() -> tuple[str, str]:
        return "https://docchain.test", AGENT_TOKEN

    built = DocChainApprovals(
        db=Database(tmp_path / "state.db"),
        access=access,
        orchestrator=None,
        person=lambda: PERSON,
        clock=clock,
    )
    built.client = DocChainClient(access, transport=httpx.MockTransport(docchain.handler))
    built.publisher = DocChainPublisher(built.store, built.client)
    built.intake = DecisionIntake(built.store, built.client, settled, clock=clock)
    ApprovalsInEffect.publish(ApprovalsPolicy(docchain_project=PROJECT), None)
    yield built
    ApprovalsInEffect.publish(None, None)


def _asked(
    requirement_id: str = "req-1", *, tier: int = 2, args: dict[str, Any] | None = None
) -> PendingRequirement:
    request = msg.HITLRequest(
        requirement_id=requirement_id,
        tool_name="git_push",
        friendly_name="Push",
        tool_args=args if args is not None else {"branch": "main", "token": SECRET},
        details="Push main to origin",
        tier=tier,
        policy_etag='W/"7"',
        action_digest="d" * 64,
        nonce="n-" + requirement_id,
    )
    return PendingRequirement(req=object(), run_id="run-1", request=request)


async def _published(approvals: DocChainApprovals, requirement_id: str = "req-1") -> None:
    assert await approvals.asked("chat-1", requirement_id, _asked(requirement_id))
    assert await approvals.publisher.publish_due() == 1


# ── CORE-3: an ask is published, exactly once ─────────────────────


async def test_an_ask_raised_while_docchain_is_down_appears_once_when_it_is_back(
    approvals, docchain, clock
):
    docchain.down = True
    assert await approvals.asked("chat-1", "req-1", _asked())

    assert await approvals.publisher.publish_due() == 0
    clock.now += 5
    assert await approvals.publisher.publish_due() == 0, "it waits out its backoff"
    docchain.down = False
    clock.now += 10
    assert await approvals.publisher.publish_due() == 1
    assert await approvals.publisher.publish_due() == 0

    [doc] = docchain.docs.values()
    assert list(doc["versions"]) == [1]
    assert doc["type"] == "agent_action"
    assert doc["approval_policy"] == {
        "approvers": [{"kind": "person", "id": PERSON}],
        "rule": "any",
    }
    fields = doc["versions"][1]["metadata"]
    assert (fields["tool"], fields["tier"], fields["started_by"], fields["requirement_id"]) == (
        "git_push",
        2,
        PERSON,
        "req-1",
    )
    assert fields["input"] == {"branch": "main", "token": hashed(SECRET)}
    assert SECRET not in json.dumps(docchain.docs)
    ask = approvals.store.get("req-1")
    assert ask is not None
    assert (ask.slug, ask.version_n) == ("s-req-1", 1)
    assert ask.expires_at == int(clock.now - 15) + ASK_LIFETIME_SECONDS


async def test_an_answer_lost_after_the_write_does_not_write_it_twice(approvals, docchain):
    docchain.lose_next_answer = True
    await approvals.asked("chat-1", "req-1", _asked())

    assert await approvals.publisher.publish_due() == 0
    approvals.store._clock = lambda: 1_900_000_000  # past the backoff
    assert await approvals.publisher.publish_due() == 1

    assert list(docchain.docs["s-req-1"]["versions"]) == [1]


async def test_the_same_ask_kept_twice_is_published_once(approvals, docchain):
    await approvals.asked("chat-1", "req-1", _asked())
    await approvals.asked("chat-1", "req-1", _asked())

    assert await approvals.publisher.publish_due() == 1
    assert len(docchain.docs) == 1


async def test_a_persons_igni_writes_as_their_agent_naming_them(approvals, docchain):
    await _published(approvals)

    headers = [h for method, _, h in docchain.calls if method == "POST"]
    assert headers
    assert all(h["authorization"] == f"Bearer {AGENT_TOKEN}" for h in headers)
    assert all(
        h["x-docchain-actor"] == "agent" and h["x-docchain-acting-for"] == PERSON for h in headers
    )


async def _decides(docchain: FakeDocChain, token: str, verb: str = "approve") -> httpx.Response:
    """A decision on the ask's first version, as whoever ``token`` is, sent to DocChain."""
    async with httpx.AsyncClient(
        base_url="https://docchain.test", transport=httpx.MockTransport(docchain.handler)
    ) as http:
        return await http.post(
            f"/v1/docchain/shared/s-req-1/versions/1/{verb}",
            headers={"Authorization": f"Bearer {token}"},
        )


async def test_the_agent_cannot_decide_its_own_ask(approvals, docchain):
    await _published(approvals)

    for verb in ("approve", "reject"):
        refused = await _decides(docchain, AGENT_TOKEN, verb)
        assert refused.status_code == 403, verb
    assert docchain.docs["s-req-1"]["state"] == "pending"


async def test_the_person_decides_their_own_agents_ask_when_nobody_is_named(approvals, docchain):
    await _published(approvals)

    approved = await _decides(docchain, PERSON_TOKEN)

    assert approved.status_code == 200, approved.text
    assert docchain.docs["s-req-1"]["state"] == "approved"


async def test_named_approvers_decide_and_the_person_does_not(approvals, docchain):
    ApprovalsInEffect.publish(ApprovalsPolicy(docchain_project=PROJECT, approvers=(CFO,)), None)
    await _published(approvals)

    by_the_person = await _decides(docchain, PERSON_TOKEN)
    by_the_cfo = await _decides(docchain, CFO_TOKEN)

    assert by_the_person.status_code == 403
    assert by_the_cfo.status_code == 200, by_the_cfo.text
    assert docchain.docs["s-req-1"]["state"] == "approved"


async def test_the_record_names_the_agent_as_writer_and_whose_agent_it_is(approvals, docchain):
    await _published(approvals)

    ask = docchain.docs["s-req-1"]
    assert ask["written"][1] == {"writer": f"app:agent-{PERSON}", "acting_for": PERSON}
    assert ask["versions"][1]["metadata"]["started_by"] == PERSON


async def test_with_the_persons_own_token_it_names_nobody_and_they_cannot_decide(
    approvals, docchain
):
    """An igni server without agents gives the person's own token: the ask is theirs, as before §9.3."""

    async def access() -> tuple[str, str]:
        return "https://docchain.test", PERSON_TOKEN

    approvals.client = DocChainClient(access, transport=httpx.MockTransport(docchain.handler))
    approvals.publisher = DocChainPublisher(approvals.store, approvals.client)
    await _published(approvals)

    headers = [h for method, _, h in docchain.calls if method == "POST"]
    assert all("x-docchain-acting-for" not in h for h in headers)
    refused = await _decides(docchain, PERSON_TOKEN)
    assert (refused.status_code, refused.json()["detail"]) == (
        403,
        "You wrote this version, so you cannot decide on it.",
    )


async def test_an_apps_igni_names_the_person_it_acts_for(approvals, docchain):
    async def access() -> tuple[str, str]:
        return "https://docchain.test", APP_TOKEN

    approvals.client = DocChainClient(access, transport=httpx.MockTransport(docchain.handler))
    approvals.publisher = DocChainPublisher(approvals.store, approvals.client)

    await _published(approvals)

    headers = [h for method, _, h in docchain.calls if method == "POST"]
    assert headers
    assert all(
        h["x-docchain-actor"] == "agent" and h["x-docchain-acting-for"] == PERSON for h in headers
    )


async def test_the_packs_approvers_decide_when_it_names_them(approvals, docchain):
    ApprovalsInEffect.publish(ApprovalsPolicy(docchain_project=PROJECT, approvers=("u-cfo",)), None)

    await _published(approvals)

    assert docchain.docs["s-req-1"]["approval_policy"]["approvers"] == [
        {"kind": "person", "id": "u-cfo"}
    ]


async def test_nothing_is_published_unless_the_pack_names_a_project(approvals, docchain):
    ApprovalsInEffect.publish(ApprovalsPolicy(), None)

    assert not await approvals.asked("chat-1", "req-1", _asked())
    assert await approvals.publisher.publish_due() == 0
    assert docchain.calls == []


# ── CORE-4: a decision in DocChain settles the ask ────────────────


async def test_an_approval_continues_the_run_once(approvals, docchain, settled):
    await _published(approvals)
    docchain.decide("req-1", "approved")

    first = await approvals.intake.on_item(
        {"slug": "s-req-1", "decision": {"seq": 2, "kind": "approve"}}
    )
    again = await approvals.intake.on_item(
        {"slug": "s-req-1", "decision": {"seq": 2, "kind": "approve"}}
    )
    docchain.decide("req-1", "withdrawn")
    later = await approvals.intake.on_item(
        {"slug": "s-req-1", "decision": {"seq": 3, "kind": "withdraw"}}
    )

    assert first == "settled: approve"
    assert again == later == "settled before"
    assert settled.calls == [("chat-1", "req-1", True)]


async def test_two_items_for_one_decision_at_once_settle_it_once(approvals, docchain, settled):
    await _published(approvals)
    docchain.decide("req-1", "approved")

    answers = await asyncio.gather(
        approvals.intake.on_item({"slug": "s-req-1"}), approvals.intake.on_item({"slug": "s-req-1"})
    )

    assert sorted(answers) == ["settled before", "settled: approve"]
    assert settled.calls == [("chat-1", "req-1", True)]


async def test_a_decision_whose_run_could_not_be_continued_is_read_again(
    approvals, docchain, settled
):
    await _published(approvals)
    docchain.decide("req-1", "approved")
    failing = settled.__call__

    async def broken(*args: Any) -> bool:
        await failing(*args)
        raise RuntimeError("the session could not be loaded")

    approvals.intake._settle = broken
    with pytest.raises(RuntimeError):
        await approvals.intake.on_item({"slug": "s-req-1"})
    approvals.intake._settle = settled

    assert await approvals.intake.on_attach("chat-1") == 1
    assert settled.calls == [("chat-1", "req-1", True), ("chat-1", "req-1", True)]


@pytest.mark.parametrize("state", ["rejected", "withdrawn", "expired"])
async def test_a_refusal_declines_the_run(approvals, docchain, settled, state):
    await _published(approvals)
    docchain.decide("req-1", state)

    assert await approvals.intake.on_item({"slug": "s-req-1"}) == "settled: decline"
    assert settled.calls == [("chat-1", "req-1", False)]


async def test_a_pending_ask_waits(approvals, settled):
    await _published(approvals)

    assert (await approvals.intake.on_item({"slug": "s-req-1"})).startswith("waits")
    assert settled.calls == []


@pytest.mark.parametrize(
    "changed",
    [
        {"nonce": "another"},
        {"action_digest": "e" * 64},
        {"expires_at": 1},
        {"tool": "git_force_push"},
        {"requirement_id": "req-other"},
    ],
    ids=["nonce", "digest", "expiry", "tool", "ask"],
)
async def test_an_approval_of_another_ask_than_igni_raised_is_not_acted_on(
    approvals, docchain, settled, changed
):
    await _published(approvals)
    version = docchain.docs["s-req-1"]["versions"][1]
    tampered = Binding.model_validate_json(version["content"]).model_copy(update=changed)
    version["content"] = tampered.content()
    docchain.decide("req-1", "approved")

    assert (await approvals.intake.on_item({"slug": "s-req-1"})).startswith("waits")
    assert settled.calls == []


async def test_an_approval_after_the_ask_expired_declines_it(approvals, docchain, settled, clock):
    await _published(approvals)
    docchain.decide("req-1", "approved")
    clock.now += ASK_LIFETIME_SECONDS + 1

    assert await approvals.intake.on_item({"slug": "s-req-1"}) == "settled: decline"
    assert settled.calls == [("chat-1", "req-1", False)]


async def test_a_window_attaching_reads_what_was_decided_meanwhile(approvals, docchain, settled):
    await _published(approvals, "req-1")
    await approvals.asked("chat-2", "req-2", _asked("req-2"))
    await approvals.publisher.publish_due()
    docchain.decide("req-1", "approved")
    docchain.decide("req-2", "approved")

    assert await approvals.intake.on_attach("chat-1") == 1
    assert settled.calls == [("chat-1", "req-1", True)]


async def test_an_item_for_an_ask_this_igni_did_not_raise_changes_nothing(approvals, settled):
    assert await approvals.intake.on_item({"slug": "s-unknown"}) == "not an ask of this igni"
    assert settled.calls == []


def _item(extension_id: str = "igni.docchain", type_: str = "approval_decided") -> ServiceEvent:
    return ServiceEvent(
        event_id="e1", extension_id=extension_id, type=type_, payload={"slug": "s-req-1"}
    )


async def test_the_inbox_takes_approval_decided_and_hands_other_events_on(
    approvals, docchain, settled
):
    await _published(approvals)
    docchain.decide("req-1", "approved")
    handed: list[str] = []

    async def extensions(item: ServiceEvent) -> EventHandling:
        handed.append(item.type)
        return EventHandling(handled=True)

    events = DocChainDecisionEvents(lambda: approvals.intake, extensions)
    taken = await events(_item())
    other = await events(_item(type_="index.ready"))

    assert taken.handled and other.handled
    assert handed == ["index.ready"]
    assert settled.calls == [("chat-1", "req-1", True)]


async def test_approval_decided_while_docchain_is_down_is_not_handled_and_says_why(
    approvals, docchain
):
    await _published(approvals)
    docchain.down = True

    handling = await DocChainDecisionEvents(lambda: approvals.intake, None)(_item())

    assert not handling.handled
    assert "DocChain could not be read" in handling.reason


# ── CORE-5: what came of an approved call ─────────────────────────


def _approved(requirement_id: str = "req-1") -> ApprovedAction:
    return ApprovedAction(
        tool_name="git_push", action_digest="d" * 64, requirement_id=requirement_id
    )


async def test_an_approved_call_that_ran_has_a_result_built_on_its_ask(approvals, docchain):
    await _published(approvals)
    docchain.decide("req-1", "approved")

    await approvals.ran(_approved(), 1_800_000_100.0, 1_800_000_105.0, True)
    assert await approvals.publisher.publish_due() == 1

    result = docchain.docs["s-req-1.result"]
    assert result["type"] == "agent_action_result"
    version = result["versions"][1]
    assert version["sources"] == {"pins": [{"doc_id": "req-1", "n": 1, "state": "confirmed"}]}
    assert version["metadata"]["outcome"] == "succeeded"
    assert approvals.store.get("req-1").result_state == "published"
    assert await approvals.publisher.publish_due() == 0


async def test_a_result_docchain_refuses_is_recorded_and_not_sent_again(approvals, docchain):
    await _published(approvals)
    docchain.decide("req-1", "withdrawn")

    await approvals.ran(_approved(), 1_800_000_100.0, 1_800_000_105.0, False)
    assert await approvals.publisher.publish_due() == 0

    assert approvals.store.get("req-1").result_state.startswith("refused: 409")
    assert await approvals.publisher.publish_due() == 0
    assert "s-req-1.result" in docchain.docs and docchain.docs["s-req-1.result"]["versions"] == {}


async def test_a_call_nobody_published_writes_no_result(approvals, docchain):
    await approvals.ran(_approved("never-asked"), 1.0, 2.0, True)

    assert await approvals.publisher.publish_due() == 0
    assert docchain.calls == []


async def test_approved_actions_tell_what_came_of_each_call():
    told: list[tuple[str, bool]] = []

    async def observer(action: ApprovedAction, started: float, ended: float, ok: bool) -> None:
        told.append((action.requirement_id, ok))

    async def broken(action: ApprovedAction, started: float, ended: float, ok: bool) -> None:
        raise RuntimeError("an observer that fails")

    actions = ApprovedActions()
    actions.on_ran(broken)
    actions.on_ran(observer)
    await actions.ran(_approved("req-9"), 1.0, 2.0, False)

    assert told == [("req-9", False)]


# ── What DocChain may read ────────────────────────────────────────


@pytest.mark.parametrize(
    "value",
    [
        "AKIAABCDEFGHIJKLMNOP",
        "-----BEGIN RSA PRIVATE KEY-----\nabc",
        "xoxb-1234567890-abcdef",
        "sk-" + "x" * 30,
        "Bearer " + "y" * 30,
        "https://bob:hunter2@example.com/repo.git",
        SECRET,
    ],
)
def test_a_value_shaped_like_a_credential_is_hashed(value: str):
    assert redacted({"note": value}) == {"note": hashed(value)}


def test_a_value_under_a_secret_key_is_hashed_and_plain_values_stay():
    assert redacted(
        {"password": "p", "nested": [{"api_key": "k"}], "branch": "main", "count": 3}
    ) == {
        "password": hashed("p"),
        "nested": [{"api_key": hashed("k")}],
        "branch": "main",
        "count": 3,
    }


# ── The backend settles an ask as a window's answer would ─────────


class _Hitl:
    def __init__(self, waiting: set[str]) -> None:
        self.waiting = waiting
        self.resolved: list[list[msg.HITLDecision]] = []

    def waits_on(self, requirement_id: str) -> bool:
        return requirement_id in self.waiting

    def waits_in_run(self, requirement_id: str) -> bool:
        """No live run here waits on a call put to the phone (CORE-8)."""
        return False

    async def resolve_batch(self, decisions: list[msg.HITLDecision]):
        self.resolved.append(decisions)
        yield msg.StreamEnd()


class _Runs:
    def __init__(self) -> None:
        self.released: list[Any] = []
        self.announced: list[list[str]] = []

    def announce_resolved(self, requirement_ids: list[str]) -> None:
        self.announced.append(requirement_ids)

    def continue_released(self, released: Any) -> None:
        self.released.append(released)


def _backend(tmp_path: Path, waiting: set[str]) -> tuple[DocChainApprovals, _Hitl, _Runs]:
    hitl, runs = _Hitl(waiting), _Runs()
    runtime = SimpleNamespace(
        backend=SimpleNamespace(controllers=SimpleNamespace(hitl=hitl, runs=runs))
    )

    async def get_or_create(session_id: str) -> Any:
        return runtime

    orchestrator = SimpleNamespace(pool=SimpleNamespace(get_or_create=get_or_create))

    async def access() -> tuple[str, str]:
        return "https://docchain.test", "t"

    built = DocChainApprovals(
        db=Database(tmp_path / "state.db"),
        access=access,
        orchestrator=orchestrator,
        person=lambda: PERSON,
    )
    return built, hitl, runs


@pytest.mark.parametrize(("approve", "action"), [(True, "confirm"), (False, "reject")])
async def test_settling_continues_the_waiting_run_with_no_window(
    tmp_path: Path, approve: bool, action: str
):
    built, hitl, runs = _backend(tmp_path, {"req-1"})

    assert await built._settle("chat-1", "req-1", approve, "from DocChain")
    [released] = runs.released
    streamed = [proto async for proto in released()]

    assert [[(d.requirement_id, d.action) for d in batch] for batch in hitl.resolved] == [
        [("req-1", action)]
    ]
    assert streamed == [msg.StreamEnd()]
    assert runs.announced == [["req-1"]], "every window is told the ask is answered"


async def test_settling_an_ask_nothing_waits_on_changes_nothing(tmp_path: Path):
    built, hitl, runs = _backend(tmp_path, set())

    assert not await built._settle("chat-1", "req-1", True, "from DocChain")
    assert runs.released == [] and hitl.resolved == [] and runs.announced == []


# ── From which tier DocChain is to refuse an unsigned decision ────


async def test_a_published_ask_tells_docchain_from_which_tier_a_decision_is_signed(
    approvals, docchain
):
    plain = _asked()
    assert plain.request is not None
    asked = plain.model_copy(
        update={"request": plain.request.model_copy(update={"signed_from_tier": 2})}
    )

    assert await approvals.asked("chat-1", "req-1", asked)
    assert await approvals.publisher.publish_due() == 1

    [doc] = docchain.docs.values()
    assert doc["versions"][1]["metadata"]["signed_from_tier"] == 2


async def test_an_ask_whose_pack_needs_no_signature_leaves_the_field_out(approvals, docchain):
    await _published(approvals)

    [doc] = docchain.docs.values()
    assert "signed_from_tier" not in doc["versions"][1]["metadata"]
