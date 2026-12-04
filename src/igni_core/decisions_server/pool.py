"""Several Laya models in one decisions service, each with its own gate.

One model answers one call at a time; ``--workers N`` keeps ``N``
independent copies, so ``N`` calls run at once. Each copy costs its own
memory (~1.7 GB per loaded checkpoint), and each orders its own callers,
approvals first. A call goes to the copy with the fewest callers holding
or waiting for it, so an approval is never queued behind a busy copy
while another stands idle. The copies share one multilingual download.
"""

from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Iterator

from igni_core.core.decisions.laya_wire import LayaQuestions, LayaResult
from igni_core.core.decisions.schemas import DecisionRequest, Priority
from igni_core.decisions_server.model import BUNDLE_REPO, LayaModel
from igni_core.decisions_server.multilingual import MultilingualCheckpoint


class LayaPool:
    """``workers`` Laya models behind one :class:`~igni_core.decisions_server.app.DecisionModel`."""

    def __init__(self, workers: int = 1, *, approvals_only: bool = False) -> None:
        if workers < 1:
            raise ValueError("the decisions service needs at least one worker")
        shared = MultilingualCheckpoint(BUNDLE_REPO)
        threads = max(1, (os.cpu_count() or 1) // workers) if workers > 1 else None
        self.workers = [
            LayaModel(approvals_only=approvals_only, multilingual=shared, threads=threads)
            for _ in range(workers)
        ]
        self._lock = threading.Lock()
        self._assigned = [0] * workers

    @property
    def loaded(self) -> bool:
        return any(worker.loaded for worker in self.workers)

    def predict(
        self, state: dict[str, str], questions: LayaQuestions, model: str, priority: Priority
    ) -> LayaResult:
        """Laya's answer from one checkpoint, on the least busy worker."""
        with self._worker() as worker:
            return worker.predict(state, questions, model, priority)

    def decide(self, request: DecisionRequest) -> list[LayaResult]:
        """Laya's answer per context, on the least busy worker."""
        with self._worker() as worker:
            return worker.decide(request)

    def prefetch(self) -> None:
        """Fetch the checkpoints once; every worker reads the same cache."""
        self.workers[0].prefetch()

    @contextlib.contextmanager
    def _worker(self) -> Iterator[LayaModel]:
        with self._lock:
            index = min(range(len(self.workers)), key=self._assigned.__getitem__)
            self._assigned[index] += 1
        try:
            yield self.workers[index]
        finally:
            with self._lock:
                self._assigned[index] -= 1


__all__ = ["LayaPool"]
