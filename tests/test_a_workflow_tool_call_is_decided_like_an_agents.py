"""``tool()`` is decided as an agent's call is, and ``agent()`` retries only what could succeed.

The bridge's decisions are checked against a stand-in session (its tools, its
permission evaluator, the person's answer and the audit); the runtime's own
side runs in a real ``node``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agno.tools.function import ToolResult
from agno.tools.toolkit import Toolkit

from igni_core.backend.schemas_workflow_events import (
    AgentResponseMessage,
    ToolRequestEvent,
    WorkflowRuntimeEventReader,
)
from igni_core.backend.workflow_runtime_process import RUNTIME_PATH
from igni_core.backend.workflow_tool_bridge import WorkflowToolBridge
from igni_core.core.config.permission_eval.schemas import PermissionDecision
from igni_core.core.shell_secrets.holder import ShellSecrets
from igni_core.core.shell_secrets.schemas import ShellSecret


class _Kit(Toolkit):
    def __init__(self, calls: list[dict[str, Any]], raises: Exception | None = None) -> None:
        super().__init__(name="mcp_isora")
        self._calls = calls
        self._raises = raises
        self.register(self.mcp_isora_controls)
        self.register(self.run_shell_command)

    async def mcp_isora_controls(self, status: str = "") -> ToolResult:
        self._calls.append({"status": status})
        if self._raises is not None:
            raise self._raises
        return ToolResult(content=f"A.8.2 {status} token-abc123")

    def run_shell_command(self, command: str) -> str:
        self._calls.append({"command": command})
        return "ran"


class _Evaluator:
    def __init__(self, decision: PermissionDecision) -> None:
        self.decision = decision
        self.mode = SimpleNamespace(value="default")
        self.asked: list[tuple[str, dict[str, Any]]] = []

    def evaluate_outcome(self, name: str, args: dict[str, Any]) -> Any:
        self.asked.append((name, args))
        return SimpleNamespace(decision=self.decision, reason="a rule says so", source="deny")


class _Audit:
    def __init__(self) -> None:
        self.entries: list[tuple[str, dict[str, Any]]] = []

    def ran(self, **kw: Any) -> None:
        self.entries.append(("ran", kw))

    def refused(self, **kw: Any) -> None:
        self.entries.append(("refused", kw))


class _Approval:
    def __init__(self, answer: bool | None) -> None:
        self.answer = answer
        self.asked: list[str] = []

    async def ask(self, tool: str, args: dict[str, Any], text: str, path: list[str]) -> bool | None:
        self.asked.append(tool)
        return self.answer


def _bridge(
    decision: PermissionDecision = PermissionDecision.ALLOW,
    *,
    answer: bool | None = True,
    raises: Exception | None = None,
    gate: str = "",
) -> tuple[WorkflowToolBridge, SimpleNamespace]:
    calls: list[dict[str, Any]] = []
    session = SimpleNamespace(
        main_team=SimpleNamespace(tools=[_Kit(calls, raises)]),
        permission_evaluator=_Evaluator(decision),
        tool_audit=_Audit(),
        approval=_Approval(answer),
        calls=calls,
    )
    return WorkflowToolBridge(session, SimpleNamespace(reason=gate)), session  # type: ignore[arg-type]


def _request(name: str = "mcp_isora_controls", **args: Any) -> ToolRequestEvent:
    line = json.dumps(
        {
            "ts": 1,
            "run_id": "wf_1",
            "seq": 3,
            "type": "tool_request",
            "payload": {"id": "tool_1", "name": name, "args": args, "label": "controls"},
        }
    )
    event = WorkflowRuntimeEventReader.parse(line)
    assert isinstance(event, ToolRequestEvent)
    return event


@pytest.fixture(autouse=True)
def _a_held_secret():
    ShellSecrets.replace([ShellSecret(name="ISORA_TOKEN", value="token-abc123")])
    yield
    ShellSecrets.replace([])


async def test_an_allowed_mcp_tool_runs_and_its_result_is_masked_and_audited() -> None:
    bridge, session = _bridge(PermissionDecision.ALLOW)

    reply = await bridge.answer(_request(status="open"))

    assert reply.ok and reply.result == "A.8.2 open [secret:ISORA_TOKEN]"
    assert session.calls == [{"status": "open"}]
    assert session.permission_evaluator.asked == [("mcp_isora_controls", {"status": "open"})]
    assert [kind for kind, _ in session.tool_audit.entries] == ["ran"]
    assert session.tool_audit.entries[0][1]["agent"] == "workflow"
    assert session.approval.asked == []


async def test_a_call_the_rules_refuse_never_runs_and_is_audited() -> None:
    bridge, session = _bridge(PermissionDecision.DENY)

    reply = await bridge.answer(_request())

    assert not reply.ok and not reply.retryable
    assert reply.error == "mcp_isora_controls was refused: a rule says so"
    assert session.calls == []
    assert [kind for kind, _ in session.tool_audit.entries] == ["refused"]


@pytest.mark.parametrize(
    ("answer", "ok", "error"),
    [
        (True, True, None),
        (False, False, "mcp_isora_controls was declined"),
        (None, False, "mcp_isora_controls needs an approval, and nobody can answer"),
    ],
)
async def test_a_call_the_rules_leave_open_is_asked_of_the_person(
    answer: bool | None, ok: bool, error: str | None
) -> None:
    bridge, session = _bridge(PermissionDecision.ASK, answer=answer)

    reply = await bridge.answer(_request())

    assert session.approval.asked == ["mcp_isora_controls"]
    assert (reply.ok, reply.error) == (ok, error)
    assert bool(session.calls) is ok


async def test_a_tool_that_is_an_agents_job_or_unknown_is_refused_unrun() -> None:
    bridge, session = _bridge()

    shell = await bridge.answer(_request("run_shell_command", command="rm -rf /"))
    ghost = await bridge.answer(_request("mcp_isora_missing"))

    assert "'run_shell_command' is for an agent" in str(shell.error)
    assert "no tool 'mcp_isora_missing'" in str(ghost.error)
    assert session.calls == [] and session.permission_evaluator.asked == []


async def test_a_shut_gate_refuses_before_anything_is_looked_at() -> None:
    bridge, session = _bridge(gate="the organisation stopped runs")

    reply = await bridge.answer(_request())

    assert reply.error == "the organisation stopped runs"
    assert session.calls == []


async def test_a_tool_that_fails_is_a_failure_a_retry_could_fix() -> None:
    bridge, session = _bridge(raises=ConnectionError("isora is down"))

    reply = await bridge.answer(_request())

    assert not reply.ok and reply.retryable
    assert reply.error == "mcp_isora_controls failed: isora is down"
    assert session.tool_audit.entries[0][1]["error_type"] == "ConnectionError"


def test_a_malformed_tool_request_is_answered_not_dropped() -> None:
    event = WorkflowRuntimeEventReader.parse(
        json.dumps(
            {
                "ts": 1,
                "run_id": "wf",
                "seq": 0,
                "type": "tool_request",
                "payload": {"id": "t1", "name": "", "args": "not a dict"},
            }
        )
    )
    assert isinstance(event, ToolRequestEvent)
    assert event.payload.id == "t1" and event.payload.rejected_because


async def test_a_malformed_request_gets_a_refusal() -> None:
    bridge, session = _bridge()
    event = WorkflowRuntimeEventReader.parse(
        json.dumps(
            {
                "ts": 1,
                "run_id": "w",
                "seq": 0,
                "type": "tool_request",
                "payload": {"id": "t", "name": ""},
            }
        )
    )
    assert isinstance(event, ToolRequestEvent)

    reply = await bridge.answer(event)

    assert reply.error is not None and reply.error.startswith("tool request invalid")
    assert session.calls == []


# ── The runtime's side, in a real node ──────────────────────────


async def _drive(tmp_path: Path, body: str, answer: Any) -> list[dict[str, Any]]:
    """Run ``body`` as a workflow; ``answer(event, n)`` replies to its n-th request."""
    script = tmp_path / "w.mjs"
    script.write_text(f'export const meta = {{ name: "w", description: "w" }}\n{body}')
    proc = await asyncio.create_subprocess_exec(
        "node",
        str(RUNTIME_PATH),
        str(script),
        "--retry-of",
        "wf_before",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(tmp_path),
    )
    assert proc.stdout is not None and proc.stdin is not None
    events: list[dict[str, Any]] = []
    asked = 0
    while line := await asyncio.wait_for(proc.stdout.readline(), 20):
        event = json.loads(line)
        events.append(event)
        if event["type"] in ("agent_request", "tool_request"):
            reply = answer(event, asked)
            asked += 1
            proc.stdin.write(json.dumps(reply).encode() + b"\n")
            await proc.stdin.drain()
    await asyncio.wait_for(proc.wait(), 20)
    return events


def _of(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [e for e in events if e["type"] == kind]


@pytest.mark.needs_node
async def test_an_agent_call_with_retries_is_tried_again_after_a_failure(tmp_path: Path) -> None:
    def answer(event: dict[str, Any], n: int) -> dict[str, Any]:
        rid = event["payload"]["id"]
        if n < 2:
            return AgentResponseMessage.failure(rid, "timed out").model_dump()
        return AgentResponseMessage.success(rid, "fine").model_dump()

    events = await _drive(
        tmp_path, 'return await agent("go", { label: "fetch", retries: 2 })\n', answer
    )

    assert _of(events, "workflow_completed")[0]["payload"]["result"] == "fine"
    assert [e["payload"]["label"] for e in _of(events, "agent_started")] == [
        "fetch",
        "fetch (retry 1)",
        "fetch (retry 2)",
    ]
    assert _of(events, "workflow_started")[0]["payload"]["retry_of"] == "wf_before"


@pytest.mark.needs_node
async def test_a_refused_agent_call_is_not_tried_again(tmp_path: Path) -> None:
    def answer(event: dict[str, Any], n: int) -> dict[str, Any]:
        return AgentResponseMessage.refusal(event["payload"]["id"], "declined").model_dump()

    events = await _drive(tmp_path, 'return await agent("go", { retries: 3 })\n', answer)

    assert len(_of(events, "agent_request")) == 1
    assert _of(events, "workflow_failed")[0]["payload"]["error"] == "declined"


@pytest.mark.needs_node
async def test_retries_run_out_and_then_the_call_fails(tmp_path: Path) -> None:
    def answer(event: dict[str, Any], n: int) -> dict[str, Any]:
        return AgentResponseMessage.failure(event["payload"]["id"], f"down {n}").model_dump()

    events = await _drive(tmp_path, 'return await agent("go", { retries: 1 })\n', answer)

    assert len(_of(events, "agent_request")) == 2
    assert _of(events, "workflow_failed")[0]["payload"]["error"] == "down 1"


@pytest.mark.needs_node
async def test_tool_sends_one_request_and_reads_its_answer(tmp_path: Path) -> None:
    def answer(event: dict[str, Any], n: int) -> dict[str, Any]:
        assert event["payload"]["name"] == "mcp_isora_controls"
        assert event["payload"]["args"] == {"status": "open"}
        return AgentResponseMessage.success(event["payload"]["id"], ["A.8.2"]).model_dump()

    events = await _drive(
        tmp_path, 'return await tool("mcp_isora_controls", { status: "open" })\n', answer
    )

    assert _of(events, "workflow_completed")[0]["payload"]["result"] == ["A.8.2"]
    (started,) = _of(events, "tool_started")
    (completed,) = _of(events, "tool_completed")
    assert (started["payload"]["name"], completed["payload"]["status"]) == (
        "mcp_isora_controls",
        "completed",
    )


@pytest.mark.needs_node
async def test_a_refused_tool_call_rejects_into_the_script(tmp_path: Path) -> None:
    def answer(event: dict[str, Any], n: int) -> dict[str, Any]:
        return AgentResponseMessage.refusal(event["payload"]["id"], "x was declined").model_dump()

    events = await _drive(
        tmp_path,
        'try { await tool("x") } catch (e) { return `caught: ${e.message}` }\n',
        answer,
    )

    assert _of(events, "workflow_completed")[0]["payload"]["result"] == "caught: x was declined"
    assert _of(events, "tool_completed")[0]["payload"]["status"] == "failed"


async def test_an_agent_call_that_timed_out_or_raised_may_be_tried_again() -> None:
    from igni_core.backend.schemas_workflow_events import AgentRequestEvent
    from igni_core.backend.workflow_agent_bridge import WorkflowAgentBridge

    class _Team:
        def __init__(self, behaviour: str) -> None:
            self.behaviour = behaviour

        async def arun(self, *args: Any, **kwargs: Any) -> Any:
            if self.behaviour == "slow":
                await asyncio.sleep(5)
            raise RuntimeError("provider down")

    def _request() -> AgentRequestEvent:
        event = WorkflowRuntimeEventReader.parse(
            json.dumps(
                {
                    "ts": 1,
                    "run_id": "wf",
                    "seq": 0,
                    "type": "agent_request",
                    "payload": {"id": "a1", "prompt": "go", "timeout_seconds": 0.05},
                }
            )
        )
        assert isinstance(event, AgentRequestEvent)
        return event

    for behaviour, words in (("slow", "timed out"), ("broken", "provider down")):
        session = SimpleNamespace(main_team=_Team(behaviour), session_id="s")
        bridge = WorkflowAgentBridge(session, SimpleNamespace(reason=""))  # type: ignore[arg-type]
        reply = await bridge.answer(_request())
        assert not reply.ok and reply.retryable and words in str(reply.error)
