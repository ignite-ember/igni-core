"""A decision read from DocChain closes the ask on every window, as a window's answer does.

A person may decide an ask on another device: their iPad's Inbox, or a
named approver's phone. igni reads the decision from DocChain and goes
on with the run, with no window answering (CORE-4). Windows closed an
ask's dialog only when one of them answered (``requirement_resolved``),
so the asker's phone kept "Allow Bash?" open after the call had run.

The app's orchestrator over a real backend whose main agent, a real Agno
agent with a scripted model, pauses on a tool that needs confirmation;
the decision is handed in as the DocChain intake hands it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from igni_core.backend.docchain_approvals import DocChainApprovals
from igni_core.core.db.database import Database
from igni_core.protocol import messages as msg
from tests.test_a_mode_change_continues_the_main_agents_waiting_run import _Rig


@pytest.fixture
async def paused(tmp_path: Path) -> AsyncIterator[_Rig]:
    """A rig whose main agent's run waits on the person to allow a deploy."""
    rig = await _Rig(tmp_path, [("deploy", {"target": "prod"})]).start()
    await rig.ask("ship it")
    assert len(rig.waiting()) == 1, "the main agent's run waits on the person"
    try:
        yield rig
    finally:
        await rig.stop()


async def _decided_in_docchain(rig: _Rig, tmp_path: Path, approve: bool) -> str:
    """DocChain's decision on the waiting ask, settled as the intake settles it; the ask's id."""

    async def access() -> tuple[str, str]:
        return "https://docchain.test", "t"

    approvals = DocChainApprovals(
        db=Database(tmp_path / "docchain-asks.db"),
        access=access,
        orchestrator=rig.orchestrator,
        person=lambda: "u-ada",
    )
    [asked] = rig.waiting()
    ended_before = len(rig.windows.of(msg.StreamEnd))
    assert await approvals._settle(rig.backend.session_id, asked, approve, "decided in DocChain")
    await rig.until(lambda: len(rig.windows.of(msg.StreamEnd)) > ended_before)
    return asked


async def test_an_approval_from_docchain_closes_the_ask_everywhere_and_runs_the_call(
    paused: _Rig, tmp_path: Path
) -> None:
    asked = await _decided_in_docchain(paused, tmp_path, approve=True)

    assert paused.side.calls == ["deploy prod"], "the approved call ran"
    assert paused.waiting() == []
    assert paused.resolved() == [asked], "every window closes the dialog"
    replies = "".join(m.text for m in paused.windows.of(msg.ContentDelta))
    assert "Done: deployed prod" in replies, "the run went on to its reply"


async def test_the_dialog_closes_before_the_run_goes_on(paused: _Rig, tmp_path: Path) -> None:
    before = len(paused.windows.sent)

    await _decided_in_docchain(paused, tmp_path, approve=True)

    after = paused.windows.sent[before:]
    closed = next(i for i, m in enumerate(after) if isinstance(m, msg.RequirementResolved))
    went_on = next(i for i, m in enumerate(after) if isinstance(m, msg.ContentDelta))
    assert closed < went_on, "no window shows the dialog beside the run it allowed"


async def test_a_rejection_from_docchain_closes_the_ask_everywhere_and_runs_nothing(
    paused: _Rig, tmp_path: Path
) -> None:
    asked = await _decided_in_docchain(paused, tmp_path, approve=False)

    assert paused.side.calls == [], "the rejected call did not run"
    assert paused.waiting() == []
    assert paused.resolved() == [asked], "every window closes the dialog"
