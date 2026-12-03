"""A workflow runs on the node ``IGNI_NODE`` names, else PATH's, else the person is told why not."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from igni_core.backend import workflow_node
from igni_core.backend.schemas_workflows import (
    WorkflowMeta,
    WorkflowMetaEnvelope,
    WorkflowRunIdentity,
    WorkflowRunRequest,
)
from igni_core.backend.workflow_node import IGNI_NODE_ENV, WorkflowNode
from igni_core.backend.workflow_runner import WorkflowRunner
from igni_core.backend.workflow_runtime_process import WorkflowRuntime
from igni_core.core.config.group_policy.gate import RunGate

#: The real lookup, before the suite's autouse fixture replaces it.
_REAL_COMMAND = WorkflowNode.command

_ENVELOPE = WorkflowMetaEnvelope(meta=WorkflowMeta(name="smoke", description="d"), path="w.mjs")


@pytest.fixture(autouse=True)
def _real_lookup(monkeypatch) -> None:
    monkeypatch.setattr(WorkflowNode, "command", _REAL_COMMAND)


def _path_node(monkeypatch, found: bool) -> None:
    monkeypatch.setattr(
        workflow_node.shutil, "which", lambda name: f"/usr/bin/{name}" if found else None
    )


def _runtime(tmp_path: Path) -> WorkflowRuntime:
    bridge = tmp_path / "runtime.mjs"
    bridge.write_text("")
    return WorkflowRuntime(runtime_path=bridge, cwd=tmp_path)


def _spawns(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return calls


async def test_a_run_starts_the_node_igni_node_names_ahead_of_path(
    tmp_path: Path, monkeypatch
) -> None:
    node = tmp_path / "node-v24" / "bin" / "node"
    node.parent.mkdir(parents=True)
    node.write_text("")
    monkeypatch.setenv(IGNI_NODE_ENV, str(node))
    _path_node(monkeypatch, found=True)
    calls = _spawns(monkeypatch)
    runtime = _runtime(tmp_path)

    assert runtime.preflight() is None
    await runtime.start(
        WorkflowRunIdentity(workflow_run_id="wf_1", name="smoke"),
        _ENVELOPE,
        session_id="s",
        args={},
    )
    await runtime.probe_meta(tmp_path / "w.mjs")

    assert [call[0] for call in calls] == [str(node), str(node)]


async def test_an_igni_node_that_is_not_there_falls_back_to_path(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv(IGNI_NODE_ENV, str(tmp_path / "not-downloaded" / "node"))
    _path_node(monkeypatch, found=True)
    calls = _spawns(monkeypatch)

    await _runtime(tmp_path).start(
        WorkflowRunIdentity(workflow_run_id="wf_1", name="smoke"),
        _ENVELOPE,
        session_id="s",
        args={},
    )

    assert calls[0][0] == "node"


async def test_without_any_node_a_run_is_refused_with_why_and_nothing_spawns(
    tmp_path: Path, monkeypatch
) -> None:
    _path_node(monkeypatch, found=False)
    calls = _spawns(monkeypatch)
    runtime = _runtime(tmp_path)
    discovery = MagicMock()
    discovery.resolve = AsyncMock(return_value=_ENVELOPE)
    runner = WorkflowRunner(
        discovery=discovery, runtime=runtime, push=MagicMock(), registry=MagicMock(), gate=RunGate()
    )

    result = await runner.run(request=WorkflowRunRequest(name="smoke"), session=MagicMock())

    assert result.failure == "runtime_missing"
    assert result.reason == (
        "Workflows need Node.js, and there is no node on PATH. Install Node.js from "
        "https://nodejs.org and restart igni, or set IGNI_NODE to a node binary."
    )
    with pytest.raises(RuntimeError, match="Workflows need Node.js"):
        result.to_response()
    assert (await runtime.probe_meta(tmp_path / "w.mjs")).reason == result.reason
    with pytest.raises(FileNotFoundError, match="Workflows need Node.js"):
        await runtime.start(
            WorkflowRunIdentity(workflow_run_id="wf_1", name="smoke"),
            _ENVELOPE,
            session_id="s",
            args={},
        )
    assert calls == []


async def test_a_missing_node_is_said_before_a_workflow_it_could_not_read_is_called_unknown(
    tmp_path: Path, monkeypatch
) -> None:
    _path_node(monkeypatch, found=False)
    discovery = MagicMock()
    discovery.resolve = AsyncMock(return_value=None)
    runner = WorkflowRunner(
        discovery=discovery,
        runtime=_runtime(tmp_path),
        push=MagicMock(),
        registry=MagicMock(),
        gate=RunGate(),
    )

    result = await runner.run(request=WorkflowRunRequest(name="smoke"), session=MagicMock())

    assert result.failure == "runtime_missing"
    discovery.resolve.assert_not_called()


def test_the_message_names_igni_s_own_copy_when_the_app_set_one(tmp_path: Path) -> None:
    missing = str(tmp_path / "node")
    node = WorkflowNode({IGNI_NODE_ENV: missing})

    assert node.missing_message == (
        f"Workflows need Node.js. igni's own copy ({missing}) is not there, and there is no "
        "node on PATH. The desktop app downloads it once from nodejs.org; if this computer "
        "cannot reach nodejs.org, install Node.js from https://nodejs.org and restart igni."
    )
