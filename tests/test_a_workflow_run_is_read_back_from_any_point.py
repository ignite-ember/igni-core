"""A workflow run is read back, and followed from any point, by a client that attached late.

Customer report D (FR1): a second client opened the session while a
workflow ran and followed its events. It saw every event after it
attached and none before — the run's start, the phase it was in, the
32-minute ``agent()`` call already going — and nothing read a run back.
Now each record carries ``run_seq``, its place in the run with no gaps,
and a run is read as a whole (``get_workflow_run``), listed
(``list_workflow_runs``) and read from a point (``list_workflow_events``).

The runs are real :class:`WorkflowRun` objects over a subprocess whose
stdout the test writes, admitted to a real registry and read through the
runner the RPC handlers call. The session's log is the real
:class:`SessionEventLog`.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from igni_core.backend import workflow_run, workflow_run_reader
from igni_core.backend.push_bridge import PushNotificationBridge
from igni_core.backend.rpc_errors import code_of
from igni_core.backend.rpc_router import RpcRouter
from igni_core.backend.schemas_workflow_events import WorkflowEventRecord
from igni_core.backend.schemas_workflow_runs import WorkflowEventsRequest
from igni_core.backend.schemas_workflows import WorkflowRunIdentity, WorkflowRunRequest
from igni_core.backend.session_stamping_transport import SessionStampingTransport
from igni_core.backend.workflow_run import WorkflowRun
from igni_core.backend.workflow_run_reader import WorkflowRunNotFoundError
from igni_core.backend.workflow_run_registry import WorkflowRunRegistry
from igni_core.backend.workflow_run_retention import WorkflowRunRetention
from igni_core.backend.workflow_runner import WorkflowRunner
from igni_core.backend.workflow_runtime_process import WorkflowRuntimeProcess
from igni_core.core.activity import BackgroundTasks
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.session.event_log import SessionEventLog
from igni_core.core.session.event_log_schema import WorkflowEventDraft
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.tools.process_supervisor import ProcessSupervisor
from igni_core.protocol.rpc import RpcMethod
from igni_core.protocol.schemas.rpc import RpcErrorCode

T0 = 1_765_000_000_000
MINUTE = 60_000


def _line(type_: str, payload: dict[str, Any], seq: int, ts: int, run_id: str = "wf_1") -> bytes:
    event = {"ts": ts, "run_id": run_id, "seq": seq, "type": type_, "payload": payload}
    return json.dumps(event).encode() + b"\n"


class _Stdout:
    def __init__(self) -> None:
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()

    def feed(self, *lines: bytes) -> None:
        for line in lines:
            self._queue.put_nowait(line)

    async def readline(self) -> bytes:
        return await self._queue.get()


class _Stdin:
    def __init__(self) -> None:
        self.lines: list[dict[str, Any]] = []

    def write(self, data: bytes) -> None:
        self.lines.append(json.loads(data))

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return False


class _Process:
    """A workflow subprocess that runs until :meth:`exit`."""

    def __init__(self) -> None:
        self.stdout = _Stdout()
        self.stdin = _Stdin()
        self.returncode: int | None = None
        self._exited = asyncio.Event()
        self._code = 0

    def exit(self, code: int = 0) -> None:
        self._code = code
        self.stdout.feed(b"")  # the pipe closes with the process
        self._exited.set()

    async def wait(self) -> int:
        await self._exited.wait()
        self.returncode = self._code
        return self._code

    def terminate(self) -> None:
        self.exit(-15)

    def kill(self) -> None:
        self.exit(-9)


class _Session:
    """A session as the workflow sink and the reader use it: an id and the real event log."""

    def __init__(self, session_id: str = "s-1") -> None:
        self.session_id = session_id
        self.event_log_store = SessionEventLog()
        self.main_team = SimpleNamespace(arun=AsyncMock(return_value="done"))
        self.sub_agent_hitl = SubAgentHITLCoordinator()

    async def append_event(self, draft: WorkflowEventDraft) -> Any:
        return await self.event_log_store.append(draft)

    @property
    def event_log(self) -> list[Any]:
        return self.event_log_store.events

    async def refresh_group_for_step(self) -> None:
        """The group is already fresh here."""
        return None


class _Rig:
    """A runner, its registry, and the pushes its runs sent."""

    def __init__(self) -> None:
        self.registry = WorkflowRunRegistry(tasks=BackgroundTasks.shared())
        self.push = MagicMock()
        self.runner = WorkflowRunner(
            discovery=MagicMock(),
            runtime=MagicMock(),
            push=self.push,
            registry=self.registry,
            gate=RunGate(),
        )

    def start(self, session: _Session, *, run_id: str = "wf_1", name: str = "nightly") -> _Process:
        proc = _Process()
        self.registry.admit(
            WorkflowRun.for_session(
                identity=WorkflowRunIdentity(workflow_run_id=run_id, name=name),
                process=WorkflowRuntimeProcess(proc),  # type: ignore[arg-type]
                session=session,  # type: ignore[arg-type]
                push=self.push,
                gate=RunGate(),
            )
        )
        return proc

    def pushed(self, run_id: str = "wf_1") -> list[WorkflowEventRecord]:
        return [
            c.args[0]
            for c in self.push.workflow_event.call_args_list
            if c.args[0].workflow_run_id == run_id
        ]


async def _until(condition, *, seconds: float = 3.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    pytest.fail("condition not reached")


def _the_first_32_minutes(proc: _Process) -> None:
    """What the customer's run had said before the second client attached."""
    proc.stdout.feed(
        _line(
            "workflow_started",
            {"name": "nightly", "session_id": "s-1", "args": {"branch": "main"}},
            seq=0,
            ts=T0,
        ),
        _line("phase_started", {"phase_id": "phase_1", "title": "Prepare"}, seq=1, ts=T0 + 10),
        _line("log", {"phase_id": "phase_1", "text": "cloning main"}, seq=2, ts=T0 + 20),
        _line(
            "agent_started",
            {
                "id": "req_a",
                "label": "triage",
                "agent": "reviewer",
                "phase_id": "phase_1",
                "prompt_preview": "Triage the failures",
            },
            seq=3,
            ts=T0 + 30,
        ),
    )


# ── The customer's late attach ─────────────────────────────────────


async def test_a_client_that_attaches_32_minutes_in_reads_the_phase_and_the_call_already_going() -> (
    None
):
    rig, session = _Rig(), _Session()
    proc = rig.start(session)
    _the_first_32_minutes(proc)
    await _until(lambda: len(rig.pushed()) == 4)

    # 32 minutes later a second client opens the session: it never saw a push.
    run = rig.runner.read_run(session=session, workflow_run_id="wf_1")  # type: ignore[arg-type]

    assert (run.name, run.state, run.current_phase) == ("nightly", "running", "Prepare")
    assert run.args == {"branch": "main"}
    assert run.started_at == T0
    assert run.ended_at is None
    assert [(p.title, p.state) for p in run.phases] == [("Prepare", "running")]
    [call] = run.agent_calls
    assert (call.id, call.label, call.agent, call.state, call.phase_id) == (
        "req_a",
        "triage",
        "reviewer",
        "running",
        "phase_1",
    )
    assert call.started_at == T0 + 30
    assert call.prompt_preview == "Triage the failures"
    assert [line.text for line in run.logs] == ["cloning main"]
    assert run.last_seq == 4

    [listed] = rig.runner.list_runs(session=session)  # type: ignore[arg-type]
    assert (listed.workflow_run_id, listed.name, listed.state) == ("wf_1", "nightly", "running")
    assert (listed.started_at, listed.ended_at, listed.last_seq) == (T0, None, 4)

    # It follows on from where the report stopped: only what comes next, once.
    proc.stdout.feed(
        _line(
            "agent_completed",
            {
                "id": "req_a",
                "label": "triage",
                "status": "completed",
                "duration_ms": 32 * MINUTE,
                "result": "3 flaky",
                "result_length": 7,
                "result_truncated": False,
            },
            seq=5,
            ts=T0 + 32 * MINUTE,
        ),
        _line(
            "phase_completed",
            {"phase_id": "phase_1", "title": "Prepare", "status": "completed", "duration_ms": 5},
            seq=6,
            ts=T0 + 32 * MINUTE + 5,
        ),
        _line(
            "workflow_completed",
            {"status": "completed", "duration_ms": 32 * MINUTE + 9, "result": {"flaky": 3}},
            seq=7,
            ts=T0 + 32 * MINUTE + 9,
        ),
    )
    await _until(lambda: len(rig.pushed()) == 7)
    later = [record for record in rig.pushed() if record.run_seq > run.last_seq]
    assert [r.type for r in later] == ["agent_completed", "phase_completed", "workflow_completed"]

    page = rig.runner.read_events(
        session=session,  # type: ignore[arg-type]
        request=WorkflowEventsRequest(workflow_run_id="wf_1", since=run.last_seq),
    )
    assert page.events == later
    assert (page.state, page.last_seq, page.more) == ("completed", 7, False)


async def test_every_record_is_numbered_from_one_with_no_gap_the_end_igni_adds_included() -> None:
    """The runtime's own ``seq`` skips the ``agent_request`` lines and is ``-1`` for the
    end igni adds itself, so it cannot say what a client missed; ``run_seq`` can."""
    rig, session = _Rig(), _Session()
    proc = rig.start(session)
    proc.stdout.feed(
        _line("workflow_started", {"name": "nightly"}, seq=0, ts=T0),
        _line("agent_started", {"id": "req_a", "label": "a"}, seq=1, ts=T0 + 1),
        _line("agent_request", {"id": "req_a", "prompt": "go"}, seq=2, ts=T0 + 1),
    )
    await _until(lambda: len(proc.stdin.lines) == 1)
    proc.stdout.feed(_line("agent_completed", {"id": "req_a", "status": "completed"}, 3, T0 + 2))
    await _until(lambda: len(rig.pushed()) == 3)
    proc.exit(0)
    await _until(lambda: "wf_1" not in rig.registry)

    pushed = rig.pushed()
    assert [r.seq for r in pushed] == [0, 1, 3, -1]
    assert [r.run_seq for r in pushed] == [1, 2, 3, 4]
    logged = [e.payload for e in session.event_log]
    assert logged == pushed, "the log keeps exactly what every window was sent"


async def test_each_push_is_addressed_to_the_run_s_session_though_the_backend_moved_on() -> None:
    """A window that started a run and then opened another chat moved its backend's
    session; the run's pushes were stamped with the new chat's id, so a client
    following the run's own session lost them."""
    sent: list[Any] = []

    class _Transport:
        async def send(self, message: Any) -> None:
            sent.append(message)

    backend = SimpleNamespace(session_id="s-1")
    push = PushNotificationBridge(
        transport=SessionStampingTransport(_Transport(), backend),  # type: ignore[arg-type]
        loop=asyncio.get_running_loop(),
        queue=[],
    )
    session = _Session("s-1")
    registry = WorkflowRunRegistry(tasks=BackgroundTasks.shared())
    proc = _Process()
    registry.admit(
        WorkflowRun.for_session(
            identity=WorkflowRunIdentity(workflow_run_id="wf_1", name="nightly"),
            process=WorkflowRuntimeProcess(proc),  # type: ignore[arg-type]
            session=session,  # type: ignore[arg-type]
            push=push,
            gate=RunGate(),
        )
    )
    backend.session_id = "s-2"  # the window opened another chat
    proc.stdout.feed(_line("phase_started", {"phase_id": "p", "title": "Build"}, seq=0, ts=T0))
    await _until(lambda: bool(sent))

    [message] = sent
    assert message.channel == "workflow_event"
    assert message.session_id == "s-1"
    assert message.payload["run_seq"] == 1
    proc.exit(0)
    await _until(lambda: "wf_1" not in registry)


# ── Reading ended, interrupted and earlier runs ────────────────────


async def test_an_ended_run_is_read_from_the_session_s_log_with_its_result() -> None:
    rig, session = _Rig(), _Session()
    proc = rig.start(session)
    proc.stdout.feed(
        _line("workflow_started", {"args": {"n": 1}}, seq=0, ts=T0),
        _line(
            "workflow_completed",
            {"status": "completed", "duration_ms": 42, "result": {"ok": True}},
            seq=1,
            ts=T0 + 42,
        ),
    )
    proc.exit(0)
    await _until(lambda: "wf_1" not in rig.registry)

    run = rig.runner.read_run(session=session, workflow_run_id="wf_1")  # type: ignore[arg-type]

    assert (run.state, run.result, run.error) == ("completed", {"ok": True}, "")
    assert (run.started_at, run.ended_at, run.duration_ms) == (T0, T0 + 42, 42)
    assert run.current_phase is None


async def test_a_failed_and_a_cancelled_run_say_so() -> None:
    rig, session = _Rig(), _Session()
    failed = rig.start(session, run_id="wf_f")
    failed.stdout.feed(
        _line("workflow_started", {}, seq=0, ts=T0, run_id="wf_f"),
        _line(
            "workflow_failed", {"error": "boom", "duration_ms": 3}, seq=1, ts=T0 + 3, run_id="wf_f"
        ),
    )
    failed.exit(1)
    cancelled = rig.start(session, run_id="wf_c")
    cancelled.stdout.feed(
        _line("workflow_started", {}, seq=0, ts=T0 + 5, run_id="wf_c"),
        _line("workflow_completed", {"status": "cancelled"}, seq=1, ts=T0 + 9, run_id="wf_c"),
    )
    cancelled.exit(0)
    await _until(lambda: len(rig.registry) == 0)

    first = rig.runner.read_run(session=session, workflow_run_id="wf_f")  # type: ignore[arg-type]
    second = rig.runner.read_run(session=session, workflow_run_id="wf_c")  # type: ignore[arg-type]

    assert (first.state, first.error) == ("failed", "boom")
    assert (second.state, second.result, second.duration_ms) == ("cancelled", None, 4)


async def test_a_run_asked_to_stop_reads_as_cancelling_until_it_ends() -> None:
    rig, session = _Rig(), _Session()
    proc = rig.start(session)
    proc.stdout.feed(_line("workflow_started", {}, seq=0, ts=T0))
    await _until(lambda: len(rig.pushed()) == 1)
    proc.terminate = lambda: None  # type: ignore[method-assign]  # it takes its time to stop

    stopping = asyncio.create_task(rig.runner.cancel("wf_1"))
    await _until(lambda: bool(proc.stdin.lines))

    run = rig.runner.read_run(session=session, workflow_run_id="wf_1")  # type: ignore[arg-type]
    assert run.state == "cancelling"
    proc.exit(-15)
    await stopping
    await _until(lambda: "wf_1" not in rig.registry)
    after = rig.runner.read_run(session=session, workflow_run_id="wf_1")  # type: ignore[arg-type]
    assert after.state == "cancelled"


def _logged(session: _Session, records: list[WorkflowEventRecord]) -> None:
    for record in records:
        session.event_log_store.record(WorkflowEventDraft(payload=record))


def _record(type_: str, ts: int, run_id: str = "wf_old", **payload: Any) -> WorkflowEventRecord:
    return WorkflowEventRecord(
        workflow_run_id=run_id, name="nightly", ts=ts, seq=0, type=type_, payload=payload
    )


async def test_a_run_whose_igni_stopped_before_it_ended_reads_as_interrupted() -> None:
    session = _Session()
    _logged(
        session,
        [
            _record("workflow_started", T0).model_copy(update={"run_seq": 1}),
            _record("phase_started", T0 + 1, phase_id="p", title="Build").model_copy(
                update={"run_seq": 2}
            ),
        ],
    )

    run = _Rig().runner.read_run(session=session, workflow_run_id="wf_old")  # type: ignore[arg-type]

    assert run.state == "interrupted"
    assert (run.ended_at, run.current_phase, run.last_seq) == (None, None, 2)


async def test_a_run_an_older_igni_logged_without_numbers_is_numbered_in_order() -> None:
    session = _Session()
    _logged(session, [_record("workflow_started", T0), _record("log", T0 + 1, text="hi")])

    page = _Rig().runner.read_events(
        session=session,  # type: ignore[arg-type]
        request=WorkflowEventsRequest(workflow_run_id="wf_old", since=1),
    )

    assert [(e.type, e.run_seq) for e in page.events] == [("log", 2)]
    assert page.last_seq == 2


async def test_events_come_back_a_page_at_a_time(monkeypatch) -> None:
    monkeypatch.setattr(workflow_run_reader, "EVENTS_PER_PAGE", 2)
    session = _Session()
    _logged(
        session,
        [
            _record("log", T0 + i, text=str(i)).model_copy(update={"run_seq": i + 1})
            for i in range(5)
        ],
    )
    runner = _Rig().runner

    first = runner.read_events(
        session=session,  # type: ignore[arg-type]
        request=WorkflowEventsRequest(workflow_run_id="wf_old", since=0),
    )
    second = runner.read_events(
        session=session,  # type: ignore[arg-type]
        request=WorkflowEventsRequest(workflow_run_id="wf_old", since=2),
    )
    last = runner.read_events(
        session=session,  # type: ignore[arg-type]
        request=WorkflowEventsRequest(workflow_run_id="wf_old", since=4),
    )

    assert ([e.run_seq for e in first.events], first.more) == ([1, 2], True)
    assert ([e.run_seq for e in second.events], second.more) == ([3, 4], True)
    assert ([e.run_seq for e in last.events], last.more) == ([5], False)
    assert first.last_seq == second.last_seq == last.last_seq == 5


async def test_a_run_just_started_is_listed_and_read_before_its_first_event() -> None:
    rig, session = _Rig(), _Session()
    proc = rig.start(session)

    run = rig.runner.read_run(session=session, workflow_run_id="wf_1")  # type: ignore[arg-type]
    page = rig.runner.read_events(
        session=session,  # type: ignore[arg-type]
        request=WorkflowEventsRequest(workflow_run_id="wf_1"),
    )

    assert (run.name, run.state, run.last_seq) == ("nightly", "running", 0)
    assert run.started_at > 0
    assert (page.events, page.state, page.last_seq) == ([], "running", 0)
    proc.exit(0)
    await _until(lambda: "wf_1" not in rig.registry)


async def test_the_list_is_newest_first_and_holds_this_session_s_runs_alone() -> None:
    rig, session, other = _Rig(), _Session("s-1"), _Session("s-2")
    _logged(
        session,
        [
            _record("workflow_started", T0 + i * MINUTE, run_id=f"wf_{i}").model_copy(
                update={"run_seq": 1}
            )
            for i in range(3)
        ],
    )
    elsewhere = rig.start(other, run_id="wf_other")  # another chat's live run

    listed = rig.runner.list_runs(session=session)  # type: ignore[arg-type]

    assert [r.workflow_run_id for r in listed] == ["wf_2", "wf_1", "wf_0"]
    with pytest.raises(WorkflowRunNotFoundError):
        rig.runner.read_run(session=session, workflow_run_id="wf_other")  # type: ignore[arg-type]
    elsewhere.exit(0)
    await _until(lambda: len(rig.registry) == 0)


# ── Bounded retention ──────────────────────────────────────────────


async def test_a_run_keeps_its_first_log_lines_and_pushes_the_rest_unkept(monkeypatch) -> None:
    """A workflow that logs in a loop must not grow the session's log without end."""
    monkeypatch.setattr(workflow_run, "LOG_LINES_KEPT", 2)
    rig, session = _Rig(), _Session()
    proc = rig.start(session)
    proc.stdout.feed(
        *(_line("log", {"text": f"line {i}"}, seq=i, ts=T0 + i) for i in range(4)),
        _line("phase_started", {"phase_id": "p", "title": "After"}, seq=4, ts=T0 + 4),
    )
    await _until(lambda: len(rig.pushed()) == 5)
    proc.exit(0)
    await _until(lambda: "wf_1" not in rig.registry)

    kept = [e.payload for e in session.event_log]
    assert [(r.type, r.run_seq) for r in kept] == [
        ("log", 1),
        ("log", 2),
        ("phase_started", 3),
        ("workflow_completed", 4),
    ]
    assert [r.run_seq for r in rig.pushed()] == [1, 2, 0, 0, 3, 4], (
        "the windows watching still see every line; the unkept ones carry no number"
    )
    page = rig.runner.read_events(
        session=session,  # type: ignore[arg-type]
        request=WorkflowEventsRequest(workflow_run_id="wf_1"),
    )
    assert [r.run_seq for r in page.events] == [1, 2, 3, 4]


async def test_a_session_keeps_its_newest_runs_and_never_drops_a_live_one() -> None:
    session = _Session()
    _logged(
        session,
        [
            _record("workflow_started", T0 + i, run_id=f"wf_{i}").model_copy(update={"run_seq": 1})
            for i in range(5)
        ],
    )

    dropped = WorkflowRunRetention(kept=3).make_room(session, live={"wf_0"})  # type: ignore[arg-type]

    ids = [e.payload.workflow_run_id for e in session.event_log]
    assert dropped == ["wf_1", "wf_2", "wf_3"]
    assert ids == ["wf_0", "wf_4"], "room for a third: the oldest ended runs go, the live one stays"


async def test_starting_a_run_makes_room_in_the_session_s_log(tmp_path) -> None:
    session = _Session()
    _logged(
        session,
        [
            _record("workflow_started", T0 + i, run_id=f"wf_{i}").model_copy(update={"run_seq": 1})
            for i in range(60)
        ],
    )
    proc = _Process()
    runtime = MagicMock()
    runtime.preflight.return_value = None
    runtime.start = AsyncMock(return_value=WorkflowRuntimeProcess(proc))  # type: ignore[arg-type]
    discovery = MagicMock()
    discovery.resolve = AsyncMock(return_value=MagicMock())
    registry = WorkflowRunRegistry(tasks=BackgroundTasks.shared())
    runner = WorkflowRunner(
        discovery=discovery, runtime=runtime, push=MagicMock(), registry=registry, gate=RunGate()
    )

    started = await runner.run(request=WorkflowRunRequest(name="nightly"), session=session)  # type: ignore[arg-type]

    listed = runner.list_runs(session=session)  # type: ignore[arg-type]
    assert len(listed) == 50
    assert listed[0].workflow_run_id == started.workflow_run_id
    assert "wf_10" not in [r.workflow_run_id for r in listed]
    proc.exit(0)
    await _until(lambda: len(registry) == 0)


# ── Through the RPC table ──────────────────────────────────────────


def _table(session: _Session, tmp_path) -> dict[str, Any]:
    backend = SimpleNamespace(
        project_dir=tmp_path, session=session, supervisor=ProcessSupervisor(), gate=RunGate()
    )
    return RpcRouter(backend=backend, login=MagicMock(), push=MagicMock()).build_table()  # type: ignore[arg-type]


async def test_the_three_reads_answer_through_the_rpc_table(tmp_path) -> None:
    session = _Session()
    _logged(
        session,
        [
            _record("workflow_started", T0, args={"x": 1}).model_copy(update={"run_seq": 1}),
            _record("workflow_completed", T0 + 5, status="completed", result=7).model_copy(
                update={"run_seq": 2}
            ),
        ],
    )
    table = _table(session, tmp_path)

    run = await table[RpcMethod.GET_WORKFLOW_RUN](
        {"workflow_run_id": "wf_old", "session_id": "s-1"}
    )
    runs = await table[RpcMethod.LIST_WORKFLOW_RUNS]({})
    page = await table[RpcMethod.LIST_WORKFLOW_EVENTS]({"workflow_run_id": "wf_old", "since": 1})

    assert (run.state, run.args, run.result) == ("completed", {"x": 1}, 7)
    assert [r.workflow_run_id for r in runs] == ["wf_old"]
    assert [e.type for e in page.events] == ["workflow_completed"]


async def test_an_unknown_run_is_answered_not_found(tmp_path) -> None:
    table = _table(_Session(), tmp_path)

    with pytest.raises(LookupError) as caught:
        await table[RpcMethod.GET_WORKFLOW_RUN]({"workflow_run_id": "wf_nope"})
    with pytest.raises(LookupError):
        await table[RpcMethod.LIST_WORKFLOW_EVENTS]({"workflow_run_id": "wf_nope"})

    assert code_of(caught.value) is RpcErrorCode.NOT_FOUND
    assert "wf_nope" in str(caught.value)
