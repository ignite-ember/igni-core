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
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar

from igni_core.core.activity import background
from igni_core.core.approvals.approved_actions import ApprovedAction
from igni_core.core.approvals.docchain.client import DocChainAccess, DocChainClient
from igni_core.core.approvals.docchain.device_signatures import DeviceKeys, SignedApproval
from igni_core.core.approvals.docchain.documents import AskDocument
from igni_core.core.approvals.docchain.intake import DOCCHAIN_EXTENSION, DecisionIntake
from igni_core.core.approvals.docchain.publisher import DocChainPublisher
from igni_core.core.approvals.docchain.store import DocChainAsks
from igni_core.core.auth.credentials import CloudCredentials
from igni_core.core.db.database import Database
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.extensions.origin import ExtensionOrigins
from igni_core.extensions.service_token import AGENT, ServiceTokenExchange
from igni_core.protocol import messages as msg

if TYPE_CHECKING:
    from igni_core.backend.schemas_pause import PendingRequirement

logger = logging.getLogger(__name__)

#: How long an ask published to DocChain may wait for a decision.
ASK_LIFETIME_SECONDS = 24 * 60 * 60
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
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = DocChainAsks(db, clock=clock)
        self.client = DocChainClient(access)
        self.publisher = DocChainPublisher(self.store, self.client)
        self.intake = DecisionIntake(
            self.store, self.client, self._settle, signed=SignedApproval(keys, org), clock=clock
        )
        self._orchestrator = orchestrator
        self._person = person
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
        self.publisher.start()

    async def stop(self) -> None:
        if DocChainApprovals._current is self:
            DocChainApprovals._current = None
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
        policy = ApprovalsInEffect.vm()
        request: msg.HITLRequest | None = entry.request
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
        approvers = list(policy.approvers) if policy is not None and policy.approvers else [person]
        ask = AskDocument.of(
            project_id=project,
            requirement_id=requirement_id,
            tool=request.tool_name,
            summary=request.details or request.friendly_name or request.tool_name,
            tool_args=dict(request.tool_args),
            action_digest=request.action_digest,
            tier=request.tier,
            nonce=request.nonce,
            policy_etag=request.policy_etag,
            signed_from_tier=request.signed_from_tier,
            session_id=session_id,
            run_id=entry.run_id or "",
            started_by=person,
            approvers=approvers,
            expires_at=int(self._clock()) + ASK_LIFETIME_SECONDS,
        )
        kept = await self.store.record(ask, session_id=session_id, run_id=entry.run_id or "")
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
        """
        runtime = await self._orchestrator.pool.get_or_create(session_id)
        controllers = runtime.backend.controllers
        if not controllers.hitl.waits_on(requirement_id):
            return False
        action = msg.HITLAction.CONFIRM if approve else msg.HITLAction.REJECT
        decision = msg.HITLDecision(requirement_id=requirement_id, action=action.value)
        controllers.runs.announce_resolved([requirement_id])
        controllers.runs.continue_released(lambda: controllers.hitl.resolve_batch([decision]))
        return True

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
]
