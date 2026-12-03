"""The interrupted-run recap names only the turns the model does not see yet.

The session-lifecycle matrix turned this red (finding F12): the recap is
built at startup, before anyone has spoken, and delivered with the next
message — a turn it names may reach the history in between (a run that
was continued after the restart ends), and the model was shown the same
turn twice.

The recap keeps its wording; what changes is which turns it names.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agno.run.agent import RunInput
from agno.run.base import RunStatus

from igni_core.backend.model_list_wait import ModelListWait
from igni_core.backend.run_controller import RunController
from igni_core.backend.schemas_lifecycle import InterruptedRunSummary, InterruptedTurn

OPENING = "Previous run was interrupted before completion."
QUESTION = "List the open issues"
OTHER = "And the changelog"


def _turn(text: str, received_at: int = 10) -> InterruptedTurn:
    return InterruptedTurn(message_id=f"m-{received_at}-{text}", text=text, received_at=received_at)


def _summary(*turns: InterruptedTurn) -> InterruptedRunSummary:
    return InterruptedRunSummary(
        recap=InterruptedRunSummary.recap_text([t.text for t in turns], None, None),
        pending_ids_to_drop=[t.message_id for t in turns],
        asked=list(turns),
    )


def _run(
    text: str, *, status: RunStatus = RunStatus.completed, created_at: int = 20
) -> SimpleNamespace:
    return SimpleNamespace(status=status, created_at=created_at, input=RunInput(input_content=text))


def _controller(runs: list[Any]) -> RunController:
    """A run controller whose chat holds ``runs``."""
    controller = RunController.__new__(RunController)
    controller._models = ModelListWait(lambda: controller._session.settings)
    controller._session = MagicMock()
    controller._session.main_team.aget_session = AsyncMock(return_value=SimpleNamespace(runs=runs))
    return controller


class TestTheTurnsTheRecapNames:
    async def test_a_turn_the_history_holds_is_left_out_of_the_recap(self) -> None:
        controller = _controller([_run(QUESTION)])
        controller._interrupted_summary = _summary(_turn(QUESTION), _turn(OTHER))

        await controller._prune_interrupted_summary()

        summary = controller._interrupted_summary
        assert summary is not None
        assert [t.text for t in summary.asked] == [OTHER]
        assert summary.recap == f"{OPENING} The user had asked: {OTHER!r}."

    async def test_a_recap_with_nothing_left_to_say_is_not_delivered(self) -> None:
        controller = _controller([_run(QUESTION)])
        controller._interrupted_summary = _summary(_turn(QUESTION))

        await controller._prune_interrupted_summary()

        assert controller._interrupted_summary is None
        assert controller._consume_interrupted_note("carry on") is None

    async def test_a_turn_the_history_does_not_hold_stays_named(self) -> None:
        controller = _controller([_run("something else")])
        controller._interrupted_summary = _summary(_turn(QUESTION), _turn(OTHER))

        await controller._prune_interrupted_summary()

        summary = controller._interrupted_summary
        assert summary is not None
        assert [t.text for t in summary.asked] == [QUESTION, OTHER]
        assert summary.recap == (
            f"{OPENING} The user had pending question(s): '{QUESTION}; {OTHER}'."
        )

    async def test_a_run_that_did_not_finish_shows_no_turn(self) -> None:
        """A run that did not finish is left out of the history Agno builds."""
        controller = _controller([_run(QUESTION, status=RunStatus.paused)])
        controller._interrupted_summary = _summary(_turn(QUESTION))

        await controller._prune_interrupted_summary()

        summary = controller._interrupted_summary
        assert summary is not None
        assert [t.text for t in summary.asked] == [QUESTION]

    async def test_a_turn_that_came_after_the_run_is_not_shown(self) -> None:
        controller = _controller([_run(QUESTION, created_at=5)])
        controller._interrupted_summary = _summary(_turn(QUESTION, received_at=10))

        await controller._prune_interrupted_summary()

        summary = controller._interrupted_summary
        assert summary is not None
        assert [t.text for t in summary.asked] == [QUESTION]

    async def test_the_pending_rows_are_dropped_whatever_the_recap_says(self) -> None:
        """The rows the recap named are dropped from the journal either way."""
        controller = _controller([_run(QUESTION)])
        controller._interrupted_summary = _summary(_turn(QUESTION), _turn(OTHER))

        await controller._prune_interrupted_summary()

        summary = controller._interrupted_summary
        assert summary is not None
        assert summary.pending_ids_to_drop == [
            "m-10-List the open issues",
            "m-10-And the changelog",
        ]


class TestTheSummaryItself:
    def test_a_summary_with_nothing_left_to_say_is_none(self) -> None:
        summary = _summary(_turn(QUESTION))

        assert summary.without([]) is None

    def test_a_summary_with_a_reason_left_still_says_it(self) -> None:
        summary = _summary(_turn(QUESTION)).model_copy(update={"error": "quota exceeded"})

        pruned = summary.without([])

        assert pruned is not None
        assert pruned.recap == f"{OPENING} Reason: 'quota exceeded'."

    @pytest.mark.parametrize("text", ["a turn", "another turn"])
    def test_the_wording_of_what_is_left_is_the_frozen_one(self, text: str) -> None:
        summary = _summary(_turn(text))

        pruned = summary.without([_turn(text)])

        assert pruned is not None
        assert pruned.recap == f"{OPENING} The user had asked: {text!r}."
