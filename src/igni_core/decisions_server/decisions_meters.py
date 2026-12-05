"""The decisions service's metrics: how long calls take, where the time goes, and how many."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import ClassVar

from opentelemetry.metrics import CallbackOptions, Meter, Observation
from opentelemetry.util.types import AttributeValue

from igni_core.decisions_server.call_facts import CallFacts
from igni_core.decisions_server.call_timing import CallTiming


class DecisionsMeters:
    """One instrument per question an operator asks of the service."""

    BUCKETS: ClassVar[list[float]] = [
        0.01,
        0.025,
        0.05,
        0.1,
        0.25,
        0.5,
        1.0,
        2.5,
        5.0,
        10.0,
        30.0,
        60.0,
    ]
    #: Shorter loads are a warm model, not a load worth a point.
    LOAD_FLOOR_S: ClassVar[float] = 0.05

    def __init__(self, meter: Meter, loaded: Callable[[], bool]) -> None:
        self._duration = meter.create_histogram(
            "igni.decisions.duration",
            unit="s",
            description="Time to answer a call, by route, checkpoint and outcome.",
            explicit_bucket_boundaries_advisory=self.BUCKETS,
        )
        self._queue = meter.create_histogram(
            "igni.decisions.queue.duration",
            unit="s",
            description="Time a call waited for the model, behind others; approvals go first.",
            explicit_bucket_boundaries_advisory=self.BUCKETS,
        )
        self._inference = meter.create_histogram(
            "igni.decisions.inference.duration",
            unit="s",
            description="Time the model spent answering a call.",
            explicit_bucket_boundaries_advisory=self.BUCKETS,
        )
        self._load = meter.create_histogram(
            "igni.decisions.model.load.duration",
            unit="s",
            description="Time a call waited for the model to load: the first call after a start.",
            explicit_bucket_boundaries_advisory=self.BUCKETS,
        )
        self._questions = meter.create_counter(
            "igni.decisions.questions",
            unit="{question}",
            description="Questions asked of the model.",
        )
        self.active = meter.create_up_down_counter(
            "igni.decisions.active",
            unit="{call}",
            description="Calls being answered or waiting now.",
        )
        meter.create_observable_gauge(
            "igni.decisions.model.loaded",
            callbacks=[self._loaded(loaded)],
            unit="1",
            description="1 once the model is loaded.",
        )

    def record(
        self,
        attributes: dict[str, AttributeValue],
        facts: CallFacts,
        timing: CallTiming,
        seconds: float,
    ) -> None:
        self._duration.record(seconds, attributes)
        if facts.questions:
            self._queue.record(timing.queued_s, attributes)
            self._inference.record(timing.inference_s, attributes)
            self._questions.add(facts.questions * max(facts.contexts, 1), attributes)
        if timing.loading_s >= self.LOAD_FLOOR_S:
            self._load.record(timing.loading_s, attributes)

    @staticmethod
    def _loaded(loaded: Callable[[], bool]) -> Callable[[CallbackOptions], Iterable[Observation]]:
        def observe(_options: CallbackOptions) -> Iterable[Observation]:
            return [Observation(1 if loaded() else 0)]

        return observe


__all__ = ["DecisionsMeters"]
