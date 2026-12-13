"""The base every Agno stream handler shares.

Owns everything :class:`~igni_core.core.tools.orchestrate_agent_stream.SubAgentStreamHandler`
and :class:`~igni_core.core.tools.orchestrate_team_stream.TeamStreamHandler`
have in common:

* the outer ``while stream is not None`` loop that handles
  pause/resume follow-up streams;
* ``run_id`` / ``session_id`` latching and the cancellation-registry
  register/discard around the loop;
* the read-back of the run's final answer, and the ``agent_completed``
  the frontend needs to stop a card spinning;
* one-line ``_emit`` / ``_log_line`` helpers so subclasses read
  clean.

The collaborators arrive as one :class:`StreamContext` and the run's
memory as one :class:`StreamState`, so the base asks for what it
needs rather than probing for it: ``state.current_run_id`` is a
field, not a ``getattr(state, "current_run_id", None)`` that answers
``None`` for a state that simply forgot.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Generic, TypeVar

from igni_core.core.hitl.models import PushedQuestion
from igni_core.core.tools.orchestrate_events import AgentCompletedEvent, OrchestrateEvent
from igni_core.core.tools.orchestrate_stream_context import StreamContext
from igni_core.core.tools.orchestrate_stream_finalize import PAUSED_STATUSES, RunFinalizer
from igni_core.core.tools.orchestrate_stream_state import StreamState
from igni_core.core.tools.orchestrate_symbols import NO_BRIDGE

_stream_log = logging.getLogger("igni_core.llm_calls")

_TState = TypeVar("_TState", bound=StreamState)


def active_requirements(event: Any) -> list[Any]:
    """The requirements a paused run is still waiting on.

    Agno derives this from the run's requirements, each of which knows
    whether it has been resolved. A requirement that cannot answer
    leaves the run with nothing to wait for, and the run carries on
    without a bridge.
    """
    try:
        return list(event.active_requirements)
    except AttributeError:
        return []


async def wait_answered(coordinator: Any, req_ids: list[str]) -> bool:
    """Wait for every question in ``req_ids``; ``False`` when nobody answered within the bound."""
    bounded = getattr(coordinator, "wait_answered", None)
    if bounded is not None:
        return bool(await bounded(req_ids))
    for req_id in req_ids:
        await coordinator.wait_resolved(req_id)
    return True


def handler_name(table: Mapping[type, str], event: object) -> str | None:
    """The name of the handler that answers ``event``, if any.

    ``table`` maps an Agno event class to a method name on the
    handler. The lookup walks the event's method resolution order, so
    a class that derives from a handled event is answered by its
    parent's handler rather than falling through.

    The walk is why no table may key on a shared base class: Agno's
    agent events and team events both descend from
    ``BaseRunOutputEvent``, and a key on it would make a team's
    coordinator look like a worker.
    """
    cls = getattr(event, "__class__", type(event))
    for klass in getattr(cls, "__mro__", (cls,)):
        name = table.get(klass)
        if name is not None:
            return name
    return None


class BaseStreamHandler(Generic[_TState]):
    """Abstract driver for one Agno agent-or-team stream.

    Subclasses supply the state model and the per-event handling
    (``_handle`` returns a follow-up async iterator on pause+resume,
    else ``None``). Everything else — the outer loop, the
    cancellation registry hook-up, the final read, the emit helper —
    lives here so the two concrete subclasses stay focused on event
    dispatch.
    """

    def __init__(self, context: StreamContext, state: _TState) -> None:
        self._context = context
        self.state = state

    # ── Subclass hooks ─────────────────────────────────────────────

    async def _handle(self, event: Any) -> Any:
        """Dispatch one Agno event. Returns a follow-up async
        iterator when a resume was requested (pause+continue),
        else ``None``.

        Concrete subclasses override.
        """
        raise NotImplementedError

    async def _shape_final(self, final: str) -> str:
        """Post-loop transformation of the raw final answer string.

        Default: return unchanged. The sub-agent handler overrides so
        a visualizer returns a short summary line instead of the raw
        spec JSON — and so it can wait, briefly, for the client's
        verdict on the card before it says what the card shows.
        """
        return final

    async def _settle_after_stream(self) -> None:
        """Work done once the stream has ended, before the answer is read. Default: none."""

    def _agent_completed_path(self) -> str:
        """The ``agent_path`` field on the ``agent_completed`` event.

        Subclasses override for teams — the sub-agent path here isn't
        correct for the team's own finalization emit.
        """
        path = self._context.agent_path
        return path[0] if path else "root"

    # ── Public entry point ─────────────────────────────────────────

    async def run(self) -> tuple[str, list[str]]:
        """Drive the stream to completion. Returns ``(response, log)``
        — the sub-agent's final text and the activity log the parent
        agent recaps.
        """
        registry = self._context.sinks.subagent_registry
        coordinator = self._context.sinks.hitl_coordinator
        try:
            stream = self._first_stream()
            while stream is not None:
                next_stream = None
                async for event in stream:
                    if next_stream is not None:
                        # Let the paused run's stream end on its own.
                        # Breaking out left Agno to close it later as a
                        # cancelled run — which clears the pause on the
                        # very run object the continuation reads, so the
                        # agent asked for the same approval again.
                        continue
                    follow_up = await self._handle(event)
                    if follow_up is not None:
                        next_stream = follow_up
                stream = next_stream
        finally:
            run_id = self.state.current_run_id
            if run_id:
                registry.discard(run_id)
                # Whatever waited above this run has its answer now (or
                # never will): nothing hangs from it any more.
                if coordinator is not None:
                    await coordinator.forget_spawn(run_id)

        self._ensure_agent_completed_emitted()
        await self._settle_after_stream()
        read = await self._finalizer().read()
        if read.unfinished and not self.state.unfinished:
            self.state.unfinished = self._unfinished_reason(read.status)
        if self.state.unfinished:
            # Agno's stand-in text for a paused or cancelled run is not an
            # answer: the parent is told the run did not finish instead.
            return "", self.state.log
        # A continued run's stored copy holds only what it wrote after the pause.
        streamed = RunFinalizer.clean_final(self.state.streamed_answer)
        return await self._shape_final(streamed or read.content or ""), self.state.log

    def _unfinished_reason(self, status: str | None) -> str:
        """Why a run the store holds as cancelled or paused did not finish."""
        if status in PAUSED_STATUSES:
            return NO_BRIDGE
        # Agno's own words for a cancelled run (``_normalize_cancellation_reason``).
        return f"Run {self.state.current_run_id} was cancelled"

    def _first_stream(self) -> Any:
        """The stream the run starts with: a fresh run of the task."""
        return self._context.runnable.arun(self._context.task, stream=True)

    # ── Shared helpers ─────────────────────────────────────────────

    @staticmethod
    async def _push_pause(
        coordinator: Any,
        questions: list[PushedQuestion],
        *,
        run_id: str,
        session_id: str,
        req_ids: list[str],
    ) -> None:
        """Push one pause's questions as one request; their ids land in ``req_ids``.

        A bridge without the batch push (a test double) gets them one by one.
        """
        push_all = getattr(coordinator, "push_requirements", None)
        if push_all is not None:
            req_ids.extend(await push_all(questions, run_id=run_id, session_id=session_id))
            return
        for question in questions:
            req_ids.append(
                await coordinator.push_requirement(
                    question.requirement,
                    run_id=run_id,
                    agent_path=question.agent_path,
                    session_id=session_id,
                )
            )

    def _log_line(self, line: str) -> None:
        """Append one line to the parent-recap activity log. Not
        FE-facing — the FE gets structured events via ``_emit``."""
        self.state.log.append(line)

    def _emit(self, event: OrchestrateEvent) -> None:
        """Deliver one structured event to the progress callback.

        The event travels as the model it is — the frontend's wire
        shape is produced once, at the push boundary. The card id is
        stamped here so every event of one run lands on the same card
        across interleaved info items, a page refresh, and concurrent
        spawns.
        """
        sinks = self._context.sinks
        if sinks.on_progress is None and sinks.card_recorder is None:
            return
        card_id = self._context.card_id
        if card_id:
            event.card_id = card_id
        for callback in (sinks.on_progress, sinks.card_recorder):
            if callback is None:
                continue
            try:
                callback(event)
            except Exception as exc:
                _stream_log.warning("progress callback failed: %s", exc)

    def _latch_run_ids(self, event: object) -> None:
        """Latch the run ids off the event, and register the run with
        the cancellation registry when a fresh one lands."""
        if self.state.latch_ids(event):
            run_id = self.state.current_run_id
            if run_id:
                # ``BackendServer.cancel_run`` iterates the registry
                # to reach every in-flight sub-agent. Without this
                # add, a stuck specialist ignores the top-level ESC.
                self._context.sinks.subagent_registry.register(run_id)

    def _ensure_agent_completed_emitted(self) -> None:
        """Say the run is done, when nothing else has.

        Agno's specialist ``arun`` doesn't yield ``RunCompletedEvent``
        unless ``stream_events=True`` — which is deliberately kept off
        so the wire carries no lifecycle noise. The frontend stops the
        sub-agent's card on ``agent_completed``, so a stream that ends
        without one says it here.

        A team does not: each of its members reports its own
        completion, and a blanket team completion would say the whole
        team finished when one member did. The state says which kind
        of stream this is.
        """
        if not self.state.emits_agent_completed:
            return
        if self.state.agent_completed_emitted:
            return
        self._emit(AgentCompletedEvent(agent_path=self._agent_completed_path()))
        self.state.agent_completed_emitted = True

    def _finalizer(self) -> RunFinalizer:
        """The reader that fetches the run's final answer back."""
        return RunFinalizer(self._context.runnable, self.state, self._context.agent_path)


__all__ = ["BaseStreamHandler", "active_requirements", "handler_name", "wait_answered"]
