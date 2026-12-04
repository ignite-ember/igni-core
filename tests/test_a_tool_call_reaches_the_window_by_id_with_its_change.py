"""Every tool event the window gets names its call, an edit carries its change,
a sub-agent's call carries its whole output, and a ``$`` command is kept.

The window matched a result to its card by the order Agno reported them,
showed an edit only as a 30-character summary, a sub-agent's output as a
60-character preview, and lost a ``$`` command on reopening the chat.
These are display fields: none of them is in what the model reads.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agno.models.response import ToolExecution
from agno.run import agent as agent_events

from igni_core.backend.hitl_controller import HitlController
from igni_core.backend.rpc_handlers.panels import PanelRpcHandler
from igni_core.backend.schemas_history import ToolTurn, UserShellTurn
from igni_core.backend.schemas_hitl import RequirementTool, ResolvedBatch
from igni_core.backend.schemas_rpc import RunShellResult
from igni_core.backend.server_history import ChatHistoryRebuilder
from igni_core.contracts.wire_schema import WireSchemaPublisher
from igni_core.core.session.event_log_schema import (
    SESSION_EVENT_ADAPTER,
    UserShellDraft,
    UserShellEntry,
    UserShellRecord,
)
from igni_core.core.tools.orchestrate_events import ToolCompletedEvent
from igni_core.protocol import messages as msg
from igni_core.protocol.rpc import RpcMethod
from igni_core.protocol.schemas.tool_edit import ToolEdit
from igni_core.protocol.serializer import serialize_event
from igni_core.protocol.tool_edit_extractor import ToolEditExtractor
from igni_core.protocol.wire_text_cap import WireTextCap

BIG = "x" * (WireTextCap.MAX_CHARS + 10)


def _started(name: str, args: dict[str, Any], call_id: str = "call-1") -> msg.Message | None:
    tool = ToolExecution(tool_name=name, tool_args=args, tool_call_id=call_id)
    return serialize_event(agent_events.ToolCallStartedEvent(tool=tool, run_id="r1"))


class TestTheLiveEventsNameTheirCall:
    def test_a_start_carries_the_call_id_and_name(self) -> None:
        started = _started("read_file", {"file_path": "a.py"}, "call-7")
        assert isinstance(started, msg.ToolStarted)
        assert (started.tool_name, started.tool_call_id) == ("read_file", "call-7")
        assert started.edit is None

    def test_a_completion_carries_the_call_id_and_name(self) -> None:
        tool = ToolExecution(tool_name="read_file", result="ok", tool_call_id="call-7")
        done = serialize_event(agent_events.ToolCallCompletedEvent(tool=tool, run_id="r1"))
        assert isinstance(done, msg.ToolCompleted)
        assert (done.tool_name, done.tool_call_id) == ("read_file", "call-7")

    def test_an_error_carries_the_call_id_and_name(self) -> None:
        tool = ToolExecution(tool_name="read_file", tool_call_id="call-7")
        err = serialize_event(agent_events.ToolCallErrorEvent(tool=tool, error="boom"))
        assert isinstance(err, msg.ToolError)
        assert (err.tool_name, err.tool_call_id, err.error) == ("read_file", "call-7", "boom")

    def test_an_event_without_a_tool_has_empty_ids(self) -> None:
        done = serialize_event(agent_events.ToolCallCompletedEvent(tool=None))
        assert isinstance(done, msg.ToolCompleted)
        assert (done.tool_name, done.tool_call_id) == ("", "")

    def test_an_edit_start_carries_its_whole_change(self) -> None:
        long_new = "n" * 500
        started = _started(
            "edit_file", {"file_path": "src/a.py", "old_string": "old", "new_string": long_new}
        )
        assert isinstance(started, msg.ToolStarted)
        assert started.edit == ToolEdit(
            kind="edit", file_path="src/a.py", old_string="old", new_string=long_new
        )
        assert len(started.args_summary) < 200

    def test_the_wire_dump_has_the_fields(self) -> None:
        started = _started("create_file", {"file_path": "b.txt", "content": "hi"})
        assert started is not None
        wire = started.model_dump()
        assert wire["tool_call_id"] == "call-1"
        assert wire["edit"]["kind"] == "write"
        assert wire["edit"]["content"] == "hi"


class TestTheChangeOfEachEditTool:
    def test_edit_file(self) -> None:
        edit = ToolEditExtractor.from_call(
            "edit_file", {"file_path": "a", "old_string": "o", "new_string": "n"}
        )
        assert edit == ToolEdit(kind="edit", file_path="a", old_string="o", new_string="n")

    def test_edit_file_replace_all_replaces_all(self) -> None:
        edit = ToolEditExtractor.from_call(
            "edit_file_replace_all", {"file_path": "a", "old_string": "o", "new_string": "n"}
        )
        assert edit is not None and edit.replace_all is True and edit.kind == "edit"

    def test_create_file_is_a_write(self) -> None:
        edit = ToolEditExtractor.from_call("create_file", {"file_path": "a", "content": "c"})
        assert edit == ToolEdit(kind="write", file_path="a", content="c")

    def test_save_file_is_a_write_of_its_file_name(self) -> None:
        edit = ToolEditExtractor.from_call(
            "save_file", {"contents": "c", "file_name": "notes.md", "overwrite": True}
        )
        assert edit == ToolEdit(kind="write", file_path="notes.md", content="c")

    def test_notebook_edit_cell(self) -> None:
        edit = ToolEditExtractor.from_call(
            "notebook_edit_cell", {"file_path": "n.ipynb", "cell_index": 2, "new_source": "x=1"}
        )
        assert edit == ToolEdit(
            kind="notebook",
            file_path="n.ipynb",
            notebook_op="edit_cell",
            cell_index=2,
            content="x=1",
        )

    def test_notebook_add_cell(self) -> None:
        edit = ToolEditExtractor.from_call(
            "notebook_add_cell",
            {"file_path": "n.ipynb", "cell_index": "-1", "cell_type": "markdown", "source": "# h"},
        )
        assert edit is not None
        assert (edit.notebook_op, edit.cell_index, edit.cell_type, edit.content) == (
            "add_cell",
            -1,
            "markdown",
            "# h",
        )

    def test_notebook_remove_cell(self) -> None:
        edit = ToolEditExtractor.from_call(
            "notebook_remove_cell", {"file_path": "n.ipynb", "cell_index": 0}
        )
        assert edit is not None
        assert (edit.notebook_op, edit.cell_index, edit.content) == ("remove_cell", 0, None)

    def test_a_cell_index_that_is_not_a_number_is_none(self) -> None:
        edit = ToolEditExtractor.from_call(
            "notebook_remove_cell", {"file_path": "n.ipynb", "cell_index": "first"}
        )
        assert edit is not None and edit.cell_index is None

    @pytest.mark.parametrize("name", ["read_file", "run_shell_command", "notebook_read"])
    def test_another_tool_has_no_change(self, name: str) -> None:
        assert ToolEditExtractor.from_call(name, {"file_path": "a"}) is None

    def test_args_that_are_not_a_mapping_have_no_change(self) -> None:
        assert ToolEditExtractor.from_call("edit_file", "file_path=a") is None
        assert ToolEditExtractor.from_call("edit_file", None) is None

    @pytest.mark.parametrize(
        "name", ["edit_file", "create_file", "save_file", "notebook_edit_cell"]
    )
    def test_a_call_with_no_path_has_no_change(self, name: str) -> None:
        assert ToolEditExtractor.from_call(name, {"old_string": "o", "content": "c"}) is None


class TestTheSizeCap:
    def test_a_value_at_the_cap_is_whole(self) -> None:
        exact = "y" * WireTextCap.MAX_CHARS
        edit = ToolEditExtractor.from_call("create_file", {"file_path": "a", "content": exact})
        assert edit is not None and edit.content == exact and edit.truncated is False

    def test_a_value_over_the_cap_is_cut_and_flagged(self) -> None:
        edit = ToolEditExtractor.from_call("create_file", {"file_path": "a", "content": BIG})
        assert edit is not None
        assert edit.content is not None and len(edit.content) == WireTextCap.MAX_CHARS
        assert edit.truncated is True

    def test_one_long_edit_field_flags_the_change(self) -> None:
        edit = ToolEditExtractor.from_call(
            "edit_file", {"file_path": "a", "old_string": BIG, "new_string": "n"}
        )
        assert edit is not None and edit.truncated is True and edit.new_string == "n"

    def test_a_notebook_source_over_the_cap_is_flagged(self) -> None:
        edit = ToolEditExtractor.from_call(
            "notebook_add_cell",
            {"file_path": "n", "cell_index": 0, "cell_type": "code", "source": BIG},
        )
        assert edit is not None and edit.truncated is True


class TestADeclinedCallsCards:
    def test_the_cards_name_the_call(self) -> None:
        batch = ResolvedBatch(
            run_id="r1",
            declined=[
                RequirementTool(
                    name="edit_file",
                    args={"file_path": "a", "old_string": "o", "new_string": "n"},
                    tool_call_id="call-9",
                )
            ],
        )
        started, done = HitlController._declined_cards(batch)
        assert isinstance(started, msg.ToolStarted) and isinstance(done, msg.ToolCompleted)
        assert started.tool_call_id == done.tool_call_id == "call-9"
        assert done.tool_name == "edit_file" and done.is_rejected
        assert started.edit is not None and started.edit.file_path == "a"

    def test_a_requirement_reads_its_call_id(self) -> None:
        req = SimpleNamespace(
            tool_execution=SimpleNamespace(tool_name="t", tool_args={}, tool_call_id="c3")
        )
        assert RequirementTool.of(req).tool_call_id == "c3"  # type: ignore[arg-type]

    def test_a_requirement_without_a_call_id_reads_empty(self) -> None:
        req = SimpleNamespace(
            tool_execution=SimpleNamespace(tool_name="t", tool_args={}, tool_call_id=None)
        )
        assert RequirementTool.of(req).tool_call_id == ""  # type: ignore[arg-type]


class TestASubAgentsCallCarriesItsWholeOutput:
    def test_the_output_is_whole_and_the_preview_stays(self) -> None:
        out = "line\n" * 100
        event = ToolCompletedEvent.of_call(
            agent_path="a",
            tool="run_shell_command",
            tool_call_id="c1",
            preview="line line",
            output=out,
            is_error=False,
        )
        assert (event.output, event.result, event.output_truncated) == (out, "line line", False)

    def test_an_output_over_the_cap_is_cut_and_flagged(self) -> None:
        event = ToolCompletedEvent.of_call(
            agent_path="a", tool="t", tool_call_id=None, preview="p", output=BIG, is_error=True
        )
        assert len(event.output) == WireTextCap.MAX_CHARS
        assert event.output_truncated is True and event.is_error is True


def _session(runs: list[Any], events: list[Any]) -> SimpleNamespace:
    team = SimpleNamespace(aget_session=AsyncMock(return_value=SimpleNamespace(runs=runs)))
    return SimpleNamespace(
        main_team=team,
        user_id="u",
        session_id="s1",
        plan_store=SimpleNamespace(decisions={}),
        event_log=events,
        persistence=None,
    )


def _msg(role: str, content: str = "", **extra: Any) -> SimpleNamespace:
    return SimpleNamespace(role=role, content=content, **extra)


class TestTheHistoryKeepsTheCall:
    async def test_a_tool_turn_carries_its_call_id_and_whole_change(self) -> None:
        long_old = "o" * 300
        run = SimpleNamespace(
            run_id="r1",
            messages=[
                _msg(
                    "tool",
                    "Successfully edited a.py",
                    tool_name="edit_file",
                    tool_call_id="call-1",
                    tool_args={"file_path": "a.py", "old_string": long_old, "new_string": "n"},
                )
            ],
        )
        history = await ChatHistoryRebuilder(_session([run], [])).rebuild("s1")  # type: ignore[arg-type]
        (turn,) = [t for t in history if isinstance(t, ToolTurn)]
        assert turn.tool_call_id == "call-1"
        assert turn.edit == ToolEdit(
            kind="edit", file_path="a.py", old_string=long_old, new_string="n"
        )
        assert len(turn.args) < len(long_old)

    async def test_a_tool_turn_of_another_tool_has_no_change(self) -> None:
        run = SimpleNamespace(
            run_id="r1",
            messages=[_msg("tool", "x", tool_name="read_file", tool_call_id="c", tool_args={})],
        )
        history = await ChatHistoryRebuilder(_session([run], [])).rebuild("s1")  # type: ignore[arg-type]
        (turn,) = [t for t in history if isinstance(t, ToolTurn)]
        assert turn.edit is None and turn.tool_call_id == "c"


def _shell(seq: int, at_s: int, command: str, **payload: Any) -> UserShellEntry:
    return UserShellEntry(
        seq=seq,
        timestamp_ms=at_s * 1000,
        payload=UserShellRecord(command=command, **payload),
    )


class TestAUserShellCommandIsKept:
    async def test_it_is_placed_where_it_was_run(self) -> None:
        run = SimpleNamespace(
            run_id="r1",
            messages=[
                _msg("user", "first", created_at=100),
                _msg("assistant", "reply", created_at=101),
                _msg("user", "second", created_at=300),
            ],
        )
        events = [
            _shell(1, 200, "ls", output="a\nb", exit_code=0),
            _shell(2, 250, "false", output="", exit_code=1),
        ]
        history = await ChatHistoryRebuilder(_session([run], events)).rebuild("s1")  # type: ignore[arg-type]
        roles = [t.role for t in history]
        assert roles[:5] == ["user", "assistant", "user_shell", "user_shell", "user"]
        first, second = history[2], history[3]
        assert isinstance(first, UserShellTurn) and isinstance(second, UserShellTurn)
        assert (first.command, first.output, first.exit_code, first.created_at) == (
            "ls",
            "a\nb",
            0,
            200,
        )
        assert (second.command, second.exit_code, second.seq) == ("false", 1, 2)

    async def test_one_run_after_the_last_turn_goes_at_the_end(self) -> None:
        run = SimpleNamespace(run_id="r1", messages=[_msg("user", "hi", created_at=100)])
        history = await ChatHistoryRebuilder(
            _session([run], [_shell(1, 500, "pwd", backgrounded=True)])  # type: ignore[arg-type]
        ).rebuild("s1")
        assert isinstance(history[-1], UserShellTurn)
        assert history[-1].backgrounded is True and history[-1].run_id == ""

    def test_the_entry_round_trips_through_the_store(self) -> None:
        entry = _shell(3, 10, "echo hi", output="hi", exit_code=0)
        again = SESSION_EVENT_ADAPTER.validate_python(entry.model_dump())
        assert again == entry

    def test_a_draft_becomes_an_entry(self) -> None:
        draft = UserShellDraft(payload=UserShellRecord(command="ls"))
        entry = draft.to_event(4)
        assert isinstance(entry, UserShellEntry) and entry.seq == 4
        assert entry.payload.command == "ls"


class TestTheShellRpcRecordsTheCommand:
    def _handler(self, result: RunShellResult) -> tuple[PanelRpcHandler, MagicMock]:
        ctx = MagicMock()
        ctx.shell_runner.run = AsyncMock(return_value=result)
        ctx.backend.record_event = AsyncMock()
        return PanelRpcHandler(ctx), ctx

    async def test_a_command_is_recorded_with_its_answer(self) -> None:
        handler, ctx = self._handler(RunShellResult(output="out", exit_code=2, pid=7))
        answer = await handler.methods()[RpcMethod.RUN_SHELL]({"command": "  make  "})
        assert answer.exit_code == 2
        (draft,), _ = ctx.backend.record_event.call_args
        assert isinstance(draft, UserShellDraft)
        assert draft.payload == UserShellRecord(command="make", output="out", exit_code=2)

    async def test_a_blank_command_is_not_recorded(self) -> None:
        handler, ctx = self._handler(RunShellResult(output="", exit_code=0))
        await handler.methods()[RpcMethod.RUN_SHELL]({"command": "   "})
        ctx.backend.record_event.assert_not_called()


class TestTheWireSchemaPublishesTheFields:
    def test_the_tool_events_list_the_new_fields(self) -> None:
        messages = WireSchemaPublisher().build().messages
        assert {"tool_call_id", "edit"} <= set(messages["tool_started"])
        assert {"tool_call_id", "tool_name"} <= set(messages["tool_completed"])
        assert {"tool_call_id", "tool_name"} <= set(messages["tool_error"])
