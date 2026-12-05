"""One call to the decisions service, as the telemetry sees it; this one records nothing."""

from __future__ import annotations

from types import TracebackType

from igni_core.decisions_server.call_facts import CallFacts
from igni_core.decisions_server.call_timing import CallTiming


class CallRecord:
    """Times the call; :class:`~igni_core.decisions_server.traced_call.TracedCall` also exports it."""

    def __init__(self) -> None:
        self.timing = CallTiming()
        self.facts = CallFacts()
        self.status = 0

    def __enter__(self) -> CallRecord:
        self.timing = CallTiming.start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    def asked(self, facts: CallFacts) -> None:
        self.facts = facts

    def answered(
        self, status: int, *, truncated: bool = False, checkpoints: list[str] | None = None
    ) -> None:
        self.status = status
        update: dict[str, object] = {"truncated": truncated}
        if checkpoints:
            update["checkpoints"] = checkpoints
        self.facts = self.facts.model_copy(update=update)


__all__ = ["CallRecord"]
