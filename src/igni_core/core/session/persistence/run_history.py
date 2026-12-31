"""A session's runs, written as igni means them: exactly the ones it holds.

Agno 2.6 kept a session's runs inside its row, so writing the session
wrote its history: clear ``session.runs`` and save, and the history was
gone. Agno 3 keeps each run in a row of its own (the runs table, with
``run_id`` its key), and ``upsert_session`` writes the session's row and
nothing else — a session saved with fewer runs keeps every run it had.

igni rewrites history in four places: compaction clears it, a rewind
cuts it at a run, a fork copies it under a new id, and an interrupted
approval closes one run. Each saved the session and relied on the runs
going with it; under Agno 3 each silently did nothing. They go through
:class:`RunHistory` instead, which writes the session's row, every run it
holds in order, and deletes the stored runs it no longer holds.
"""

from __future__ import annotations

import copy
import uuid
from collections.abc import Callable
from typing import Any

from agno.db.base import SessionType
from agno.models.message import Message
from agno.run.base import RunStatus

#: The statuses of a run that did not finish: Agno leaves those out of the
#: history it builds for the model.
UNFINISHED_STATUSES: tuple[RunStatus, ...] = (
    RunStatus.paused,
    RunStatus.cancelled,
    RunStatus.error,
)


class RunHistory:
    """Writes a session's runs to an Agno 3 database, the session's row too."""

    def __init__(self, db: Any) -> None:
        self._db = db

    async def save(self, session: Any) -> None:
        """Store ``session`` with exactly ``session.runs``, in that order."""
        await self._db.upsert_session(session, deserialize=True)
        await self.replace_runs(session)

    @classmethod
    async def save_for(cls, agent: Any, session: Any) -> None:
        """What :meth:`save` does, with the session's row saved the agent's way.

        ``Agent.asave_session`` is Agno's own save (it drops the run-scoped
        keys from the session state first); the runs then follow.
        """
        await agent.asave_session(session)
        await cls(agent.db).replace_runs(session)

    async def replace_runs(self, session: Any) -> None:
        """Make the stored runs of ``session`` exactly ``session.runs``, in order."""
        runs = list(getattr(session, "runs", None) or [])
        kept = {run.run_id for run in runs}
        stored = await self._stored_run_ids(session.session_id)
        gone = [run_id for run_id in stored if run_id not in kept]
        if gone:
            await self._db.delete_runs(gone)
        for index, run in enumerate(runs):
            await self.save_run(session, run, run_index=index)

    async def save_run(self, session: Any, run: Any, *, run_index: int | None = None) -> None:
        """Store one run of ``session`` (a changed status, say)."""
        await self._db.upsert_run(
            run,
            session_id=session.session_id,
            user_id=getattr(session, "user_id", None),
            run_index=run_index,
        )

    async def forget(self, run_ids: list[str]) -> None:
        """Delete these stored runs, so no later turn reads them."""
        await self._db.delete_runs(run_ids)

    async def close_interrupted(self, session_id: str, run_id: str, note: str) -> bool:
        """End the stored run ``run_id`` in error, with ``note`` as its
        content, when it is still paused — so a run a restart cut off
        is not left paused with nothing to answer.

        ``True`` when the run was found (closed now, or already ended).
        """
        stored = await self._db.get_session(session_id=session_id, session_type=SessionType.AGENT)
        if stored is None:
            return False
        for run in stored.runs or []:
            if run.run_id != run_id:
                continue
            if run.status == RunStatus.paused:
                run.status = RunStatus.error
                run.content = note
                await self.save_run(stored, run)
            return True
        return False

    async def close_declined(
        self,
        session_id: str,
        run_id: str,
        note: Callable[[str], str],
        *,
        tool_role: str = "tool",
    ) -> bool:
        """End the stored run ``run_id``, still paused, with its waiting calls declined.

        Each call with no result gets the tool message Agno writes for a
        rejected call, ``note(tool_name)`` its content, and the run is
        completed, so the history holds the turn. ``True`` when closed now.
        """
        return await self._close(
            session_id, run_id, note, tool_role=tool_role, statuses=(RunStatus.paused,)
        )

    async def close_unfinished(
        self,
        session_id: str,
        run_id: str,
        note: Callable[[str], str],
        *,
        tool_role: str = "tool",
    ) -> bool:
        """End the stored run ``run_id`` that did not finish, so its turn stays in the history.

        A run that did not finish is left out of the history Agno builds — its
        status is ``cancelled``, ``paused`` or ``error`` — so the message that
        follows it was read as if the turn had never happened. Closing it the
        way an abandoned pause is closed keeps the turn in the conversation:
        the calls with no result are declined and the run is completed, so the
        next message is read after the question and the work it ends.
        ``True`` when the turn is in the history — closed now, or closed
        already.
        """
        closed = await self._close(
            session_id,
            run_id,
            note,
            tool_role=tool_role,
            statuses=UNFINISHED_STATUSES,
        )
        if closed:
            return True
        # Already closed by an earlier turn: the turn is in the history.
        stored = await self._db.get_session(session_id=session_id, session_type=SessionType.AGENT)
        run = next((r for r in (stored.runs if stored else None) or [] if r.run_id == run_id), None)
        return run is not None and run.status == RunStatus.completed

    async def _close(
        self,
        session_id: str,
        run_id: str,
        note: Callable[[str], str],
        *,
        tool_role: str,
        statuses: tuple[RunStatus, ...],
    ) -> bool:
        """End the stored run ``run_id``, one of ``statuses``, with its unanswered calls declined."""
        stored = await self._db.get_session(session_id=session_id, session_type=SessionType.AGENT)
        if stored is None:
            return False
        run = next((r for r in stored.runs or [] if r.run_id == run_id), None)
        if run is None:
            return False
        if run.status not in statuses:
            return False
        self.close_run(run, note, tool_role=tool_role)
        await self.save_run(stored, run)
        return True

    @staticmethod
    def close_run(run: Any, note: Callable[[str], str], *, tool_role: str = "tool") -> None:
        """End ``run`` in place: its calls with no result declined, its status completed.

        The same closing a stored run gets — a call with no answer gets the
        result a rejection in the dialog gives it, and the run is completed,
        so the history Agno builds holds the turn.
        """
        messages = list(run.messages or [])
        answered = {m.tool_call_id for m in messages if m.role == tool_role and m.tool_call_id}
        tools = {t.tool_call_id: t for t in run.tools or [] if t.tool_call_id}
        for call in [c for m in messages if m.role == "assistant" for c in m.tool_calls or []]:
            call_id = call.get("id")
            if not call_id or call_id in answered:
                continue
            function = call.get("function") or {}
            name = str(function.get("name") or "")
            tool = tools.get(call_id)
            messages.append(
                Message(
                    role=tool_role,
                    content=note(name),
                    tool_call_id=call_id,
                    tool_name=name,
                    tool_args=tool.tool_args if tool is not None else None,
                    tool_call_error=True,
                )
            )
            if tool is not None:
                tool.confirmed = False
                tool.confirmation_note = note(name)
                tool.tool_call_error = True
                tool.requires_confirmation = False
        for requirement in run.requirements or []:
            execution = requirement.tool_execution
            if requirement.confirmation is None and execution is not None:
                requirement.confirmation = False
                requirement.confirmation_note = note(execution.tool_name or "")
        run.messages = messages
        run.status = RunStatus.completed

    @staticmethod
    def close_unfinished_copies(runs: list[Any], note: Callable[[str], str]) -> list[Any]:
        """Close the copies of ``runs`` that did not finish, so their turns stay in the history.

        A run that did not finish is left out of the history Agno builds — its
        status is ``cancelled``, ``paused`` or ``error`` — so a fork that copies
        one verbatim loses the turn that was in flight when the fork happened.
        Closing the copy the way an unfinished run is closed keeps the turn in
        the fork's conversation: the calls with no result are declined and the
        run is completed.
        """
        for run in runs:
            if getattr(run, "status", None) not in UNFINISHED_STATUSES:
                continue
            RunHistory.close_run(run, note, tool_role=RunHistory.tool_role_of(run))
        return runs

    @staticmethod
    def tool_role_of(run: Any) -> str:
        """The role the run's own tool results carry — the role a decline takes."""
        for message in run.messages or []:
            if message.tool_call_id and message.role not in ("system", "user", "assistant"):
                return str(message.role)
        return "tool"

    async def top_level(self, session_id: str) -> list[Any]:
        """The session's stored turns — its runs no other run spawned — oldest first."""
        found = await self._db.get_runs(session_id=session_id, deserialize=True)
        runs = found[0] if isinstance(found, tuple) else found
        turns = [run for run in runs or [] if not getattr(run, "parent_run_id", None)]
        return sorted(turns, key=lambda run: getattr(run, "created_at", 0) or 0)

    async def _stored_run_ids(self, session_id: str) -> list[str]:
        found = await self._db.get_runs(session_id=session_id, deserialize=True)
        runs = found[0] if isinstance(found, tuple) else found
        return [run.run_id for run in runs or [] if getattr(run, "run_id", None)]

    @staticmethod
    def copied(runs: list[Any]) -> list[Any]:
        """``runs`` with fresh ids, for another session.

        A run's id is the runs table's key, so a fork that kept the
        source's ids would overwrite the source's rows rather than add
        its own. A member's run points at its parent by id, so the links
        are renamed with the runs.
        """
        renamed = {run.run_id: str(uuid.uuid4()) for run in runs if getattr(run, "run_id", None)}
        copies = []
        for run in runs:
            twin = copy.deepcopy(run)
            twin.run_id = renamed.get(run.run_id, run.run_id)
            parent = getattr(twin, "parent_run_id", None)
            if parent in renamed:
                twin.parent_run_id = renamed[parent]
            copies.append(twin)
        return copies


__all__ = ["RunHistory"]
