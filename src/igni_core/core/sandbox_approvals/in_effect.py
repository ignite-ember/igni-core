"""Which approvals policy holds where a tool call is decided: the VM's, or a run's."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, ClassVar

from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.run_mode import RunPermissionMode
from igni_core.core.sandbox_approvals.schemas import (
    DEFAULT_GUARD_WAIT_SECONDS,
    ApprovalsPolicy,
    RunApprovals,
)

if TYPE_CHECKING:
    from igni_core.core.config.permission_eval.mode_policy import ModePolicy

_RUN: ContextVar[RunApprovals | None] = ContextVar("igni_run_approvals", default=None)


class ApprovalsInEffect:
    """The VM's policy (from its signed pack) and the running workflow run's, if any.

    A run's policy is held in a context variable around the run's agent
    calls, so the calls a run makes, and only those, are decided in it.
    """

    _vm: ClassVar[ApprovalsPolicy | None] = None

    @classmethod
    def set_vm(cls, policy: ApprovalsPolicy | None) -> None:
        """Record the VM's policy, read from the pack on every settings load."""
        cls._vm = policy

    @classmethod
    def vm(cls) -> ApprovalsPolicy | None:
        """The VM's policy; ``None`` without one."""
        return cls._vm

    @classmethod
    def run(cls) -> RunApprovals | None:
        """The policy of the workflow run whose call is being decided, if any."""
        return _RUN.get()

    @classmethod
    @contextmanager
    def for_run(cls, run: RunApprovals | None) -> Iterator[None]:
        """Decide the calls made inside in ``run``'s policy; nothing changes for ``None``."""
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
        approvals do not expire. Inside one, ``(True, seconds)``, or
        ``(False, None)`` when the policy waits for ever.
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
    def run_refusal(cls, wanted: ApprovalsMode, mode_policy: ModePolicy | None) -> str | None:
        """Why a run may not be in ``wanted`` here, or ``None`` when it may."""
        ceiling = cls.ceiling()
        if wanted.is_looser_than(ceiling):
            return (
                f"approvals={wanted.value!r} is looser than this VM's approvals policy "
                f"({ceiling.value!r}); a run can be at most as permissive as its VM"
            )
        if mode_policy is not None:
            refusal = mode_policy.refusal(wanted.permission_mode)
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
