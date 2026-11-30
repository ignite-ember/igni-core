"""The approval journal's write waits for the database's lock off the event loop.

A SQLite write waits for the write lock another connection holds, and
the session writer that holds it can only commit while the event loop
runs. A journal write that waited for the lock on the loop thread would
therefore wait for a lock the loop itself cannot release: the wait ran
out, the approval was never written, and a backend that restarted lost
the question the person was asked.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

from agno.models.response import ToolExecution
from agno.run.requirement import RunRequirement

from igni_core.core.approvals.journal import ApprovalJournal
from igni_core.core.approvals.records import ApprovalOrigin


def _requirement() -> RunRequirement:
    return RunRequirement(
        tool_execution=ToolExecution(
            tool_call_id="c1",
            tool_name="run_shell_command",
            tool_args={"command": "ls"},
            requires_confirmation=True,
        )
    )


def _lock_holder(path: Path) -> sqlite3.Connection:
    """A connection holding the database's write lock, as a session writer does."""
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    return holder


async def test_a_journal_write_lands_while_another_writer_holds_the_lock(tmp_path: Path):
    """The approval is written once the lock is free — the wait does not lose it."""
    journal = ApprovalJournal(tmp_path / "state.db")
    holder = _lock_holder(tmp_path / "state.db")

    async def release() -> None:
        await asyncio.sleep(0.2)
        holder.execute("COMMIT")

    releaser = asyncio.create_task(release())
    written = await journal.record(
        requirement_id="q1",
        session_id="s1",
        run_id="r1",
        origin=ApprovalOrigin.MAIN,
        requirement=_requirement(),
    )
    await releaser
    holder.close()

    assert written.ok, written.error
    assert [stored.requirement_id for stored in journal.waiting("s1")] == ["q1"]


async def test_a_journal_write_does_not_stop_the_event_loop_while_it_waits(tmp_path: Path):
    """The lock is released by a task, so the write can only land if the loop ran."""
    journal = ApprovalJournal(tmp_path / "state.db")
    holder = _lock_holder(tmp_path / "state.db")
    order: list[str] = []

    async def release() -> None:
        await asyncio.sleep(0.2)
        holder.execute("COMMIT")
        order.append("released")

    releaser = asyncio.create_task(release())
    written = await journal.record(
        requirement_id="q1",
        session_id="s1",
        run_id="r1",
        origin=ApprovalOrigin.MAIN,
        requirement=_requirement(),
    )
    order.append("written")
    await releaser
    holder.close()

    assert written.ok, written.error
    assert order == ["released", "written"]
