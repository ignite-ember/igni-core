"""A person's scheduled runs wait while their VM needs a sign-in, instead of failing.

``docs/CLOUD.md`` §9. A scheduled run calls the model with the VM's
token. Without a credential — before the first sign-in, or after a
revocation — it could only fail with "needs sign-in", so the scheduler
holds what is due (:class:`~igni_core.core.scheduler.signals.SchedulerSignals`)
from the moment igni binds to a person until their credential is ready,
and releases it then: what waited runs once, as a catch-up. An app's or
a space's VM is never held here (nobody signs it in).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import ClassVar

from igni_cloud.guest.credential import CredentialState
from igni_cloud.producer import ProducerRef, UnknownProducer
from igni_core.core.scheduler.signals import SchedulerSignals


class ScheduledRunHold:
    """Holds and releases a person's due runs by the credential's state; relays what the scheduler says."""

    REASON: ClassVar[str] = "the VM waits for its person to sign in again"

    def __init__(self, signals: SchedulerSignals | None = None) -> None:
        self._signals = signals if signals is not None else SchedulerSignals.shared()
        self._reported: Callable[[], None] | None = None
        self._ran: Callable[[bool], None] | None = None

    @classmethod
    def for_person(cls, producer: str, *, owner: str | None = None) -> bool:
        """Whether ``producer`` is signed in by somebody: a person or their further space, not an app or its space."""
        try:
            return not ProducerRef.parse(producer, owner=owner).unattended
        except UnknownProducer:
            return False

    def hold(self) -> None:
        self._signals.hold(self.REASON)

    def release(self) -> None:
        self._signals.release()

    def follow(self, state: CredentialState) -> None:
        """Held while a sign-in is needed; released once the credential is ready."""
        if state is CredentialState.NEEDS_SIGN_IN:
            self.hold()
        elif state is CredentialState.READY:
            self.release()

    @property
    def pending(self) -> bool:
        """Whether any scheduled task is pending in this VM."""
        return self._signals.pending

    @property
    def waiting(self) -> int:
        """How many due runs wait for the sign-in."""
        return self._signals.waiting if self._signals.held else 0

    def listen(self, *, reported: Callable[[], None], ran: Callable[[bool], None]) -> None:
        """Be told when what is pending changes, and how each run ends."""
        self.close()
        self._reported, self._ran = reported, ran
        self._signals.on_report(reported)
        self._signals.on_ran(ran)

    def close(self) -> None:
        if self._reported is not None:
            self._signals.off_report(self._reported)
        if self._ran is not None:
            self._signals.off_ran(self._ran)
        self._reported = self._ran = None


__all__ = ["ScheduledRunHold"]
