"""Fetch the pack when the cached one is stale, verify it, store it, materialise it."""

from __future__ import annotations

import asyncio
import functools
import logging
import queue
import threading
from collections.abc import Callable
from concurrent.futures import Future
from datetime import datetime, timezone
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from igni_core.core.activity import background
from igni_core.core.config.group_policy.answers import (
    PackAnswer,
    PackFetcher,
    SignedAbsence,
    UnchangedPack,
)
from igni_core.core.config.group_policy.cache import GroupPolicyCache
from igni_core.core.config.group_policy.meta import PackMeta
from igni_core.core.config.group_policy.pack import GroupPolicyPack
from igni_core.core.config.group_policy.verifier import PackVerifier

logger = logging.getLogger(__name__)


class RefreshStatus(StrEnum):
    fresh = "fresh"
    no_token = "no_token"  # noqa: S105 — a status name, not a credential
    fetch_failed = "fetch_failed"
    #: igni server confirmed the cached pack is current (a 304).
    unchanged = "unchanged"
    #: The fetcher could not tell; the cache is kept.
    no_answer = "no_answer"
    unverifiable_absence = "unverifiable_absence"
    rejected = "rejected"
    materialize_failed = "materialize_failed"
    #: igni server signed "no pack for this person"; the cache was cleared.
    withdrawn = "withdrawn"
    applied = "applied"


class RefreshResult(BaseModel):
    """What one refresh did."""

    model_config = ConfigDict(frozen=True)

    status: RefreshStatus
    reason: str = ""

    @property
    def ok(self) -> bool:
        """Whether a new pack (or its signed withdrawal) was written."""
        return self.status in {RefreshStatus.applied, RefreshStatus.withdrawn}


#: A pack write and the future its caller awaits.
_Job = tuple[Callable[[], RefreshResult], Future[RefreshResult]]


class _DiskWorker:
    """One daemon thread that writes packs to disk, one at a time, in the order handed over.

    A daemon, so it never keeps igni running: a write cut off by exit leaves
    the clone in the installer's temporary directory, never a half plugin.
    """

    def __init__(self) -> None:
        self._jobs: queue.SimpleQueue[_Job] = queue.SimpleQueue()
        self._start = threading.Lock()
        self._thread: threading.Thread | None = None

    def submit(self, work: Callable[[], RefreshResult]) -> Future[RefreshResult]:
        """Queue ``work``; it runs after everything queued before it, even if its caller stops waiting."""
        done: Future[RefreshResult] = Future()
        self._jobs.put((work, done))
        with self._start:
            if self._thread is None:
                self._thread = background.thread(self._run, name="group-pack")
        return done

    def _run(self) -> None:
        while True:
            work, done = self._jobs.get()
            # False when the caller stopped waiting: the write still runs, so the
            # last pack stored is the one on disk, but nobody is told.
            waited_for = done.set_running_or_notify_cancel()
            try:
                result = work()
            except BaseException as exc:  # noqa: BLE001 — the worker outlives every write
                if waited_for:
                    done.set_exception(exc)
                else:
                    logger.warning("group-policy: a pack write nobody waited for failed: %s", exc)
                continue
            if waited_for:
                done.set_result(result)


_DISK_WORKER = _DiskWorker()


class PackRefresher:
    """Refreshes one cache through a :class:`PackVerifier`.

    Production always passes a verifier. Without one — tests of the
    file-shaped kinds, which predate signing — a pack's files are
    materialised but no signed pack is stored, so its ``settings`` never apply.
    """

    def __init__(
        self,
        cache: GroupPolicyCache,
        verifier: PackVerifier | None = None,
        *,
        on_stored: Callable[[], None] | None = None,
    ) -> None:
        self._cache = cache
        self._verifier = verifier
        #: Told once a verified pack is stored, before its plugins are installed.
        self._on_stored = on_stored

    async def refresh_if_stale(
        self, token: str, fetcher: PackFetcher, *, force: bool = False
    ) -> RefreshResult:
        """Refresh the on-disk pack if the cached one is missing or stale.

        ``force`` skips the age check and asks anyway. It does **not** skip
        the ETag: an unchanged pack still comes back as :class:`UnchangedPack`,
        so forcing costs a conditional request rather than a download. Used at
        the start of a session, where a developer should pick up an admin's
        change immediately.
        """
        if not token:
            return RefreshResult(status=RefreshStatus.no_token)
        if not force and not self._cache.meta.is_stale():
            return RefreshResult(status=RefreshStatus.fresh)
        try:
            answer = await fetcher(token, self._etag_to_send())
        except Exception as exc:  # noqa: BLE001 — a fetcher is caller-supplied I/O; failing is its fetch_failed outcome
            # Warning (not debug) so portal outages are visible in the
            # standard log without flipping a flag.
            logger.warning("group-policy fetch failed: %s", exc)
            return RefreshResult(status=RefreshStatus.fetch_failed, reason=str(exc))
        return await self._apply(answer)

    def _etag_to_send(self) -> str | None:
        """The tag of the pack held — unless a 304 would confirm something not whole.

        With no signed pack on disk there is nothing for a 304 to confirm, and
        a 304 would also confirm a pack whose plugin was removed from disk; in
        both cases the full pack is what is needed.
        """
        if self._verifier is not None and (
            not self._cache.signed.signed_text()
            or self._cache.plugins.lacks_any(self._cache.signed.unverified_plugin_sources())
        ):
            return None
        return self._cache.meta.stored_etag()

    async def _apply(self, answer: PackAnswer) -> RefreshResult:
        if isinstance(answer, UnchangedPack):
            # Nothing to write, but the pack on disk is confirmed current — so
            # stamp it, or every poll would find it stale and ask again.
            self._cache.meta.touch()
            return RefreshResult(status=RefreshStatus.unchanged)
        if answer is None:
            return RefreshResult(status=RefreshStatus.no_answer)
        if self._verifier is None:
            if isinstance(answer, SignedAbsence):
                return RefreshResult(status=RefreshStatus.unverifiable_absence)
            return await self._on_disk_worker(functools.partial(self._materialize, answer))

        verification = await self._verifier(answer)
        if verification.accepted is None:
            logger.warning(
                "group-policy: the pack igni server sent was refused (%s); "
                "nothing from it has been applied",
                verification.reason,
            )
            return RefreshResult(status=RefreshStatus.rejected, reason=verification.reason)
        accepted = verification.accepted
        # Stored first: the settings it carries are what the next start
        # enforces, and they must not wait on a plugin clone below.
        self._cache.signed.store(accepted)
        if self._on_stored is not None:
            self._on_stored()
        if accepted.pack is None:
            return await self._on_disk_worker(functools.partial(self._withdraw, answer.etag))
        return await self._on_disk_worker(functools.partial(self._materialize, accepted.pack))

    @staticmethod
    async def _on_disk_worker(work: Callable[[], RefreshResult]) -> RefreshResult:
        """Run ``work`` on the pack's disk worker: a plugin clone must not hold the event loop."""
        return await asyncio.wrap_future(_DISK_WORKER.submit(work))

    def _withdraw(self, etag: str | None) -> RefreshResult:
        self._cache.clear_derived()
        self._cache.meta.save(PackMeta.absence(etag, datetime.now(timezone.utc)))
        logger.info("group-policy: igni server says there is no pack; cache cleared")
        return RefreshResult(status=RefreshStatus.withdrawn)

    def _materialize(self, pack: GroupPolicyPack) -> RefreshResult:
        try:
            self._cache.materialize(pack)
        except (OSError, ValueError) as exc:
            logger.warning("group-policy materialize failed: %s", exc)
            return RefreshResult(status=RefreshStatus.materialize_failed, reason=str(exc))
        return RefreshResult(status=RefreshStatus.applied)
