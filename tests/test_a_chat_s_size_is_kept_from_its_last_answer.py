"""A chat's size is kept from its last answer, not read off the whole chat.

The app asks ``count_context_tokens`` after every run, and that read the
whole chat each time. The size is the last measured answer's count plus
what came after it, so it is kept as each run is written, and the chat is
read only when nothing is kept (a chat this backend has not written to
yet), once. The numbers every reader shows — the count, the ``/ctx``
breakdown, the status bar, a reloaded chat's per-turn sizes — are the
same as when the runs held their prompts and the count read the chat.

The same play as ``test_a_finished_run_is_stored_without_its_system_prompt``:
the real backend, a script for the model.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from agno.db.sqlite.async_sqlite import AsyncSqliteDb

from igni_core.backend.schemas_history import StatsTurn
from igni_core.core.config.models import ModelRegistry
from igni_core.core.session.persistence.context_sizes import ContextSizes
from igni_core.core.session.persistence.stored_runs import StoredRuns
from igni_core.core.session.token_estimate import TokenEstimate
from igni_core.protocol import messages as msg
from tests.test_a_finished_run_is_stored_without_its_system_prompt import (
    Recorder,
    Rig,
    ScriptedModel,
    play,
)


class Reads:
    """The runs each session read brings back, counted at the database."""

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.runs = 0
        original = AsyncSqliteDb.get_session

        async def get_session(db: Any, *args: Any, **kwargs: Any) -> Any:
            found = await original(db, *args, **kwargs)
            self.runs += len(getattr(found, "runs", None) or [])
            return found

        patch.setattr(AsyncSqliteDb, "get_session", get_session)


class Numbers:
    """What the app reads after each step, and how many runs the count read."""

    def __init__(self, reads: Reads) -> None:
        self._reads = reads
        self.shown: list[dict[str, Any]] = []
        self.count_reads: list[int] = []
        self.whole: list[int] = []

    async def __call__(self, rig: Rig) -> None:
        backend = rig.backend
        before = self._reads.runs
        count = await backend.count_context_tokens()
        self.count_reads.append(self._reads.runs - before)
        again = await backend.count_context_tokens()
        history = await backend.get_chat_history(backend.session_id)
        self.shown.append(
            {
                "count": count,
                "again": again,
                "status": backend.controllers.context.get_status().context_tokens,
                "ctx": (await backend.controllers.context.context_breakdown()).model_dump(),
                "turns": [
                    (t.input_tokens, t.output_tokens) for t in history if isinstance(t, StatsTurn)
                ],
            }
        )
        session = backend._session  # noqa: SLF001 - the whole chat, read as the count read it
        stored = await session.main_team.aget_session(
            session_id=session.session_id, user_id=session.user_id
        )
        self.whole.append(TokenEstimate.of(stored.get_messages()) if stored else 0)


async def _both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, measured: bool
) -> tuple[Numbers, Numbers]:
    """The play as before (prompts stored, the count reading the chat) and as now."""
    StoredRuns.install()
    with monkeypatch.context() as before:
        before.setattr(StoredRuns, "for_storage", classmethod(lambda cls, run: run))
        before.setattr(ContextSizes, "get", classmethod(lambda cls, db, session_id: None))
        old = Numbers(Reads(before))
        await play(tmp_path / "old", Recorder(measured=measured), before, old)
    new = Numbers(Reads(monkeypatch))
    # Named alike in length: the prompt names the project's directory, and is measured.
    await play(tmp_path / "new", Recorder(measured=measured), monkeypatch, new)
    return old, new


async def test_every_size_the_app_shows_is_the_same_and_the_count_reads_no_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = await _both(tmp_path, monkeypatch, measured=True)

    assert new.shown == old.shown
    assert [n["count"] for n in new.shown] == new.whole, "the size the whole chat gives"
    assert all(n["count"] > 0 for n in new.shown)
    # The fifth step is the restarted backend's first look: nothing kept, one read.
    assert new.count_reads[:4] == [0, 0, 0, 0]
    assert new.count_reads[4] > 0
    assert new.count_reads[5:] == [0, 0]
    assert all(n["again"] == n["count"] for n in new.shown), "a read size is kept"
    assert old.count_reads[0] > 0, "as before, every count read the chat"


async def test_a_chat_with_no_measured_answer_gives_the_same_sizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No count from the server: the size is the whole chat's length, the prompt's included."""
    old, new = await _both(tmp_path, monkeypatch, measured=False)

    assert new.shown == old.shown
    assert [n["count"] for n in new.shown] == new.whole
    assert all(n["again"] == n["count"] for n in new.shown), "read once, then kept"


@pytest.mark.parametrize("measured", [True, False], ids=["measured", "unmeasured"])
async def test_a_size_kept_from_a_run_that_is_cut_away_is_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, measured: bool
) -> None:
    """A rewind deletes the newest runs; the size is the shorter chat's again."""
    StoredRuns.install()
    recorder = Recorder(measured=measured)
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(recorder))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    rig = await Rig(tmp_path).start()
    try:
        for n, text in enumerate(("hello", "look first, then answer", "and now?"), 1):
            await rig.send(msg.UserMessage(id=f"m-{n}", text=text))
            await rig.settle()
        numbers = Numbers(Reads(monkeypatch))
        await numbers(rig)
        runs = await rig.stored_runs()

        cut = await rig.backend.controllers.context.truncate_history(
            rig.backend.session_id, runs[-1].run_id
        )
        await numbers(rig)
    finally:
        await rig.settle()
        await rig.stop()

    assert cut.removed == 1
    assert [n["count"] for n in numbers.shown] == numbers.whole
    assert numbers.whole[1] < numbers.whole[0], "the shorter chat"
