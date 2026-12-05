"""A sub-agent's paused run, continued instead of started.

Used after a restart (``backend/cold_spawn_resume.py``) for two kinds of
paused run: one Agno stored, paused for approvals the person has now
answered (continued by ``run_id``), and one rebuilt from a call that
was waiting on another agent (continued from ``run_response`` with that
agent's answer as the call's result).

Everything after the first stream — another pause, the final answer —
is the parent's, so a continued run streams its progress and can be
paused again like a live one.
"""

from __future__ import annotations

from typing import Any

from igni_core.core.tools.orchestrate_agent_stream import SubAgentStreamHandler
from igni_core.core.tools.orchestrate_stream_context import ResumeSpec, StreamContext
from igni_core.core.tools.orchestrate_stream_finalize import RunFinalizer


class ResumedSubAgentStreamHandler(SubAgentStreamHandler):
    """A specialist's paused run, picked up where it stopped."""

    def __init__(self, context: StreamContext, resume: ResumeSpec) -> None:
        super().__init__(context)
        self._resume = resume
        # The run id latches from the continued run's events, which
        # registers it for cancellation like any other.
        self.state.current_session_id = resume.session_id

    async def run(self) -> tuple[str, list[str]]:
        """Drive the continued run; its answer opens with what it wrote before the pause."""
        await self._recall_written()
        return await super().run()

    async def written(self) -> str:
        """What the run wrote before its pause, as its answer opens with it."""
        await self._recall_written()
        return RunFinalizer.clean_final(self.state.streamed_answer)

    async def _recall_written(self) -> None:
        run = self._resume.run_response
        if run is None:
            run = await self._finalizer().stored_run(self._resume.run_id)
        self.state.record_text(RunFinalizer.written(run))

    def _first_stream(self) -> Any:
        if self._resume.run_response is not None:
            return self._context.runnable.acontinue_run(
                run_response=self._resume.run_response,
                session_id=self._resume.session_id,
                requirements=self._resume.requirements,
                stream=True,
                stream_events=True,
            )
        return self._context.runnable.acontinue_run(
            run_id=self._resume.run_id,
            session_id=self._resume.session_id,
            requirements=self._resume.requirements,
            stream=True,
            stream_events=True,
        )


__all__ = ["ResumedSubAgentStreamHandler"]
