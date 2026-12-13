"""How long a question for a person waits for an answer."""

from __future__ import annotations

from typing import ClassVar

from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect


class QuestionWait:
    """Nothing in an unattended session waits on a person who is not connected; otherwise as the policy says."""

    #: The modes in which nobody is expected to answer.
    UNATTENDED_MODES: ClassVar[frozenset[PermissionMode]] = frozenset(
        {PermissionMode.BYPASS_PERMISSIONS, PermissionMode.DONT_ASK, PermissionMode.UNCHECKED}
    )

    @classmethod
    def seconds(cls, mode: PermissionMode | None, *, attended: bool) -> float | None:
        """Seconds a question waits for an answer: ``0`` is none at all, ``None`` until it is answered."""
        if not attended and (mode in cls.UNATTENDED_MODES or cls._unattended_policy()):
            return 0.0
        bounded, wait = ApprovalsInEffect.unattended_wait()
        return wait if bounded else None

    @staticmethod
    def _unattended_policy() -> bool:
        """The approvals policy deciding here (the run's, else the VM's) approves or refuses without a client."""
        run = ApprovalsInEffect.run()
        if run is not None:
            return run.mode.is_unattended
        vm = ApprovalsInEffect.vm()
        return vm is not None and vm.mode.is_unattended


__all__ = ["QuestionWait"]
