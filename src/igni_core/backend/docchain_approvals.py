"""This igni's asks in DocChain: published as they are raised, settled from there, their results written (CORE-3/4/5).

One per backend process, built where the service-event ingress is
(``backend/app.py``) once igni can reach DocChain's service, and found by
every session through :meth:`DocChainApprovals.current`: a session built
before it, or without it, publishes nothing and is settled only by its
windows, as before.

Off unless the group pack names the DocChain project asks go to
(``approvals.docchain_project``). Who decides an ask is the pack's
``approvals.approvers`` when it names any, else the person whose run asked.
DocChain never lets the writer of a version approve it, so the person can
approve their own run's asks only when this igni writes as someone else
than them: an app's VM does; a person's VM writes as the person, and needs
the pack to name approvers (``docs/design/docchain-approvals.md``, "Who decides").

It is also where an ask nobody here can answer goes to wait for a phone of
those who decide it, when the pack turns ``approvals.remote`` on (CORE-8):
started, it provides ``RemoteApproval`` (``core/approvals/remote.py``).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar

from igni_core.core.activity import background
from igni_core.core.approvals.approved_actions import ApprovedAction
from igni_core.core.approvals.docchain.ask_spaces import AskSpaces
from igni_core.core.approvals.docchain.client import DocChainAccess, DocChainClient
from igni_core.core.approvals.docchain.device_signatures import (
    DeviceKeys,
    DeviceKeysUnavailable,
    SignedApproval,
)
from igni_core.core.approvals.docchain.documents import AskDocument
from igni_core.core.approvals.docchain.intake import DOCCHAIN_EXTENSION, DecisionIntake
from igni_core.core.approvals.docchain.publisher import DocChainPublisher
from igni_core.core.approvals.docchain.store import EXPIRED, DocChainAsks
from igni_core.core.approvals.remote import RemoteApproval
from igni_core.core.auth.credentials import CloudCredentials
from igni_core.core.db.database import Database
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import DEFAULT_ASK_TTL_SECONDS, ApprovalsPolicy
from igni_core.extensions.origin import ExtensionOrigins
from igni_core.extensions.service_token import AGENT, ServiceTokenExchange
from igni_core.protocol import messages as msg

if TYPE_CHECKING:
    from igni_core.backend.schemas_pause import PendingRequirement

logger = logging.getLogger(__name__)

#: How long an ask published to DocChain waits for a decision when it was raised with no expiry of its own.
ASK_LIFETIME_SECONDS = DEFAULT_ASK_TTL_SECONDS
SUCCEEDED = "succeeded"
FAILED = "failed"


class DocChainApprovals:
    _current: ClassVar[DocChainApprovals | None] = None

    def __init__(
        self,
        *,
        db: Database,
        access: DocChainAccess,
        orchestrator: Any,
        person: Callable[[], str | None],
        keys: DeviceKeys | None = None,
        org: Callable[[], str | None] = lambda: None,
        space: Callable[[], str | None] = lambda: None,
        ask_spaces: AskSpaces | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = DocChainAsks(db, clock=clock)
        self.client = DocChainClient(access)
        # In a person's further space, each ask is recorded with igni server before it can be decided (SRV-6).
        self.publisher = DocChainPublisher(self.store, self.client, ask_spaces)
        self.intake = DecisionIntake(
            self.store, self.client, self._settle, signed=SignedApproval(keys, org), clock=clock
        )
        self._orchestrator = orchestrator
        self._person = person
        #: The name of the person's further space this igni runs in, if it does (CORE-10).
        self._space = space
        self._keys = keys
        self._clock = clock

    # ── The process's one ─────────────────────────────────────────

    @classmethod
    def current(cls) -> DocChainApprovals | None:
        return cls._current

    @classmethod
    def current_intake(cls) -> DecisionIntake | None:
        return cls._current.intake if cls._current is not None else None

    def start(self) -> None:
        DocChainApprovals._current = self
        RemoteApproval.provide(self)
        self.publisher.start()

    async def stop(self) -> None:
        if DocChainApprovals._current is self:
            DocChainApprovals._current = None
        RemoteApproval.withdraw(self)
        await self.publisher.stop()

    # ── Hooks every session's stores call ─────────────────────────

    @classmethod
    async def asked_hook(
        cls, session_id: str, requirement_id: str, entry: PendingRequirement
    ) -> None:
        if cls._current is not None:
            await cls._current.asked(session_id, requirement_id, entry)

    @classmethod
    async def ran_hook(
        cls, action: ApprovedAction, started_at: float, ended_at: float, ok: bool
    ) -> None:
        if cls._current is not None:
            await cls._current.ran(action, started_at, ended_at, ok)

    @classmethod
    def attached(cls, session_id: str) -> None:
        """A window attached to ``session_id``: read what DocChain decided on its asks meanwhile."""
        current = cls._current
        if current is None or not session_id:
            return

        async def read() -> None:
            try:
                await current.intake.on_attach(session_id)
            except Exception:  # noqa: BLE001 — an attach never fails for DocChain
                logger.exception("reading DocChain's decisions on attach failed")

        background.start_if_running(
            read(), holder="docchain-decisions", reason="reading DocChain's decisions"
        )

    # ── CORE-3: an ask raised is published ────────────────────────

    async def asked(self, session_id: str, requirement_id: str, entry: PendingRequirement) -> bool:
        """Keep the ask ``entry`` raised to publish, when the pack sends asks to DocChain."""
        return await self._keep(session_id, requirement_id, entry.request, entry.run_id or "")

    async def _keep(
        self,
        session_id: str,
        requirement_id: str,
        request: msg.HITLRequest | None,
        run_id: str,
    ) -> bool:
        """Keep ``request`` to publish, when the pack sends asks to DocChain; whether it was kept."""
        policy = ApprovalsInEffect.vm()
        project = policy.docchain_project if policy is not None else None
        if (
            not project
            or request is None
            or request.tier < 1
            or not request.action_digest
            or not request.nonce
        ):
            return False
        person = self._person()
        if not person:
            logger.info("ask %s not published: nobody is signed in", requirement_id)
            return False
        approvers = self._deciders(policy, person)
        ask = AskDocument.of(
            project_id=project,
            requirement_id=requirement_id,
            tool=request.tool_name,
            summary=self._summary(request),
            tool_args=dict(request.tool_args),
            action_digest=request.action_digest,
            tier=request.tier,
            nonce=request.nonce,
            policy_etag=request.policy_etag,
            signed_from_tier=request.signed_from_tier,
            session_id=session_id,
            run_id=run_id,
            started_by=person,
            approvers=approvers,
            # When igni stops waiting on it: the ask's own expiry, which the
            # window and the journal show too (CORE-7).
            expires_at=(
                request.expires_at
                if request.expires_at is not None
                else int(self._clock()) + ASK_LIFETIME_SECONDS
            ),
        )
        kept = await self.store.record(ask, session_id=session_id, run_id=run_id)
        self.publisher.kick()
        return kept

    # ── CORE-4: a decision settles the ask ────────────────────────

    async def _settle(
        self, session_id: str, requirement_id: str, approve: bool, reason: str
    ) -> bool:
        """Answer the waiting ask as a window would, with no window needed; whether it waited.

        Every window showing the ask closes it first, as they do when one
        window answers (``requirement_resolved``): the decision was made on
        another device, so no window here answered it.

        The main agent's paused run is continued. A call a live run waits on
        in this process (CORE-8: one put to the phone because nobody here
        could answer) is answered where it waits, and the run goes on itself.
        """
        runtime = await self._orchestrator.pool.get_or_create(session_id)
        controllers = runtime.backend.controllers
        action = msg.HITLAction.CONFIRM if approve else msg.HITLAction.REJECT
        if controllers.hitl.waits_on(requirement_id):
            decision = msg.HITLDecision(requirement_id=requirement_id, action=action.value)
            controllers.runs.announce_resolved([requirement_id])
            controllers.runs.continue_released(lambda: controllers.hitl.resolve_batch([decision]))
            return True
        if controllers.hitl.waits_in_run(requirement_id):
            controllers.runs.announce_resolved([requirement_id])
            return await controllers.hitl.answer_in_run(requirement_id, action)
        return False

    # ── CORE-7: an ask that expired ───────────────────────────────

    async def expired(self, requirement_id: str) -> bool:
        """igni stopped waiting on the ask: nothing DocChain says of it from now on settles it.

        Settled ``expired`` before the run is declined, in the same
        conditional update a decision takes, so an approval read at the same
        moment either settled it first or is never acted on. Whether this
        settled it: ``False`` for an ask not kept for DocChain, or settled
        before.

        DocChain has no way for igni to withdraw the ask: its ``withdraw`` is
        an approver's taking back an approval, refused on a pending version
        and to the version's writer (``docs/design/docchain-approvals.md``,
        "Gaps"). So the ask stays pending there, and its ``expires_at`` says
        igni no longer waits on it.
        """
        ask = self.store.get(requirement_id)
        if ask is None:
            return False
        settled = await self.store.settle(requirement_id, EXPIRED)
        if settled:
            logger.info(
                "ask %s expired; settled here, left pending in DocChain (%s), which igni cannot withdraw",
                requirement_id,
                ask.slug or "not published",
            )
        return settled

    # ── CORE-8: an ask nobody here can answer waits for the phone ──

    async def remote_refusal(self) -> str | None:
        """Why an ask raised now, with nobody here to answer it, cannot wait for a phone; ``None`` when it can.

        It can when the pack turns ``approvals.remote`` on and names the
        DocChain project, somebody is signed in, and igni server lists an
        active phone key for one of those who will decide the ask: the
        pack's ``approvals.approvers`` when it names any, else the person,
        as the ask is published. Whoever igni server cannot say about is
        taken to have no phone.
        """
        policy = ApprovalsInEffect.vm()
        if policy is None or not policy.remote:
            return "the pack's approvals.remote is off"
        if not policy.docchain_project:
            return "the pack names no DocChain project to send the ask to"
        person = self._person()
        if not person:
            return "nobody is signed in to igni"
        if self._keys is None:
            return "this igni cannot read phone keys"
        whose = "the ask's approvers have" if policy.approvers else "the person has"
        unknown: DeviceKeysUnavailable | None = None
        for decider in self._deciders(policy, person):
            try:
                if await self._keys.of(decider):
                    return None
            except DeviceKeysUnavailable as exc:
                unknown = exc
        if unknown is not None:
            return f"igni server cannot say whether {whose} a phone, so taken as none ({unknown})"
        if policy.approvers:
            return "none of the ask's approvers has an active phone"
        return "the person has no active phone"

    def _summary(self, request: msg.HITLRequest) -> str:
        """What the ask is, and, raised in a person's further space, which one.

        The ask already names its person (``started_by``). DocChain's
        ``agent_action`` has no field for the space, so the summary the
        phone shows says it.
        """
        summary = request.details or request.friendly_name or request.tool_name
        space = self._space()
        return f"In {space}: {summary}" if space else summary

    @staticmethod
    def _deciders(policy: ApprovalsPolicy | None, person: str) -> list[str]:
        """Who decides an ask: the pack's ``approvals.approvers`` when it names any, else the person."""
        return list(policy.approvers) if policy is not None and policy.approvers else [person]

    async def publish_remote(
        self, session_id: str, requirement_id: str, request: msg.HITLRequest, run_id: str
    ) -> bool:
        """Keep a call a live run waits on to publish: the phone decides it."""
        return await self._keep(session_id, requirement_id, request, run_id)

    async def stopped_waiting(self, requirement_id: str) -> bool:
        """A call put to the phone ended unanswered here: no decision read from now on acts on it."""
        return await self.expired(requirement_id)

    # ── CORE-5: what came of an approved call ─────────────────────

    async def ran(
        self, action: ApprovedAction, started_at: float, ended_at: float, ok: bool
    ) -> None:
        if self.store.get(action.requirement_id) is None:
            return
        await self.store.ran(
            action.requirement_id,
            outcome=SUCCEEDED if ok else FAILED,
            started_at=int(started_at),
            ended_at=int(ended_at),
        )
        self.publisher.kick()


def docchain_access(exchange: ServiceTokenExchange, origins: ExtensionOrigins) -> DocChainAccess:
    """DocChain's URL, as its installed extension names it, and a token igni server issued for it.

    The person's agent's token (``AGENT``): igni writes its asks as the agent, so the person can decide on them;
    DocChain records the agent as the writer and the person as whom it acts for. In an app's or a space's VM the
    session is the app's or the space's own, and igni server answers with that token, as before.
    """

    async def access() -> tuple[str, str]:
        url = origins.service_url_for(DOCCHAIN_EXTENSION)
        if not url:
            raise LookupError("DocChain's extension is not installed here")
        token = await exchange.token_for(url, actor=AGENT)
        return url, token.access_token

    return access


def signed_in_person(credentials_file: str | None) -> Callable[[], str | None]:
    """The id of whoever is signed in to igni here, read fresh each time."""

    def person() -> str | None:
        credentials = CloudCredentials(credentials_file)
        return credentials.user_id if credentials.is_authenticated and credentials.user_id else None

    return person


def signed_in_space(credentials_file: str | None) -> Callable[[], str | None]:
    """The name of the person's further space igni runs in, read fresh each time; ``None`` elsewhere."""

    def space() -> str | None:
        credentials = CloudCredentials(credentials_file)
        return credentials.space_name if credentials.is_authenticated else None

    return space


def signed_in_space_id(credentials_file: str | None) -> Callable[[], str | None]:
    """The id of the person's further space igni runs in, read fresh each time; ``None`` elsewhere."""

    def space_id() -> str | None:
        credentials = CloudCredentials(credentials_file)
        return credentials.space if credentials.is_authenticated else None

    return space_id


def signed_in_org(credentials_file: str | None) -> Callable[[], str | None]:
    """The organisation whoever is signed in to igni here is signed in to, read fresh each time."""

    def org() -> str | None:
        credentials = CloudCredentials(credentials_file)
        return credentials.org_id if credentials.is_authenticated and credentials.org_id else None

    return org


__all__ = [
    "ASK_LIFETIME_SECONDS",
    "DocChainApprovals",
    "docchain_access",
    "signed_in_org",
    "signed_in_person",
    "signed_in_space",
    "signed_in_space_id",
]
