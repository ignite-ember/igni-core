"""Which approvals policy holds where a tool call is decided: the VM's, or a run's."""

from __future__ import annotations

import hashlib
import logging
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, ClassVar

import rfc8785

from igni_core.core.config.permission_eval.mode_policy import MODE_RANK
from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.mode_limits import ModeLimits
from igni_core.core.sandbox_approvals.run_mode import RunPermissionMode
from igni_core.core.sandbox_approvals.schemas import (
    DEFAULT_GUARD_WAIT_SECONDS,
    ApprovalsPolicy,
    RunApprovals,
)

if TYPE_CHECKING:
    from igni_core.core.config.permission_eval.mode_policy import ModePolicy
    from igni_core.core.config.schemas.permissions import PermissionsConfig
    from igni_core.core.sandbox_approvals.live_session import LiveSessionPolicy

logger = logging.getLogger(__name__)

_RUN: ContextVar[RunApprovals | None] = ContextVar("igni_run_approvals", default=None)


class ApprovalsInEffect:
    """The VM's policy and the organisation's limits, as the latest read of its tiers published them, and a run's.

    Every decision reads them here, when it is made; nothing published means ask.
    A run's policy is held in a context variable around the run's agent calls.
    The sessions running in this process are told of every publish, so a pack
    that lands after one of them started reaches it.
    """

    _vm: ClassVar[ApprovalsPolicy | None] = None
    #: The ETag the group pack the VM's policy was read from came with.
    _etag: ClassVar[str | None] = None
    #: The live sessions' permission blocks; a session nobody holds any more is dropped.
    _live: ClassVar[weakref.WeakSet[LiveSessionPolicy]] = weakref.WeakSet()

    @classmethod
    def publish(
        cls, vm: ApprovalsPolicy | None, limits: ModePolicy | None, etag: str | None = None
    ) -> None:
        """Put in effect what the organisation's tiers say now: the VM's policy and the mode limits.

        ``etag`` is the ETag of the group pack they were read from, when it
        came with one.
        """
        cls._vm = vm
        cls._etag = etag or None
        ModeLimits.set(limits)
        for live in list(cls._live):
            try:
                live.apply(vm, limits)
            except Exception as exc:  # noqa: BLE001 — a session that could not be moved still has a policy
                logger.warning("a live session could not take the policy in effect: %s", exc)

    @classmethod
    def watch(cls, live: LiveSessionPolicy) -> None:
        """Keep ``live`` in step with the policy in effect from now on."""
        cls._live.add(live)

    @classmethod
    def unwatch(cls, live: LiveSessionPolicy) -> None:
        """Stop moving ``live``: its session was shut down."""
        cls._live.discard(live)

    @classmethod
    def vm(cls) -> ApprovalsPolicy | None:
        """The VM's policy; ``None`` without one."""
        return cls._vm

    @classmethod
    def pack_etag(cls) -> str | None:
        """The ETag of the group pack the policy in effect was read from; ``None`` without one."""
        return cls._etag

    @classmethod
    def policy_etag(cls) -> str | None:
        """What names the policy in effect, for an ask raised now to say which it was raised under.

        The group pack's ETag, when the pack came with one. igni server sends
        one with every pack, but a pack can be without it (a server that sent
        none, an older cache); then it is the SHA-256 hex of the pack's
        ``approvals`` section as RFC 8785 canonical JSON — the section as igni
        read it, defaults included — so two asks raised under the same policy
        still name it alike. ``None`` with neither: no pack, or a pack without
        an ``approvals`` section and without an ETag.
        """
        if cls._etag:
            return cls._etag
        if cls._vm is None:
            return None
        section = rfc8785.dumps(cls._vm.model_dump(mode="json"))
        return hashlib.sha256(section).hexdigest()

    @classmethod
    def limits(cls) -> ModePolicy | None:
        """The organisation's mode limits; ``None`` before any were read."""
        return ModeLimits.current()

    @staticmethod
    def start(
        perms: PermissionsConfig,
        vm: ApprovalsPolicy | None,
        limits: ModePolicy | None,
        chosen: PermissionMode | None = None,
    ) -> None:
        """Set the session's mode: the stricter of ``chosen`` and the VM's policy, within ``limits``.

        Without a choice it is the VM's policy's mode, or the configured one.
        """
        if limits is not None:
            perms.set_mode_policy(limits)
        mode = perms.configured_mode
        if vm is not None and vm.mode.is_unattended:
            # The VM's approvals policy is its sessions' mode; the group's limits still clamp it.
            mode = vm.mode.permission_mode
            if chosen is not None and MODE_RANK[chosen] <= MODE_RANK[mode]:
                mode = chosen
        elif chosen is not None:
            mode = chosen
        if limits is not None:
            clamped = limits.clamp(mode) if mode is chosen else limits.clamp_start(mode)
        elif mode is PermissionMode.UNCHECKED and mode is not chosen:
            # Unchecked is never a starting mode, policy or none.
            clamped = PermissionMode.DEFAULT
        else:
            clamped = mode
        if clamped is not mode:
            logger.warning(
                "Starting permission mode %s is not allowed by your organisation's "
                "policy; starting in %s instead.",
                mode.value,
                clamped.value,
            )
        perms.mode = clamped

    @classmethod
    def start_in_effect(cls, perms: PermissionsConfig) -> None:
        """Set the mode a session starts in from the policy and limits in effect now."""
        cls.start(perms, cls._vm, ModeLimits.current())

    @classmethod
    def run(cls) -> RunApprovals | None:
        """The policy of the workflow run whose call is being decided, if any."""
        return _RUN.get()

    @classmethod
    @contextmanager
    def for_run(cls, run: RunApprovals | None) -> Iterator[None]:
        """Decide the calls made inside in ``run``'s policy; nothing changes for ``None``.

        A run's policy is held to the VM's as it is now: a policy tightened
        since the run was granted takes the run's calls with it, and they
        are decided as the session's are, in the mode the VM's policy set.
        """
        if run is not None and run.mode.is_looser_than(cls.ceiling()):
            logger.warning(
                "workflow run %s was granted %s, which this VM's approvals policy (%s) "
                "no longer allows; its calls are decided by the VM's policy",
                run.run_id,
                run.mode.value,
                cls.ceiling().value,
            )
            run = None
        if run is None:
            yield
            return
        token = _RUN.set(run)
        mode_token = RunPermissionMode.enter(run.mode.permission_mode)
        try:
            yield
        finally:
            RunPermissionMode.leave(mode_token)
            _RUN.reset(token)

    @classmethod
    def unattended_wait(cls) -> tuple[bool, float | None]:
        """Whether a question waits bounded here, and for how many seconds.

        ``(False, None)`` outside an unattended policy: a person's
        approvals wait for them, until the ask's own ``expires_at``
        (CORE-7). Inside one, ``(True, seconds)``, or ``(False, None)``
        when the policy waits for ever.
        """
        run = _RUN.get()
        if run is not None and run.mode.is_unattended:
            wait = run.guard_wait_seconds
        elif run is None and cls._vm is not None and cls._vm.mode.is_unattended:
            wait = cls._vm.guard_wait_seconds
        else:
            return False, None
        return (wait is not None), wait

    @classmethod
    def attribution(cls, mode: str | None) -> str | None:
        """The policy that decided a call made in ``mode``, for the audit; ``None`` for a person's."""
        run = _RUN.get()
        if run is not None:
            return run.label if run.mode.permission_mode.value == mode else None
        vm = cls._vm
        if vm is None or not vm.mode.is_unattended:
            return None
        return vm.label if vm.mode.permission_mode.value == mode else None

    @classmethod
    def ceiling(cls) -> ApprovalsMode:
        """The loosest policy a run may ask for here: the VM's, or ask without one."""
        return cls._vm.mode if cls._vm is not None else ApprovalsMode.ASK

    @classmethod
    def run_refusal(cls, wanted: ApprovalsMode) -> str | None:
        """Why a run may not be in ``wanted`` here, or ``None`` when it may."""
        ceiling = cls.ceiling()
        if wanted.is_looser_than(ceiling):
            return (
                f"approvals={wanted.value!r} is looser than this VM's approvals policy "
                f"({ceiling.value!r}); a run can be at most as permissive as its VM"
            )
        limits = ModeLimits.current()
        if limits is not None:
            refusal = limits.refusal(wanted.permission_mode)
            if refusal is not None:
                return refusal.removeprefix("Error: ")
        return None

    @classmethod
    def grant(cls, wanted: ApprovalsMode, run_id: str) -> RunApprovals:
        """A run's policy, waiting as long as the VM's policy says."""
        vm = cls._vm
        wait = vm.guard_wait_seconds if vm is not None else DEFAULT_GUARD_WAIT_SECONDS
        return RunApprovals(mode=wanted, run_id=run_id, guard_wait_seconds=wait)


__all__ = ["ApprovalsInEffect"]
