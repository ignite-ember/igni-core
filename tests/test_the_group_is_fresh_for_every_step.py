"""The group in effect is re-checked before every agentic step (owner, 2026-12-09).

A step is one agent run — a chat turn, a headless turn, or one
``agent()`` call of a workflow — not every tool call inside it. What is
running finishes as it started; the next step sees the group as it is
then.

On disk, a session compares a fingerprint of the roots its agents load
from. With igni server, it asks once, conditionally. Neither may stop a
step: a server that cannot be reached leaves the cached group in effect.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from igni_core.backend.group_policy_sync import GroupPolicySync
from igni_core.backend.schemas_workflow_events import AgentRequestEvent, AgentRequestPayload
from igni_core.backend.schemas_workflows import WorkflowRunIdentity
from igni_core.backend.workflow_agent_bridge import WorkflowAgentBridge
from igni_core.backend.workflow_run import WorkflowRun
from igni_core.backend.workflow_runtime_process import WorkflowRuntimeProcess
from igni_core.core.config.group_policy.answers import PACK_UNCHANGED
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.session.message_handler import SessionMessageHandler
from tests.session_factory import build_session, stub_project, stub_settings

AGENT_MD = "---\nname: auditor\ndescription: Audits things.\n---\nYou audit.\n"


@pytest.fixture(autouse=True)
def _no_stray_policy(monkeypatch: pytest.MonkeyPatch):
    """No managed file on the machine, and no policy left behind by another test."""
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


def _names(session) -> set[str]:
    return {definition.name for definition in session.pool.list_agents()}


def _add_agent(project: Path) -> None:
    agents = project / ".igni" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / "auditor.md").write_text(AGENT_MD)


# ── on disk ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_an_agent_added_while_the_session_runs_is_usable_by_the_next_step(
    tmp_path: Path,
) -> None:
    session = build_session(tmp_path)
    assert "auditor" not in _names(session)

    _add_agent(session.project_dir)
    await session.refresh_group_for_step()

    assert "auditor" in _names(session)


@pytest.mark.asyncio
async def test_an_unchanged_group_rebuilds_nothing(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    rebuilds: list[int] = []
    session.reload_group_agents = lambda: rebuilds.append(1) or True  # type: ignore[method-assign]

    for _ in range(20):
        await session.refresh_group_for_step()

    assert rebuilds == []


@pytest.mark.asyncio
async def test_an_agent_removed_while_the_session_runs_is_gone_by_the_next_step(
    tmp_path: Path,
) -> None:
    session = build_session(tmp_path)
    _add_agent(session.project_dir)
    await session.refresh_group_for_step()
    assert "auditor" in _names(session)

    (session.project_dir / ".igni" / "agents" / "auditor.md").unlink()
    await session.refresh_group_for_step()

    assert "auditor" not in _names(session)


@pytest.mark.asyncio
async def test_a_rebuild_that_failed_is_tried_again_by_the_next_step(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    _add_agent(session.project_dir)
    session.reload_group_agents = MagicMock(return_value=False)  # type: ignore[method-assign]

    await session.refresh_group_for_step()
    await session.refresh_group_for_step()

    assert session.reload_group_agents.call_count == 2


@pytest.mark.asyncio
async def test_the_check_is_cheap_enough_to_run_before_every_step(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    _add_agent(session.project_dir)
    await session.refresh_group_for_step()

    started = time.perf_counter()
    for _ in range(50):
        await session.refresh_group_for_step()
    per_check_ms = (time.perf_counter() - started) / 50 * 1000

    assert per_check_ms < 5.0, f"{per_check_ms:.2f} ms per check"


@pytest.mark.asyncio
async def test_a_server_that_cannot_be_reached_does_not_stop_the_step(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    _add_agent(session.project_dir)
    session.on_agentic_step = AsyncMock(side_effect=ConnectionError("unreachable"))  # type: ignore[method-assign]

    await session.refresh_group_for_step()

    assert "auditor" in _names(session), "the local half still ran"


# ── with igni server ───────────────────────────────────────────────


def _portal(pack: object = PACK_UNCHANGED) -> SimpleNamespace:
    return SimpleNamespace(
        fetch_group_pack=AsyncMock(return_value=pack),
        fetch_jwks=AsyncMock(return_value={"keys": []}),
        fetch_shell_secrets=AsyncMock(return_value={}),
    )


def _sync(tmp_path: Path, portal: SimpleNamespace, session: MagicMock) -> GroupPolicySync:
    project = stub_project(tmp_path / "proj")
    settings = stub_settings(project, home=tmp_path / "home")
    # The project config may not set it, so say it here: this test reads and
    # writes a pack, and it must not be the machine's own.
    settings.storage.data_dir = str(tmp_path / "home")
    return GroupPolicySync(session=session, settings=settings, portal=portal)  # type: ignore[arg-type]


def _cloud_session() -> MagicMock:
    session = MagicMock(cloud_auth=MagicMock(access_token="t"))
    session.reload_group_agents = MagicMock(return_value=True)
    return session


@pytest.mark.asyncio
async def test_an_unchanged_group_is_one_conditional_request_and_no_rebuild(
    tmp_path: Path,
) -> None:
    portal, session = _portal(), _cloud_session()
    sync = _sync(tmp_path, portal, session)

    outcome = await sync.revalidate_for_step()

    assert portal.fetch_group_pack.await_count == 1
    assert portal.fetch_shell_secrets.await_count == 0
    assert session.reload_group_agents.call_count == 0
    assert outcome.changed is False
    assert outcome.error is None


@pytest.mark.asyncio
async def test_a_changed_group_is_applied_to_the_live_session(tmp_path: Path) -> None:
    portal, session = _portal(), _cloud_session()
    sync = _sync(tmp_path, portal, session)

    class _Hydrator:
        """The fetch, as it answers when a new pack lands."""

        def __init__(self) -> None:
            self.forced: list[bool] = []

        async def hydrate(self, token: str, *, force: bool = False) -> bool:
            self.forced.append(force)
            return True

    sync._hydrator = _Hydrator()  # type: ignore[assignment]

    outcome = await sync.revalidate_for_step()

    assert outcome.changed is True
    assert session.reload_group_agents.call_count == 1
    assert sync._hydrator.forced == [True], "the age check is skipped: ask now"


@pytest.mark.asyncio
async def test_a_server_that_cannot_be_reached_leaves_the_cached_group_in_effect(
    tmp_path: Path,
) -> None:
    portal, session = _portal(), _cloud_session()
    portal.fetch_group_pack = AsyncMock(side_effect=ConnectionError("unreachable"))
    sync = _sync(tmp_path, portal, session)

    outcome = await sync.revalidate_for_step()

    assert outcome.changed is False
    assert session.reload_group_agents.call_count == 0


@pytest.mark.asyncio
async def test_a_server_that_does_not_answer_in_time_leaves_the_cached_group_in_effect(
    tmp_path: Path,
) -> None:
    portal, session = _portal(), _cloud_session()
    sync = _sync(tmp_path, portal, session)
    sync.STEP_TIMEOUT = 0.05

    async def slow(*_args: object, **_kwargs: object) -> bool:
        await asyncio.sleep(5)
        return True

    sync.hydrate = slow  # type: ignore[method-assign]

    started = time.perf_counter()
    outcome = await sync.revalidate_for_step()

    assert outcome.changed is False
    assert outcome.error is not None and "0.05" in outcome.error
    assert time.perf_counter() - started < 1.0


@pytest.mark.asyncio
async def test_a_signed_out_session_asks_nothing(tmp_path: Path) -> None:
    portal = _portal()
    session = MagicMock(cloud_auth=MagicMock(access_token=""))
    sync = _sync(tmp_path, portal, session)

    outcome = await sync.revalidate_for_step()

    assert portal.fetch_group_pack.await_count == 0
    assert outcome.changed is False


# ── where the steps are ────────────────────────────────────────────


def _process() -> SimpleNamespace:
    """A runtime subprocess whose stdin takes whatever it is sent."""
    return SimpleNamespace(
        stdin=SimpleNamespace(is_closing=lambda: False, write=lambda _data: None, drain=AsyncMock())
    )


def _request() -> AgentRequestEvent:
    return AgentRequestEvent(
        ts=0, run_id="wf_1", seq=0, payload=AgentRequestPayload(id="a1", prompt="hi")
    )


@pytest.mark.asyncio
async def test_a_workflows_agent_call_asks_for_the_group_before_it_reads_the_team() -> None:
    order: list[str] = []

    class _Session:
        @property
        def main_team(self) -> None:
            order.append("team")
            return None

    async def before_step() -> None:
        order.append("step")

    bridge = WorkflowAgentBridge(_Session(), RunGate(), before_step=before_step)  # type: ignore[arg-type]

    await bridge.answer(_request())

    assert order == ["step", "team"]


@pytest.mark.asyncio
async def test_a_run_built_for_a_session_carries_the_sessions_check() -> None:
    order: list[str] = []

    class _Session:
        session_id = "s-1"
        sub_agent_hitl = None

        @property
        def main_team(self) -> None:
            order.append("team")
            return None

        async def refresh_group_for_step(self) -> None:
            order.append("step")

    run = WorkflowRun.for_session(
        identity=WorkflowRunIdentity(workflow_run_id="wf_1", name="nightly"),
        process=WorkflowRuntimeProcess(_process()),
        session=_Session(),  # type: ignore[arg-type]
        push=MagicMock(),
        gate=RunGate(),
    )

    await run._answer(_request())

    assert order == ["step", "team"]


@pytest.mark.asyncio
async def test_a_headless_turn_asks_for_the_group_before_it_starts(tmp_path: Path) -> None:
    session = build_session(tmp_path)
    asked: list[int] = []

    async def before_step() -> None:
        asked.append(1)
        raise RuntimeError("stop here")

    deps = dataclasses.replace(session.message_handler._deps, before_step=before_step)

    with pytest.raises(RuntimeError):
        await SessionMessageHandler(deps).handle("hello")

    assert asked == [1]


@pytest.mark.asyncio
async def test_a_chat_turn_asks_for_the_group_before_it_reads_the_team() -> None:
    from igni_core.backend.run_controller import RunController

    order: list[str] = []

    class _Session:
        project_dir = Path("/tmp")
        session_id = "s1"
        settings = SimpleNamespace(models=SimpleNamespace(registry={"stub": object()}))
        startup = SimpleNamespace(ensure_mcp=AsyncMock())

        @property
        def main_team(self) -> MagicMock:
            order.append("team")
            return MagicMock()

        async def refresh_group_for_step(self) -> None:
            order.append("step")

    controller = RunController(
        _Session(),  # type: ignore[arg-type]
        pending_store=MagicMock(),
        message_queue=None,
        stream_factory=MagicMock(),
        supervisor=MagicMock(),
        gate=SimpleNamespace(reason=""),
    )

    with contextlib.suppress(Exception):
        await anext(controller._run_locked("hello", None))

    assert order[:2] == ["step", "team"]
