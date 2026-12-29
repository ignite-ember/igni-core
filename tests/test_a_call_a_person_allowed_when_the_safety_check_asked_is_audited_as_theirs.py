"""A call Bypass mode's last check put to a person, who allowed it, is the person's in the audit.

Bypass (Auto) lets a call through the permission evaluator, and its last
check (``core/hooks/bypass_guard.py``) then puts a possibly harmful one to
a person: in igni's window, or on an approver's phone when the pack turns
``approvals.remote`` on (CORE-8). The audit wrote such a call as decided by
``mode`` — "bypassPermissions mode auto-allowed run_shell_command" — though
the mode only let it reach the check, and a person decided it runs. Seen
live: a scheduled run's ``rm -r`` of a folder outside its project, approved
on another person's iPad with Face ID, audited as Auto mode's.

Each test drives the real guard, with its rules alone, through the real
chain a call takes — the main agent's :class:`ToolEventHook`, or a
sub-agent's hooks under Agno's ``FunctionCall`` — with a real
:class:`AuditLogger` writing to a file, and reads the line back. The path
the check flagged is an argument: it never reaches the line.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from agno.tools.function import Function, FunctionCall

from igni_core.core.agents.builder import AgentBuilder
from igni_core.core.agents.schemas import AgentBuildContext, AgentDefinition
from igni_core.core.config.permission_eval import PermissionEvaluator
from igni_core.core.config.schemas.safety import BypassGuardConfig
from igni_core.core.config.settings import Settings
from igni_core.core.hooks.bypass_fallback import RulesOnlyFallback
from igni_core.core.hooks.bypass_guard import BypassGuard
from igni_core.core.hooks.bypass_judge import HarmScore
from igni_core.core.hooks.executor import HookExecutor
from igni_core.core.hooks.permission.bypass_guard_stage import ASKED_THE_PERSON
from igni_core.core.hooks.subagent_tool_hook import SubAgentToolHook
from igni_core.core.hooks.tool_hook import ToolEventHook
from igni_core.core.hooks.untrusted import UntrustedOutputHook
from igni_core.core.mcp.hints import ToolHintsRegistry
from igni_core.core.tools.process_supervisor import ProcessSupervisor
from igni_core.core.utils.audit import AuditLogger
from igni_core.core.utils.guard_allowed_calls import GuardAllowedCalls
from igni_core.core.utils.tool_audit import ToolAudit

#: In the path the check flags: an argument value, which no audit line may hold.
SECRET = "hunter2-SECRET-TOKEN"
OUTSIDE = f"rm -r /var/elsewhere/{SECRET}"
INSIDE = "ls -la"


class _Judge:
    """Laya stand-in; the guard is configured not to ask it."""

    model = "typed-decisions"

    async def score(self, text: str) -> HarmScore:
        raise AssertionError("the rules alone decide here")


class _Asker:
    """The person the guard puts a flagged call to, answering ``answer``."""

    def __init__(self, answer: bool | None) -> None:
        self.answer = answer
        self.asked: list[str] = []

    async def __call__(
        self, tool_name: str, args: dict[str, Any], reason: str, agent_path: list[str], **_: Any
    ) -> bool | None:
        self.asked.append(tool_name)
        return self.answer


class _Ran:
    """A tool that records that it ran."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, **_: Any) -> str:
        self.calls += 1
        return "done"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "proj"
    path.mkdir()
    return path


@pytest.fixture
def log_path(tmp_path: Path) -> Path:
    return tmp_path / "audit.log"


@pytest.fixture
def audit(log_path: Path) -> ToolAudit:
    settings = Settings()
    settings.storage.audit_log = str(log_path)
    return ToolAudit(AuditLogger(settings), lambda: "sess-42")


def _guard(project: Path, asker: _Asker) -> BypassGuard:
    return BypassGuard(
        config=BypassGuardConfig(use_model=False, explain=False),
        project_dir=project,
        in_bypass=lambda: True,
        ask=asker,
        tool_hints=ToolHintsRegistry(),
        judge=_Judge(),
        fallback=RulesOnlyFallback(),
    )


def _lines(log_path: Path) -> list[dict[str, Any]]:
    """Every entry written, each checked to carry no argument value."""
    if not log_path.exists():
        return []
    text = log_path.read_text(encoding="utf-8")
    assert SECRET not in text
    return [json.loads(line) for line in text.splitlines()]


# ── the main agent ───────────────────────────────────────────────────


def _main_hook(audit: ToolAudit, guard: BypassGuard) -> ToolEventHook:
    return ToolEventHook(
        HookExecutor({}),
        session_id="sess-42",
        permission_evaluator=PermissionEvaluator.from_strings(mode="bypassPermissions"),
        bypass_guard=guard,
        audit=audit,
    )


@pytest.mark.asyncio
async def test_a_main_agents_call_the_person_allowed_when_asked_is_written_as_theirs(
    project: Path, audit: ToolAudit, log_path: Path
) -> None:
    asker, tool = _Asker(True), _Ran()
    await _main_hook(audit, _guard(project, asker))(
        name="run_shell_command", func=tool, args={"command": OUTSIDE}
    )
    assert asker.asked == ["run_shell_command"]
    assert tool.calls == 1
    (line,) = _lines(log_path)
    assert line["status"] == "success"
    details = line["details"]
    assert details["decision"] == "allow"
    assert details["decided_by"] == "person"
    # The mode the call was decided in stays; only who decided changes.
    assert details["mode"] == "bypassPermissions"
    assert details["reason"] == ASKED_THE_PERSON
    assert details["arg_names"] == ["command"]


@pytest.mark.asyncio
async def test_a_main_agents_call_the_check_let_through_unasked_is_still_the_modes(
    project: Path, audit: ToolAudit, log_path: Path
) -> None:
    asker = _Asker(True)
    await _main_hook(audit, _guard(project, asker))(
        name="run_shell_command", func=_Ran(), args={"command": INSIDE}
    )
    assert asker.asked == []
    (line,) = _lines(log_path)
    assert line["details"]["decided_by"] == "mode"
    assert line["details"]["reason"] != ASKED_THE_PERSON


@pytest.mark.asyncio
async def test_a_main_agents_call_the_person_refused_is_still_the_checks(
    project: Path, audit: ToolAudit, log_path: Path
) -> None:
    tool = _Ran()
    await _main_hook(audit, _guard(project, _Asker(False)))(
        name="run_shell_command", func=tool, args={"command": OUTSIDE}
    )
    assert tool.calls == 0
    (line,) = _lines(log_path)
    assert (line["status"], line["details"]["decided_by"]) == ("blocked", "bypass_guard")


# ── a sub-agent ──────────────────────────────────────────────────────


def _sub_agent_hooks(audit: ToolAudit, guard: BypassGuard) -> list[Any]:
    """A pool agent's hooks as a spawn leaves them (``orchestrate_spawn_agent``)."""
    builder = AgentBuilder(
        AgentBuildContext(
            settings=Settings(), base_dir=".", supervisor=ProcessSupervisor(), tool_audit=audit
        )
    )
    agent = builder.build(AgentDefinition(name="explorer", description="looks around"))
    return SubAgentToolHook.on(
        UntrustedOutputHook.on(agent.tool_hooks), None, "sess-42", lambda: guard
    )


async def _through(hooks: list[Any], command: str, tool: Callable[..., str]) -> None:
    def run_shell_command(command: str) -> str:
        return tool(command=command)

    function = Function.from_callable(run_shell_command)
    function.tool_hooks = hooks
    outcome = await FunctionCall(function=function, arguments={"command": command}).aexecute()
    assert outcome.status == "success", outcome.error


@pytest.mark.asyncio
async def test_a_sub_agents_call_the_person_allowed_when_asked_is_written_as_theirs(
    project: Path, audit: ToolAudit, log_path: Path
) -> None:
    asker, tool = _Asker(True), _Ran()
    await _through(_sub_agent_hooks(audit, _guard(project, asker)), OUTSIDE, tool)
    assert asker.asked == ["run_shell_command"]
    assert tool.calls == 1
    (line,) = _lines(log_path)
    assert line["status"] == "success"
    assert line["details"]["decided_by"] == "person"


@pytest.mark.asyncio
async def test_a_sub_agents_call_the_check_let_through_unasked_is_still_the_policys(
    project: Path, audit: ToolAudit, log_path: Path
) -> None:
    asker = _Asker(True)
    hooks = _sub_agent_hooks(audit, _guard(project, asker))
    await _through(hooks, INSIDE, _Ran())
    assert asker.asked == []
    (line,) = _lines(log_path)
    assert line["details"]["decided_by"] == "policy"


@pytest.mark.asyncio
async def test_a_persons_yes_covers_only_the_call_it_was_given_for(
    project: Path, audit: ToolAudit, log_path: Path
) -> None:
    """The same hooks, then a call the check does not ask about: that one is not the person's."""
    hooks = _sub_agent_hooks(audit, _guard(project, _Asker(True)))
    await _through(hooks, OUTSIDE, _Ran())
    await _through(hooks, INSIDE, _Ran())
    assert [line["details"]["decided_by"] for line in _lines(log_path)] == ["person", "policy"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "answer", "allowed"),
    [
        (OUTSIDE, True, True),
        (OUTSIDE, False, False),
        (OUTSIDE, None, False),  # nobody could be asked: refused
        (INSIDE, True, False),  # not flagged: nobody was asked
    ],
)
async def test_the_check_says_a_person_allowed_the_call_only_when_one_did(
    project: Path, command: str, answer: bool | None, allowed: bool
) -> None:
    checked = await _guard(project, _Asker(answer)).review(
        "run_shell_command", {"command": command}
    )
    assert checked.person_allowed is allowed
    assert (checked.message is None) is (answer is True or command == INSIDE)


def test_a_yes_is_taken_once_per_time_it_was_given() -> None:
    allowed = GuardAllowedCalls()
    allowed.record("run_shell_command", {"command": OUTSIDE})
    allowed.record("run_shell_command", {"command": OUTSIDE})
    assert not allowed.take("run_shell_command", {"command": INSIDE})
    assert allowed.take("run_shell_command", {"command": OUTSIDE})
    assert allowed.take("run_shell_command", {"command": OUTSIDE})
    assert not allowed.take("run_shell_command", {"command": OUTSIDE})
