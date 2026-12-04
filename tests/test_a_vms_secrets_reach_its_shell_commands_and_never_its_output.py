"""A cloud VM's secrets reach its agents' shell commands, and never their output.

The ABB QA pilot's tester needs a test environment's address and account.
igni server keeps named secrets per group, app, VM profile and space; igni
in the VM fetches the merged set and holds it in memory. A shell command the
agent runs gets them as environment variables; anything a tool prints has
each value replaced by ``[secret:NAME]`` before the model, the hooks, the
watcher or the process log see it. ``os.environ`` never holds them, so MCP
servers, hooks and the decisions service do not inherit them; on a person's
own computer none are fetched.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from agno.tools.function import ToolResult
from pydantic import BaseModel

from igni_core.backend.group_policy_sync import GroupPolicySync
from igni_core.core.auth.portal_client import PortalClient
from igni_core.core.hooks.executor import HookExecutor
from igni_core.core.hooks.hook_firer import HookFirer
from igni_core.core.hooks.permission.context import ToolCallContext
from igni_core.core.hooks.schemas import HookPayload, HookResult
from igni_core.core.hooks.tool_call_invoker import ToolCallInvoker
from igni_core.core.hooks.untrusted import UntrustedOutputHook
from igni_core.core.shell_secrets.holder import ShellSecrets
from igni_core.core.shell_secrets.schemas import ShellSecret
from igni_core.core.tools.process_supervisor import ProcessSupervisor
from igni_core.core.tools.shell import IgniShellTools

PASSWORD = "hunter2-correct-horse"
TOKEN = "tok_9f8e7d6c5b4a"


@pytest.fixture(autouse=True)
def held() -> Any:
    ShellSecrets.replace(
        [
            ShellSecret(name="QA_PASSWORD", value=PASSWORD),
            ShellSecret(name="QA_API_TOKEN", value=TOKEN),
        ]
    )
    yield
    ShellSecrets.replace([])


def _shell(tmp_path: Path) -> IgniShellTools:
    return IgniShellTools(base_dir=tmp_path, supervisor=ProcessSupervisor())


# ── The shell ──


async def test_a_command_gets_them_as_environment_variables(tmp_path: Path) -> None:
    out = await _shell(tmp_path).run_shell_command('printf %s "$QA_PASSWORD" | wc -c')

    assert str(len(PASSWORD)) in out


async def test_what_a_command_prints_carries_the_name_not_the_value(tmp_path: Path) -> None:
    out = await _shell(tmp_path).run_shell_command('echo "login with $QA_PASSWORD"')

    assert PASSWORD not in out
    assert "login with [secret:QA_PASSWORD]" in out


async def test_a_background_commands_output_is_masked_too(tmp_path: Path) -> None:
    shell = _shell(tmp_path)
    # Long enough to outlive the start-up window, so it is a background process.
    started = await shell.run_shell_command('sleep 8; echo "token=$QA_API_TOKEN"', background=True)
    found = re.search(r"PID (\d+)", started)
    assert found, started
    pid = int(found.group(1))

    report = await shell.await_process(pid, timeout_seconds=20)
    tail = await shell.read_process_output(pid)

    assert TOKEN not in report and TOKEN not in tail
    assert "token=[secret:QA_API_TOKEN]" in tail


async def test_the_command_is_logged_masked(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        await _shell(tmp_path).run_shell_command(f"echo {PASSWORD} >/dev/null")

    assert PASSWORD not in caplog.text


def test_igni_s_own_environment_never_holds_them() -> None:
    assert "QA_PASSWORD" not in os.environ
    assert PASSWORD not in os.environ.values()


# ── Every tool's output ──


class _Executor(HookExecutor):
    def __init__(self) -> None:
        super().__init__({})
        self.payloads: list[dict[str, Any]] = []

    async def execute(self, event: str, payload: BaseModel, target: str = "") -> HookResult:
        self.payloads.append(HookPayload(body=payload).to_wire_dict())
        return HookResult()


async def test_a_main_agent_tools_result_is_masked_before_its_post_tool_use_hooks() -> None:
    executor = _Executor()
    invoker = ToolCallInvoker(HookFirer(executor, session_id="s-1"))

    result = await invoker.run(
        ToolCallContext(name="read_file", func=lambda: f"pw={PASSWORD}", args={}, agent=None)
    )

    assert PASSWORD not in str(result) and "[secret:QA_PASSWORD]" in str(result)
    assert PASSWORD not in str(executor.payloads)


async def test_a_sub_agents_tool_result_is_masked() -> None:
    result = await UntrustedOutputHook()(name="read_file", func=lambda: f"t={TOKEN}", args={})

    assert TOKEN not in result and "[secret:QA_API_TOKEN]" in result


def test_an_mcp_results_text_is_masked() -> None:
    masked = ShellSecrets.masked(ToolResult(content=f"pw={PASSWORD}"))

    assert masked.content == "pw=[secret:QA_PASSWORD]"


def test_a_value_inside_another_is_masked_by_the_longer_first() -> None:
    ShellSecrets.replace(
        [ShellSecret(name="SHORT", value="abcd"), ShellSecret(name="LONG", value="abcdefgh")]
    )

    assert ShellSecrets.mask("x abcdefgh y abcd") == "x [secret:LONG] y [secret:SHORT]"


def test_a_very_short_value_is_not_masked() -> None:
    ShellSecrets.replace([ShellSecret(name="FLAG", value="on")])

    assert ShellSecrets.mask("turn it on") == "turn it on"
    assert ShellSecrets.environment() == {"FLAG": "on"}


def test_the_values_never_show_in_a_repr() -> None:
    assert PASSWORD not in repr(ShellSecret(name="QA_PASSWORD", value=PASSWORD))


# ── Fetching them ──


def _portal(answer: httpx.Response) -> PortalClient:
    portal = PortalClient("https://igni.example.test")
    portal._get = AsyncMock(return_value=answer)  # type: ignore[method-assign]
    return portal


async def test_the_server_s_merged_set_is_read() -> None:
    body = {"secrets": [{"name": "BASE_URL", "value": "https://qa.example.test"}]}

    secrets = await _portal(httpx.Response(200, json=body)).fetch_shell_secrets("t")

    assert secrets is not None
    assert [(s.name, s.value.get_secret_value()) for s in secrets] == [
        ("BASE_URL", "https://qa.example.test")
    ]


async def test_a_server_without_secrets_means_none() -> None:
    assert await _portal(httpx.Response(404)).fetch_shell_secrets("t") == []


async def test_a_failed_ask_says_it_could_not_tell(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        assert await _portal(httpx.Response(500)).fetch_shell_secrets("t") is None
        assert (
            await _portal(httpx.Response(200, text=f"not json {PASSWORD}")).fetch_shell_secrets("t")
            is None
        )

    assert PASSWORD not in caplog.text


def _sync(
    portal: PortalClient, monkeypatch: pytest.MonkeyPatch, *, on_persons_computer: bool
) -> GroupPolicySync:
    layer = MagicMock()
    layer.runs_on_the_persons_computer.return_value = on_persons_computer
    monkeypatch.setattr(
        "igni_core.backend.group_policy_sync.layers", MagicMock(current=lambda: layer)
    )
    settings = MagicMock()
    sync = GroupPolicySync(session=MagicMock(), settings=settings, portal=portal)
    sync._hydrator = MagicMock(hydrate=AsyncMock(return_value=False), portal=portal)
    return sync


async def test_a_vm_holds_what_the_server_gives_with_each_look(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    portal = MagicMock(
        fetch_shell_secrets=AsyncMock(
            return_value=[ShellSecret(name="API_URL", value="https://api.qa")]
        )
    )

    await _sync(portal, monkeypatch, on_persons_computer=False).hydrate("t")

    assert ShellSecrets.environment() == {"API_URL": "https://api.qa"}


async def test_a_failed_look_keeps_what_is_held(monkeypatch: pytest.MonkeyPatch) -> None:
    portal = MagicMock(fetch_shell_secrets=AsyncMock(return_value=None))

    await _sync(portal, monkeypatch, on_persons_computer=False).hydrate("t")

    assert ShellSecrets.names() == ["QA_PASSWORD", "QA_API_TOKEN"]


async def test_a_persons_own_computer_never_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    portal = MagicMock(fetch_shell_secrets=AsyncMock(return_value=[]))

    await _sync(portal, monkeypatch, on_persons_computer=True).hydrate("t")

    portal.fetch_shell_secrets.assert_not_awaited()


def test_nothing_runs_at_import() -> None:
    assert asyncio.iscoroutinefunction(PortalClient.fetch_shell_secrets)
