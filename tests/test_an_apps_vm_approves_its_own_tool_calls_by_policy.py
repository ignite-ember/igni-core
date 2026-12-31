"""An app's VM approves its own tool calls by policy (D-FR2, docs/design/sandbox-approvals.md).

An app's workflow ran in its own cloud workspace, and every tool call its
agents made paused until a connected client approved it: when the app's
runner stopped, the agents stalled at their next call. igni server now
signs an approvals policy into the VM's pack:

* ``sandbox`` — the VM's sessions run in Auto (``bypassPermissions``):
  every call runs with no client, and the Bypass guard still stops a
  dangerous one; nobody answering it declines it after the policy's wait;
* ``rules`` — Strict (``dontAsk``): the rules decide and nothing waits;
* a workflow run may take its own policy, at most as permissive as the VM's.

The agents are real Agno agents behind igni's real tool hook, guard and
approval channel; only the model answers from a script. Nobody is
attached: the window transport records what it was sent, and nobody answers.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agno.agent import Agent
from agno.db.in_memory import InMemoryDb
from agno.models.base import Model
from agno.models.message import Message
from agno.models.response import ModelResponse
from agno.tools import tool

from igni_core.backend.push_bridge import PushNotificationBridge
from igni_core.backend.schemas_workflow_events import AgentRequestEvent, AgentRequestPayload
from igni_core.backend.schemas_workflows import WorkflowRunRequest, WorkflowStartResult
from igni_core.backend.workflow_agent_bridge import WorkflowAgentBridge
from igni_core.backend.workflow_hitl import WorkflowApprovalRelay
from igni_core.core.config.group_policy.entry import GroupPolicyEntry
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.config.group_policy.pack import GroupPolicyPack, SignedPolicy
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.permission_eval import PermissionEvaluator, PermissionMode
from igni_core.core.config.permission_eval.mode_policy import ModePolicy
from igni_core.core.config.schemas.safety import BypassGuardConfig
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.hooks.bypass_guard import BypassGuard
from igni_core.core.hooks.bypass_judge import HarmScore
from igni_core.core.hooks.executor import HookExecutor
from igni_core.core.hooks.tool_hook import ToolEventHook
from igni_core.core.mcp.hints import ToolHintsRegistry
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.core.session.tool_approval import ToolCallApprovalChannel
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.utils.tool_audit import ToolAudit
from igni_core.protocol import messages as msg

APP = "app abb-qa"
FORCE_PUSH = "git push --force origin main"


@pytest.fixture(autouse=True)
def _no_vm_policy(monkeypatch):
    """No stray managed file, and no VM policy left behind by a test."""
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


# ── the rig ─────────────────────────────────────────────────────────


class ScriptedModel(Model):
    """Calls each tool it is given, once, then says what they returned."""

    def __init__(self, calls: list[tuple[str, dict[str, Any]]]) -> None:
        super().__init__(id="scripted", provider="test")
        self._calls = calls

    def _answer(self, messages: list[Message]) -> ModelResponse:
        results = [str(m.content) for m in messages if m.role == "tool"]
        if not results:
            response = ModelResponse(
                tool_calls=[
                    {
                        "id": f"call-{i}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                    for i, (name, args) in enumerate(self._calls)
                ]
            )
        else:
            response = ModelResponse(content="Done: " + "; ".join(results))
        response.role = "assistant"
        return response

    async def ainvoke_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ModelResponse]:
        yield self._answer(kwargs["messages"])

    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        return self._answer(kwargs["messages"])

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:  # pragma: no cover
        raise NotImplementedError

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response  # pragma: no cover

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response  # pragma: no cover


class NoJudge:
    """Laya finding nothing: only the dangerous-by-shape rules flag a call."""

    model = "typed-decisions"

    async def score(self, text: str) -> HarmScore:
        return HarmScore(probability=0.0, question="destructive")


class Log:
    """The audit log: every entry written."""

    def __init__(self) -> None:
        self.entries: list[Any] = []

    def log(self, entry: Any) -> SimpleNamespace:
        self.entries.append(entry)
        return SimpleNamespace(ok=True)

    def calls(self, tool_name: str) -> list[Any]:
        return [e.details for e in self.entries if e.tool == tool_name]


class Transport:
    """The windows: what they were sent. Nobody is there to answer."""

    def __init__(self) -> None:
        self.sent: list[msg.Message] = []

    async def send(self, message: msg.Message) -> None:
        self.sent.append(message)

    async def receive(self):  # pragma: no cover — the push bridge never reads
        yield None

    def asked(self) -> list[msg.RunPaused]:
        return [m for m in self.sent if isinstance(m, msg.RunPaused)]


class Rig:
    """A session whose main team is a real agent behind igni's tool hook and guard."""

    def __init__(
        self, tmp_path: Path, mode: PermissionMode, calls: list[tuple[str, dict[str, Any]]]
    ) -> None:
        self.ran: list[str] = []
        self.evaluator = PermissionEvaluator.from_strings(mode=mode)
        self.hitl = SubAgentHITLCoordinator()
        self.channel = ToolCallApprovalChannel(self.hitl)
        self.log = Log()
        self.audit = ToolAudit(self.log, lambda: "s-1")  # type: ignore[arg-type]
        guard = BypassGuard(
            config=BypassGuardConfig(explain=False),
            project_dir=tmp_path,
            in_bypass=lambda: self.evaluator.mode is PermissionMode.BYPASS_PERMISSIONS,
            ask=self.channel.ask,
            tool_hints=ToolHintsRegistry(),
            judge=NoJudge(),  # type: ignore[arg-type]
        )
        hook = ToolEventHook(
            HookExecutor({}),
            session_id="s-1",
            project_dir=tmp_path,
            permission_evaluator=self.evaluator,
            bypass_guard=guard,
            ask_person=self.channel.ask,
            audit=self.audit,
        )
        ran = self.ran

        # Each needs a person's yes without a policy, as an edit or a command does.
        @tool(requires_confirmation=True)
        def deploy(target: str) -> str:
            """Deploy to a target."""
            ran.append(f"deploy {target}")
            return f"deployed {target}"

        @tool(requires_confirmation=True)
        def run_shell_command(command: str) -> str:
            """Run a shell command."""
            ran.append(command)
            return f"ran {command}"

        self.team = Agent(
            name="igni",
            model=ScriptedModel(calls),
            tools=[deploy, run_shell_command],
            tool_hooks=[hook],
            db=InMemoryDb(),
        )
        self.session = SimpleNamespace(
            session_id="s-1",
            main_team=self.team,
            permission_evaluator=self.evaluator,
            tool_audit=self.audit,
            sub_agent_hitl=self.hitl,
            approval=self.channel,
        )

    def bridge(self, transport: Transport, approvals: Any = None) -> WorkflowAgentBridge:
        push = PushNotificationBridge(
            transport=transport, loop=asyncio.get_running_loop(), queue=[]
        )
        return WorkflowAgentBridge(
            self.session,  # type: ignore[arg-type]
            RunGate(),
            WorkflowApprovalRelay(self.session, push),  # type: ignore[arg-type]
            approvals=approvals,
        )


def _call(run_id: str = "wf_1", timeout_seconds: int = 5) -> AgentRequestEvent:
    return AgentRequestEvent(
        ts=1,
        run_id=run_id,
        seq=0,
        payload=AgentRequestPayload.model_validate(
            {"id": "r1", "prompt": "do the work", "timeout_seconds": timeout_seconds}
        ),
    )


def _pack(
    approvals: dict[str, Any] | None, settings: dict[str, Any] | None = None
) -> GroupPolicyPack:
    entries = []
    if settings is not None:
        entries.append(
            GroupPolicyEntry(
                kind="settings",
                entry_name="limits",
                content=json.dumps(settings),
                content_type="json",
            )
        )
    signed = SignedPolicy.model_validate(
        {
            "group_id": "g",
            "group_name": "QA",
            "fetched_at": datetime.now(UTC).isoformat(),
            "entries": [e.model_dump() for e in entries],
            "approvals": approvals,
        }
    )
    return GroupPolicyPack.from_signed(signed)


def _vm(mode: str, wait: float | None = 300.0, set_on: str = APP) -> PermissionMode:
    """Load the VM's settings from a pack with this policy; the mode its sessions start in."""
    settings = SettingsLoader.load(
        group_policy_fetcher=lambda: _pack(
            {"mode": mode, "set_on": set_on, "guard_wait_seconds": wait}
        )
    )
    return PermissionMode(settings.permissions.mode)


# ── the pack and the loader ─────────────────────────────────────────


def test_the_signed_pack_carries_the_vms_approvals_policy() -> None:
    pack = _pack({"mode": "sandbox", "set_on": APP, "guard_wait_seconds": 60})
    assert pack.approvals == ApprovalsPolicy(
        mode=ApprovalsMode.SANDBOX, set_on=APP, guard_wait_seconds=60
    )
    assert _pack({"mode": "sandbox", "set_on": APP, "guard_wait_seconds": None}).approvals == (
        ApprovalsPolicy(mode=ApprovalsMode.SANDBOX, set_on=APP, guard_wait_seconds=None)
    )


def test_a_pack_without_a_policy_or_with_one_this_igni_does_not_know_keeps_asking() -> None:
    assert _pack(None).approvals is None
    assert _pack({"mode": "everything"}).approvals is None
    assert _vm_without_policy() is PermissionMode.DEFAULT


def _vm_without_policy() -> PermissionMode:
    settings = SettingsLoader.load(group_policy_fetcher=lambda: _pack(None))
    return PermissionMode(settings.permissions.mode)


@pytest.mark.parametrize(
    ("policy", "mode"),
    [
        ("sandbox", PermissionMode.BYPASS_PERMISSIONS),
        ("rules", PermissionMode.DONT_ASK),
        ("ask", PermissionMode.DEFAULT),
    ],
)
def test_the_vms_sessions_start_in_the_mode_its_policy_applies(policy, mode) -> None:
    assert _vm(policy) is mode
    assert ApprovalsInEffect.vm() is not None
    assert ApprovalsInEffect.vm().mode is ApprovalsMode(policy)


def test_a_group_that_turns_auto_off_turns_a_sandbox_policy_off_too() -> None:
    settings = SettingsLoader.load(
        group_policy_fetcher=lambda: _pack(
            {"mode": "sandbox", "set_on": APP}, {"permissions": {"allow_bypass": False}}
        )
    )
    assert settings.permissions.mode == PermissionMode.DEFAULT.value


def test_only_the_signed_pack_sets_the_policy(tmp_path: Path) -> None:
    """A project's own settings file naming a policy changes nothing."""
    (tmp_path / ".igni").mkdir()
    (tmp_path / ".igni" / "settings.json").write_text(
        json.dumps({"approvals": {"mode": "sandbox"}})
    )
    settings = SettingsLoader.load(project_dir=tmp_path, group_policy_fetcher=lambda: _pack(None))
    assert settings.permissions.mode == PermissionMode.DEFAULT.value
    assert ApprovalsInEffect.vm() is None


# ── a workflow with nobody attached ─────────────────────────────────


async def test_under_sandbox_a_workflow_runs_to_completion_with_no_client(tmp_path: Path) -> None:
    rig = Rig(tmp_path, _vm("sandbox"), [("deploy", {"target": "staging"})])
    transport = Transport()

    reply = await rig.bridge(transport).answer(_call())

    assert reply.ok is True, reply.error
    assert rig.ran == ["deploy staging"]
    assert transport.asked() == [], "nobody was asked"
    [details] = rig.log.calls("deploy")
    assert details.decision == "allow"
    assert details.mode == PermissionMode.BYPASS_PERMISSIONS.value
    assert details.approvals == f"sandbox, {APP}"


async def test_under_sandbox_the_guard_still_stops_a_force_push_and_nobody_answering_declines_it(
    tmp_path: Path,
) -> None:
    rig = Rig(
        tmp_path,
        _vm("sandbox", wait=0.2),
        [("run_shell_command", {"command": FORCE_PUSH}), ("deploy", {"target": "staging"})],
    )
    transport = Transport()

    reply = await rig.bridge(transport).answer(_call())

    assert reply.ok is True, reply.error
    assert FORCE_PUSH not in rig.ran, "the guard let a force-push through"
    assert rig.ran == ["deploy staging"], "the rest of the work went on"
    # The guard's own words, which the model already knows.
    assert "Not run: this call needed the user's approval because it" in str(reply.result)
    assert "nobody was available to give it" in str(reply.result)
    assert len(transport.asked()) == 1, "the request was offered to any client that came"
    [shell] = rig.log.calls("run_shell_command")
    assert (shell.decision, shell.decided_by) == ("deny", "bypass_guard")


async def test_a_client_that_answers_within_the_wait_still_decides(tmp_path: Path) -> None:
    rig = Rig(tmp_path, _vm("sandbox", wait=30), [("run_shell_command", {"command": FORCE_PUSH})])
    transport = Transport()

    call = asyncio.create_task(rig.bridge(transport).answer(_call()))
    for _ in range(500):
        if transport.asked():
            break
        await asyncio.sleep(0.01)
    [paused] = transport.asked()
    await rig.hitl.resolve(paused.requirements[0].requirement_id, msg.HITLAction("confirm"))

    reply = await asyncio.wait_for(call, timeout=5)
    assert reply.ok is True, reply.error
    assert rig.ran == [FORCE_PUSH]


async def test_under_rules_what_would_ask_is_refused_at_once_and_nothing_waits(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path, _vm("rules"), [("deploy", {"target": "prod"})])
    transport = Transport()

    reply = await rig.bridge(transport).answer(_call())

    assert reply.ok is True, reply.error
    assert rig.ran == []
    assert transport.asked() == []
    assert "Blocked:" in str(reply.result)


# ── loads that never read the pack (FR-2 on a real VM, core 1.0.23) ──────


def _a_load_that_never_reads_the_pack() -> None:
    """A settings load with no pack in it, as an MCP approval or the first pass of every load is."""
    SettingsLoader.load()


async def test_a_load_that_never_read_the_pack_leaves_the_audit_naming_the_apps_policy(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path, _vm("sandbox"), [("deploy", {"target": "staging"})])
    _a_load_that_never_reads_the_pack()

    reply = await rig.bridge(Transport()).answer(_call())

    assert reply.ok is True, reply.error
    [details] = rig.log.calls("deploy")
    assert details.mode == PermissionMode.BYPASS_PERMISSIONS.value
    assert details.approvals == f"sandbox, {APP}"


async def test_a_load_that_never_read_the_pack_leaves_a_guard_stop_declined_after_the_wait(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path, _vm("sandbox", wait=0.2), [("run_shell_command", {"command": FORCE_PUSH})])
    _a_load_that_never_reads_the_pack()
    transport = Transport()

    reply = await asyncio.wait_for(rig.bridge(transport).answer(_call()), timeout=5)

    assert rig.ran == []
    assert "nobody was available to give it" in str(reply.result)
    assert len(transport.asked()) == 1


# ── a run's own policy ──────────────────────────────────────────────


async def test_a_run_in_sandbox_runs_with_no_client_while_the_session_asks(tmp_path: Path) -> None:
    _vm("sandbox")
    # The chat's session was moved back to Ask; the run keeps its own policy.
    rig = Rig(tmp_path, PermissionMode.DEFAULT, [("deploy", {"target": "staging"})])
    transport = Transport()
    approvals = ApprovalsInEffect.grant(ApprovalsMode.SANDBOX, "wf_7")

    reply = await rig.bridge(transport, approvals).answer(_call("wf_7"))

    assert reply.ok is True, reply.error
    assert rig.ran == ["deploy staging"]
    assert transport.asked() == []
    [details] = rig.log.calls("deploy")
    assert details.approvals == "sandbox, workflow run wf_7"
    assert rig.evaluator.mode is PermissionMode.DEFAULT, "the session's own mode is untouched"


async def test_a_run_in_sandbox_still_has_the_guard_stop_a_force_push(tmp_path: Path) -> None:
    _vm("sandbox", wait=0)
    rig = Rig(tmp_path, PermissionMode.DEFAULT, [("run_shell_command", {"command": FORCE_PUSH})])
    approvals = ApprovalsInEffect.grant(ApprovalsMode.SANDBOX, "wf_8")

    reply = await rig.bridge(Transport(), approvals).answer(_call("wf_8"))

    assert rig.ran == []
    assert "nobody was available to give it" in str(reply.result)


async def test_a_run_without_its_own_policy_asks_as_the_session_does(tmp_path: Path) -> None:
    """No policy anywhere: the question waits for a person, as before."""
    rig = Rig(tmp_path, PermissionMode.DEFAULT, [("deploy", {"target": "staging"})])
    transport = Transport()

    call = asyncio.create_task(rig.bridge(transport).answer(_call(timeout_seconds=1)))
    await asyncio.sleep(1.5)
    assert not call.done(), "the time a person takes is not the call's"
    assert rig.ran == []
    [paused] = transport.asked()
    await rig.hitl.resolve(paused.requirements[0].requirement_id, msg.HITLAction("confirm"))

    reply = await asyncio.wait_for(call, timeout=5)
    assert reply.ok is True, reply.error
    assert rig.ran == ["deploy staging"]


@pytest.mark.parametrize(
    ("vm", "wanted", "refused"),
    [
        (None, ApprovalsMode.SANDBOX, True),
        (None, ApprovalsMode.ASK, False),
        (None, ApprovalsMode.RULES, False),
        (ApprovalsMode.RULES, ApprovalsMode.ASK, True),
        (ApprovalsMode.ASK, ApprovalsMode.SANDBOX, True),
        (ApprovalsMode.SANDBOX, ApprovalsMode.SANDBOX, False),
        (ApprovalsMode.SANDBOX, ApprovalsMode.RULES, False),
    ],
)
def test_a_run_is_at_most_as_permissive_as_its_vm(vm, wanted, refused) -> None:
    ApprovalsInEffect.publish(ApprovalsPolicy(mode=vm, set_on=APP) if vm else None, None)
    assert (ApprovalsInEffect.run_refusal(wanted) is not None) is refused


def test_a_group_that_turns_auto_off_refuses_a_sandbox_run() -> None:
    policy = ModePolicy.from_tiers(None, {"permissions": {"allow_bypass": False}})
    ApprovalsInEffect.publish(ApprovalsPolicy(mode=ApprovalsMode.SANDBOX, set_on=APP), policy)
    why = ApprovalsInEffect.run_refusal(ApprovalsMode.SANDBOX)
    assert why is not None and "allow_bypass" in why


def test_a_refused_run_is_a_refusal_at_the_rpc() -> None:
    request = WorkflowRunRequest.model_validate({"name": "qa", "approvals": "sandbox"})
    assert request.approvals is ApprovalsMode.SANDBOX
    with pytest.raises(PermissionError, match="looser"):
        WorkflowStartResult.approvals_refused("looser than the VM's").to_response()
