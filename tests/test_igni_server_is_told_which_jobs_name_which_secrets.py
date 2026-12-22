"""igni in a cloud VM tells igni server which scheduled tasks and workflows name which secrets.

``PUT /v1/me/secrets/uses`` takes the whole set and replaces the VM's last
report, so the portal can show each secret beside the jobs that use it. Names
only, never a value. A change is reported a moment after the last one, once;
an unchanged set is not sent again; a failure is logged and the next change
sends again; nothing is sent off a cloud VM, without a token, or before the
scheduled tasks were read (an empty report would wipe the VM's last one).

A fake igni server runs here under uvicorn and records what it is sent.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from igni_core.backend.group_policy_sync import GroupPolicySync
from igni_core.backend.server_scheduler import SchedulerController
from igni_core.backend.workflow_runner import WorkflowRunner
from igni_core.core.auth.portal_client import PortalClient
from igni_core.core.scheduler.task_spec import ScheduledTaskSpec
from igni_core.core.shell_secrets.holder import ShellSecrets
from igni_core.core.shell_secrets.schemas import ShellSecret
from igni_core.core.shell_secrets.use_report import (
    SecretUse,
    SecretUseReporter,
    SecretUsesReport,
)

VALUE = "never-sent-value-42"


class FakeServer:
    """igni server's endpoint: records each body and bearer, answers ``status``."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.bearers: list[str] = []
        self.status = 200

    async def uses(self, request: Request) -> Response:
        self.bodies.append(await request.json())
        self.bearers.append(request.headers.get("authorization", ""))
        if self.status != 200:
            return Response("no", status_code=self.status)
        return JSONResponse({"stored": sum(len(u["secrets"]) for u in self.bodies[-1]["uses"])})


SERVER = FakeServer()


@pytest.fixture(scope="module")
def base_url() -> Iterator[str]:
    app = Starlette(routes=[Route("/v1/me/secrets/uses", SERVER.uses, methods=["PUT"])])
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    SERVER.bodies, SERVER.bearers, SERVER.status = [], [], 200
    SecretUseReporter._shared = SecretUseReporter(delay=0.05)
    ShellSecrets.replace([ShellSecret(name="ISORA_TOKEN", value=VALUE)])
    yield
    SecretUseReporter._shared = None
    ShellSecrets.replace([])


def _sync(base_url: str, monkeypatch: pytest.MonkeyPatch, *, cloud: bool, token: str = "tok"):
    layer = MagicMock()
    layer.runs_on_the_persons_computer.return_value = not cloud
    monkeypatch.setattr(
        "igni_core.backend.group_policy_sync.layers", MagicMock(current=lambda: layer)
    )
    portal = PortalClient(base_url)
    session = MagicMock()
    session.cloud_auth.access_token = token
    sync = GroupPolicySync(session=session, settings=MagicMock(), portal=portal)
    sync._hydrator = MagicMock(portal=portal)
    return sync


async def _settled(count: int, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while len(SERVER.bodies) < count and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.15)


def _controller(tmp_path: Path) -> SchedulerController:
    session = SimpleNamespace(project_dir=str(tmp_path))
    return SchedulerController(session, None, gate=SimpleNamespace(reason=""))  # type: ignore[arg-type]


# ── End to end, from a cloud VM ──────────────────────────────────


async def test_making_changing_and_deleting_a_task_reports_the_whole_set_each_time(
    tmp_path: Path, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    reporter = SecretUseReporter.shared()
    reporter.use_sender(_sync(base_url, monkeypatch, cloud=True).report_secret_uses)
    controller = _controller(tmp_path)

    made = await controller.create(
        ScheduledTaskSpec(description="Nightly sync", when="daily at 9am", secrets=["ISORA_TOKEN"])
    )
    await controller.create(ScheduledTaskSpec(description="Open-ended", when="daily at 10am"))
    await _settled(1)
    assert SERVER.bodies == [
        {"uses": [{"kind": "scheduled_task", "name": "Nightly sync", "secrets": ["ISORA_TOKEN"]}]}
    ]
    assert SERVER.bearers == ["Bearer tok"]

    await controller.update(
        made.id,
        ScheduledTaskSpec(description="Nightly sync", when="daily at 9am", secrets=[]),
        None,
    )
    await _settled(2)
    assert SERVER.bodies[-1] == {
        "uses": [{"kind": "scheduled_task", "name": "Nightly sync", "secrets": []}]
    }

    await controller.delete(made.id)
    await _settled(3)
    assert SERVER.bodies[-1] == {"uses": []}
    assert all(VALUE not in str(body) for body in SERVER.bodies)


async def test_loading_the_workflows_reports_those_that_name_secrets(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from igni_core.backend.schemas_workflows import WorkflowMeta, WorkflowMetaEnvelope

    reporter = SecretUseReporter.shared()
    reporter.use_sender(_sync(base_url, monkeypatch, cloud=True).report_secret_uses)
    reporter.scheduled_tasks([])
    discovery = MagicMock()

    async def found() -> list[WorkflowMetaEnvelope]:
        return [
            WorkflowMetaEnvelope(
                meta=WorkflowMeta(name="sync", secrets=["ISORA_TOKEN"]), path="a.mjs"
            ),
            WorkflowMetaEnvelope(meta=WorkflowMeta(name="free"), path="b.mjs"),
        ]

    discovery.list_workflows = found
    runner = WorkflowRunner(
        discovery=discovery,
        runtime=MagicMock(),
        push=MagicMock(),
        registry=MagicMock(),
        gate=MagicMock(),
    )

    listed = await runner.list_workflows()

    assert [e.meta.name for e in listed] == ["sync", "free"]
    await _settled(1)
    assert SERVER.bodies == [
        {"uses": [{"kind": "workflow", "name": "sync", "secrets": ["ISORA_TOKEN"]}]}
    ]


# ── Off, and failures ────────────────────────────────────────────


async def test_nothing_is_sent_off_a_cloud_vm_or_without_a_token(
    base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = SecretUsesReport(uses=[SecretUse(kind="workflow", name="w", secrets=["A"])])

    assert await _sync(base_url, monkeypatch, cloud=False).report_secret_uses(report) is False
    assert (
        await _sync(base_url, monkeypatch, cloud=True, token="").report_secret_uses(report) is False
    )
    assert SERVER.bodies == []


def test_starting_off_a_cloud_vm_sets_no_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    sync = _sync("http://127.0.0.1:1", monkeypatch, cloud=False, token="")
    sync.start()
    assert SecretUseReporter.shared()._sender is None

    sync = _sync("http://127.0.0.1:1", monkeypatch, cloud=True, token="")
    sync.start()
    assert SecretUseReporter.shared()._sender is not None


async def test_a_refused_report_is_logged_and_sent_again_at_the_next_change(
    base_url: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    reporter = SecretUseReporter.shared()
    reporter.use_sender(_sync(base_url, monkeypatch, cloud=True).report_secret_uses)
    SERVER.status = 403

    with caplog.at_level(logging.WARNING):
        reporter.scheduled_tasks([("Nightly", ["ISORA_TOKEN"])])
        await _settled(1)
    assert "did not store the report" in caplog.text

    SERVER.status = 200
    reporter.workflows([])
    await _settled(2)
    assert len(SERVER.bodies) == 2 and SERVER.bodies[0] == SERVER.bodies[1]


async def test_an_unreachable_server_is_logged_and_never_raises(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    reporter = SecretUseReporter.shared()
    reporter.use_sender(_sync("http://127.0.0.1:1", monkeypatch, cloud=True).report_secret_uses)
    reporter.scheduled_tasks([("Nightly", ["ISORA_TOKEN"])])

    with caplog.at_level(logging.WARNING):
        assert await reporter.flush() is False
    assert "the report was not sent (ConnectError)" in caplog.text


async def test_a_server_from_before_the_report_is_not_an_error(base_url: str) -> None:
    from igni_core.core.auth.portal_client import PortalClient as Portal

    portal = Portal(base_url + "/nowhere")
    report = SecretUsesReport(uses=[])

    assert await portal.report_secret_uses("tok", report) is True


# ── The reporter's own rules ─────────────────────────────────────


class Recorder:
    def __init__(self, answer: bool = True) -> None:
        self.sent: list[SecretUsesReport] = []
        self.answer = answer

    async def __call__(self, report: SecretUsesReport) -> bool:
        self.sent.append(report)
        return self.answer


async def test_changes_in_quick_succession_are_sent_once() -> None:
    reporter = SecretUseReporter(delay=0.05)
    recorder = Recorder()
    reporter.use_sender(recorder)

    reporter.scheduled_tasks([("A", ["X"])])
    reporter.scheduled_tasks([("A", ["Y"])])
    reporter.workflows([("w", ["Z"])])
    await asyncio.sleep(0.2)

    assert [r.model_dump() for r in recorder.sent] == [
        {
            "uses": [
                {"kind": "scheduled_task", "name": "A", "secrets": ["Y"]},
                {"kind": "workflow", "name": "w", "secrets": ["Z"]},
            ]
        }
    ]


async def test_an_unchanged_set_is_not_sent_again() -> None:
    reporter = SecretUseReporter(delay=0)
    recorder = Recorder()
    reporter.use_sender(recorder)
    reporter.scheduled_tasks([("A", ["X"])])

    assert await reporter.flush() and await reporter.flush()
    assert len(recorder.sent) == 1


async def test_nothing_goes_out_before_the_tasks_are_read_or_without_a_sender() -> None:
    reporter = SecretUseReporter(delay=0)
    reporter.workflows([("w", ["Z"])])
    assert await reporter.flush() is False, "no sender"

    recorder = Recorder()
    reporter.use_sender(recorder)
    assert await reporter.flush() is False, "the tasks were never read"
    assert recorder.sent == []

    reporter.scheduled_tasks([])
    assert await reporter.flush() is True
    assert recorder.sent[0].uses == [SecretUse(kind="workflow", name="w", secrets=["Z"])]


def test_jobs_that_name_no_secrets_are_left_out_and_names_follow_the_server() -> None:
    reporter = SecretUseReporter()
    reporter.scheduled_tasks(
        [
            ("all", None),
            ("none", []),
            ("  ", ["A"]),
            ("mixed", ["B", "lower_case", "A", "B"]),
            ("x" * 300, ["C"]),
        ]
    )
    reporter.workflows([(f"w{i}", [f"S{j}" for j in range(150)]) for i in range(1200)])

    report = reporter.report()

    assert report.uses[0] == SecretUse(kind="scheduled_task", name="mixed", secrets=["A", "B"])
    assert report.uses[1] == SecretUse(kind="scheduled_task", name="none", secrets=[])
    assert report.uses[2].name == "x" * 200
    assert len(report.uses) == SecretUseReporter.MAX_USES
    assert all(len(u.secrets) <= SecretUseReporter.MAX_SECRETS for u in report.uses)


async def test_a_sender_that_raises_never_reaches_the_caller() -> None:
    reporter = SecretUseReporter(delay=0)

    async def broken(report: SecretUsesReport) -> bool:
        raise RuntimeError(VALUE)

    reporter.use_sender(broken)
    reporter.scheduled_tasks([("A", ["X"])])

    assert await reporter.flush() is False
