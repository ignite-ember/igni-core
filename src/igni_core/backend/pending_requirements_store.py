"""Store for HITL requirements paused waiting on a user decision.

Invariant enforced by the store: a requirement id lives in
``_pending`` XOR in ``_auto_resolved`` — never both. Both buckets
are private; every read and write goes through the methods below, so
the invariant has one place to live.

Both buckets are written through to an
:class:`~igni_core.core.approvals.journal.ApprovalJournal` when
the store is given one (the backend always does): an approval is a row
in the project's database from the moment it is asked until it is
answered or its run ends, and :meth:`restore` reads them back after a
restart, so the question is shown again and can be answered — the run
resumes from Agno's own copy of it (``acontinue_run`` by ``run_id``).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from agno.run.requirement import RunRequirement

from igni_core.backend.schemas_pause import PendingRequirement
from igni_core.core.approvals.journal import ApprovalJournal
from igni_core.core.approvals.records import ApprovalOrigin
from igni_core.protocol import messages as msg

logger = logging.getLogger(__name__)

#: ``(session_id, requirement_id, entry)``: an ask was put to the person.
AskObserver = Callable[[str, str, PendingRequirement], Awaitable[None]]


class PendingRequirementsStore:
    """Two-bucket store for paused-and-not-yet-resolved requirements.

    Bucket A (``_pending``): requirement is waiting for a user
    decision. Populated by :meth:`PauseHandler.handle` (via
    :meth:`register`); drained by :meth:`HitlController.resolve_batch`
    (via :meth:`pop`).

    Bucket B (``_auto_resolved``): requirement was decided by the
    permission evaluator BEFORE the user got a chance. Stashed by
    :meth:`PauseHandler.handle` for mixed pauses (some reqs need
    the user, others don't) so ``resolve_hitl_batch`` can merge
    them into the eventual ``acontinue_run`` call. Drained by
    :meth:`drain_auto_resolved`.
    """

    def __init__(
        self,
        journal: ApprovalJournal | None = None,
        session_id: Callable[[], str] | None = None,
    ) -> None:
        """Empty store — one instance per :class:`BackendServer`.

        ``journal`` and ``session_id`` (asked on every write: the
        backend's session id can change under it) make it durable;
        without them it is memory only, as tests build it.
        """
        self._pending: dict[str, PendingRequirement] = {}
        self._auto_resolved: dict[str, list[RunRequirement]] = {}
        self._journal = journal
        self._session_id = session_id
        #: Main-agent runs a previous backend was continuing when it died.
        self._interrupted_runs: list[str] = []
        #: Told of each ask put to the person (``backend/docchain_approvals.py``).
        self._asked: list[AskObserver] = []

    def observe_asks(self, observer: AskObserver) -> None:
        """Tell ``observer`` of every ask registered from now on, after its journal row."""
        self._asked.append(observer)

    # ── Durability ────────────────────────────────────────────────

    def restore(self, session_id: str) -> int:
        """Read back what ``session_id`` left waiting. Returns how many
        approvals wait on the person."""
        if self._journal is None:
            return 0
        restored = 0
        for stored in self._journal.waiting(session_id):
            if stored.origin is ApprovalOrigin.MAIN:
                self._pending[stored.requirement_id] = PendingRequirement(
                    req=stored.requirement, run_id=stored.run_id or None, request=stored.request
                )
                restored += 1
            elif stored.origin is ApprovalOrigin.AUTO_RESOLVED:
                self._auto_resolved.setdefault(stored.run_id, []).append(stored.requirement)
            elif stored.origin is ApprovalOrigin.CONTINUING:
                self._interrupted_runs.append(stored.run_id)
        return restored

    async def begin_continuing(self, run_id: str) -> None:
        """The run's approvals are answered and it is being continued."""
        if self._journal is not None:
            await self._journal.record_continuing(session_id=self._current_session(), run_id=run_id)

    async def end_continuing(self, run_id: str) -> None:
        if self._journal is not None:
            await self._journal.forget_continuing(run_id)

    async def take_interrupted_runs(self) -> list[str]:
        """Runs whose continuation the previous backend did not finish —
        each returned once; the marker goes with it."""
        runs, self._interrupted_runs = self._interrupted_runs, []
        for run_id in runs:
            await self.end_continuing(run_id)
        return runs

    def waiting_messages(self) -> list[msg.RunPaused]:
        """One ``RunPaused`` per run with approvals waiting — what a
        window attaching to the session is shown again."""
        by_run: dict[str, list[msg.HITLRequest]] = {}
        for entry in self._pending.values():
            if entry.request is not None:
                by_run.setdefault(entry.run_id or "", []).append(entry.request)
        return [
            msg.RunPaused(run_id=run_id, requirements=requests)
            for run_id, requests in by_run.items()
        ]

    def _current_session(self) -> str:
        return self._session_id() if self._session_id is not None else ""

    # ── Read/mutate the pending bucket ────────────────────────────

    async def register(self, req_id: str, entry: PendingRequirement) -> None:
        """Stash a requirement waiting for the user."""
        self._pending[req_id] = entry
        if self._journal is not None and isinstance(entry.req, RunRequirement):
            await self._journal.record(
                requirement_id=req_id,
                session_id=self._current_session(),
                run_id=entry.run_id,
                origin=ApprovalOrigin.MAIN,
                requirement=entry.req,
                request=entry.request,
            )
        for observer in self._asked:
            try:
                await observer(self._current_session(), req_id, entry)
            except Exception:  # noqa: BLE001 — an observer never stops an ask being asked
                logger.exception("an ask observer failed for %s", req_id)

    async def pop(self, req_id: str) -> PendingRequirement | None:
        """Remove and return the pending requirement, or ``None`` if
        unknown. Used by both the sub-agent-claim path (drop the
        main-team entry to keep the store clean) and the user-
        decision resolver."""
        entry = self._pending.pop(req_id, None)
        if entry is not None and self._journal is not None:
            await self._journal.forget(req_id)
        return entry

    def pending_ids(self) -> list[str]:
        """Snapshot of currently-pending requirement ids."""
        return list(self._pending.keys())

    def entry(self, req_id: str) -> PendingRequirement | None:
        """The pending requirement ``req_id``, left in place; ``None`` if unknown."""
        return self._pending.get(req_id)

    def waiting_ids(self, run_id: str) -> list[str]:
        """The ids of ``run_id``'s approvals waiting on the person, in the order asked."""
        return [rid for rid, entry in self._pending.items() if entry.run_id == run_id]

    def waiting_runs(self) -> list[str]:
        """The runs with an approval waiting on the person, each once, in the order asked."""
        return list(dict.fromkeys(e.run_id for e in self._pending.values() if e.run_id))

    async def sweep_run(self, run_id: str) -> int:
        """Remove every pending entry tied to a finished run.

        Called when a run completes/errors without going through
        ``resolve_hitl_batch`` (which would've popped them). Also
        drops the corresponding ``_auto_resolved`` bucket so the
        pair invariant holds. Returns the number of pending
        entries evicted.
        """
        stale = [rid for rid, entry in self._pending.items() if entry.run_id == run_id]
        for rid in stale:
            self._pending.pop(rid, None)
        self._auto_resolved.pop(run_id, None)
        if self._journal is not None:
            await self._journal.forget_run(run_id)
        if stale:
            logger.debug(
                "sweep_run: dropped %d stale requirement(s) for run_id=%s",
                len(stale),
                run_id,
            )
        return len(stale)

    async def drop_waiting(self) -> int:
        """Drop every approval waiting on the person, with what the
        evaluator decided for the same runs: the person cancelled the run
        they paused, so no later answer may continue it.

        The journal's rows go too, so a restart does not ask again.
        Returns the number of approvals dropped.
        """
        dropped = list(self._pending)
        runs = list(self._auto_resolved)
        self._pending.clear()
        self._auto_resolved.clear()
        if self._journal is not None:
            for req_id in dropped:
                await self._journal.forget(req_id)
            for run_id in runs:
                await self._journal.forget_run(run_id, origin=ApprovalOrigin.AUTO_RESOLVED)
        return len(dropped)

    # ── Read/mutate the auto-resolved bucket ──────────────────────

    async def stash_auto_resolved(self, run_id: str, reqs: list[RunRequirement]) -> None:
        """Append evaluator-resolved requirements to the run's bucket.

        Used by :meth:`PauseHandler.handle` on the mixed-pause path
        so ``resolve_hitl_batch`` can drain them alongside the
        user-resolved reqs."""
        if not reqs:
            return
        self._auto_resolved.setdefault(run_id, []).extend(reqs)
        if self._journal is not None:
            for req in reqs:
                await self._journal.record_auto_resolved(
                    session_id=self._current_session(), run_id=run_id, requirement=req
                )

    async def drain_auto_resolved(self, run_id: str | None) -> list[RunRequirement]:
        """Pop and return the auto-resolved list for a run.

        Returns ``[]`` when ``run_id`` is ``None`` or absent — used
        by :meth:`HitlController._merge_auto_resolved` which must always
        merge cleanly even for runs that never triggered an
        auto-decision."""
        if run_id is None:
            return []
        drained = self._auto_resolved.pop(run_id, [])
        if drained and self._journal is not None:
            await self._journal.forget_run(run_id, origin=ApprovalOrigin.AUTO_RESOLVED)
        return drained

    def auto_resolved_for(self, run_id: str) -> list[RunRequirement]:
        """Copy of the requirements the evaluator decided for ``run_id``
        and that wait to be merged into its continuation."""
        return list(self._auto_resolved.get(run_id, []))
