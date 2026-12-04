"""A team's paused run, continued after a restart with the decisions.

Agno keeps the team's run: members that finished keep their results in
it, and only the paused members are continued before the team leader
goes on (``backend/cold_spawn_resume.py``).
"""

from __future__ import annotations

from typing import Any

from igni_core.core.tools.orchestrate_stream_context import ResumeSpec, StreamContext
from igni_core.core.tools.orchestrate_stream_finalize import RunFinalizer
from igni_core.core.tools.orchestrate_team_stream import TeamStreamHandler


class ResumedTeamStreamHandler(TeamStreamHandler):
    """A team's paused run, picked up where it stopped."""

    def __init__(self, context: StreamContext, resume: ResumeSpec) -> None:
        super().__init__(context)
        self._resume = resume
        # The team's run, known up front: the continued stream starts
        # with the members' events, whose run ids are theirs.
        self.state.current_run_id = resume.run_id
        self.state.current_session_id = resume.session_id

    async def run(self) -> tuple[str, list[str]]:
        """Continue the run; the team's and members' answers open with their pre-pause text."""
        await self._recall_written()
        return await super().run()

    async def written(self) -> str:
        """What the team and its members wrote before the pause, shaped as the team's answer."""
        await self._recall_written()
        return await self._shape_final(RunFinalizer.clean_final(self.state.streamed_answer))

    async def _recall_written(self) -> None:
        finalizer = self._finalizer()
        team_run = await finalizer.stored_run(self._resume.run_id)
        self.state.record_text(RunFinalizer.written(team_run))
        for member in await finalizer.members_written(self._resume.run_id):
            self.state.record_member_text(member.name, member.streamed)

    def _first_stream(self) -> Any:
        return self._context.runnable.acontinue_run(
            run_id=self._resume.run_id,
            session_id=self._resume.session_id,
            requirements=self._resume.requirements,
            stream=True,
        )


__all__ = ["ResumedTeamStreamHandler"]
