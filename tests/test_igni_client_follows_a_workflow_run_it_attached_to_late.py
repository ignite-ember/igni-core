"""igni-client, attached half an hour into a workflow run, reads it and follows it to its end.

Customer report D (FR1), end to end: one client starts a workflow on the
real backend; while the run waits on a long ``agent()`` call, a second
client opens the session. It reads the run (``get_workflow_run``): the
phase it is in, the call already going, the lines logged. Then it follows
the run from its first event (``follow(since=0)``), and gets every event
once, numbered without a gap, to the run's end. Before, that client heard
only what came after it attached, and nothing could read a run back.

The real ``BackendApp``, the real Node workflow runtime and the SDK
branch's ``igni-client``; only the language model is a script, held until
the second client has read the run.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from agno.models.base import Model
from agno.models.response import ModelResponse

from igni_core.backend.app import BackendApp
from igni_core.backend.schemas_lifecycle import BackendLaunch
from igni_core.core.config.models import ModelRegistry
from tests.siblings import IGNI_SDK, needs_sdk, skip_module_without_sdk

skip_module_without_sdk()
pytestmark = [needs_sdk, pytest.mark.needs_node]
sys.path.insert(0, str(IGNI_SDK / "packages" / "igni-client" / "src"))

from igni_client import IgniClient, Local  # noqa: E402 — the SDK is a package of its own

POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="the loop's signal handlers")

WORKFLOW = """
export const meta = { name: "nightly", description: "triage", phases: [{ title: "Prepare" }, { title: "Finish" }] }
phase("Prepare")
log("cloning " + args.branch)
const triage = await agent("Triage the failures", { label: "triage" })
phase("Finish")
log("triaged")
return { triage }
"""


class HeldModel(Model):
    """A model whose one answer waits until the test lets it go."""

    def __init__(self) -> None:
        super().__init__(id="held", provider="test")
        self.asked = asyncio.Event()
        self.release = asyncio.Event()

    async def _answer(self) -> ModelResponse:
        self.asked.set()
        await self.release.wait()
        return ModelResponse(role="assistant", content="3 flaky tests")

    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        return await self._answer()

    async def ainvoke_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ModelResponse]:
        yield await self._answer()

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:  # pragma: no cover
        raise NotImplementedError

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response


@contextlib.contextmanager
def _signal_handlers_restored():
    loop = asyncio.get_running_loop()
    try:
        yield
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGUSR1", None)):
            if sig is not None:
                loop.remove_signal_handler(sig)


async def _until(predicate, timeout: float = 30) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError("condition never held")
        await asyncio.sleep(0.02)


@pytest.fixture
def model() -> HeldModel:
    return HeldModel()


@pytest.fixture
def project(tmp_path: Path, monkeypatch, model: HeldModel) -> Path:
    workflows = tmp_path / ".igni" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "nightly.mjs").write_text(WORKFLOW)
    monkeypatch.delenv("IGNI_PARENT_PID", raising=False)
    monkeypatch.delenv("IGNI_WS_TOKEN", raising=False)
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: model)
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    return tmp_path


@POSIX_ONLY
async def test_a_client_attached_late_reads_the_run_and_follows_it_from_its_start(
    project: Path, model: HeldModel
) -> None:
    app = BackendApp(BackendLaunch(ws_port=0, project_dir=project))
    with _signal_handlers_restored():
        running = asyncio.create_task(app.run())
        try:
            await _until(lambda: app.serving_port is not None or running.done())
            assert not running.done(), running.exception()

            async with IgniClient(Local(project_dir=project)) as starter:
                session = await starter.sessions.create()
                started = await session.workflows.run("nightly", args={"branch": "main"})
                run_id = started.workflow_run_id
                await asyncio.wait_for(model.asked.wait(), 60)

                # The run is half an hour into its agent() call when a second client attaches.
                async with IgniClient(Local(project_dir=project)) as late:
                    attached = await late.sessions.open(session.id, str(project))
                    report = await attached.workflows.get(run_id)
                    listed = await attached.workflows.runs()

                    assert (report.name, report.state, report.current_phase) == (
                        "nightly",
                        "running",
                        "Prepare",
                    )
                    assert report.args == {"branch": "main"}
                    assert [(c.label, c.state) for c in report.agent_calls] == [
                        ("triage", "running")
                    ]
                    assert [line.text for line in report.logs] == ["cloning main"]
                    assert [(r.workflow_run_id, r.state) for r in listed] == [(run_id, "running")]

                    seen: list[Any] = []

                    async def follow() -> None:
                        async for record in attached.workflows.follow(run_id):
                            seen.append(record)

                    following = asyncio.create_task(follow())
                    await _until(lambda: len(seen) >= report.last_seq)
                    model.release.set()
                    await asyncio.wait_for(following, 60)
                    ended = await attached.workflows.get(run_id)
        finally:
            model.release.set()
            if not running.done():
                app.request_shutdown()
                await asyncio.wait_for(running, 30)

    numbers = [record.run_seq for record in seen]
    assert numbers == list(range(1, len(seen) + 1)), "every event once, in order, no gap"
    types = [record.type for record in seen]
    assert types[0] == "workflow_started"
    assert "agent_started" in types[: report.last_seq], "the call it never heard start"
    assert types[-1] == "workflow_completed"
    assert (ended.state, ended.result) == ("completed", {"triage": "3 flaky tests"})
    assert [(p.title, p.state) for p in ended.phases] == [
        ("Prepare", "completed"),
        ("Finish", "completed"),
    ]
