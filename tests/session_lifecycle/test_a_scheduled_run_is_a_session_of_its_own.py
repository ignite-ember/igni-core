"""A scheduled task's run, through the real backend process: a session of its own.

The window schedules a task with ``/schedule``; when it fires, the run opens
its own session — the window's chat gets nothing of it — streams there, and
the ``scheduler_*`` pushes name that session. A run that needs an approval
waits in its session: a window that opens the run sees the question and
answers it, and the run finishes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest

from tests.session_lifecycle.constants import RIG_CONFIG
from tests.session_lifecycle.lifecycle_client import LifecycleClient
from tests.session_lifecycle.lifecycle_rig import LifecycleRig
from tests.session_lifecycle.schemas.model_turn import ModelTurn
from tests.session_lifecycle.schemas.scripted_tool_call import ScriptedToolCall
from tests.session_lifecycle.schemas.wire_frame import WireFrame

pytestmark = [pytest.mark.session_lifecycle]

REPORT = "nightly report [scheduled]"
DEPLOY = "deploy the site [scheduled]"


@pytest.fixture(scope="module")
def rig(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LifecycleRig]:
    rig = LifecycleRig(tmp_path_factory.mktemp("scheduled"), extra_config=RIG_CONFIG)
    rig.script.add(REPORT, ModelTurn(text="All green."))
    rig.script.add(
        DEPLOY,
        ModelTurn(
            text="Deploying.",
            tool_calls=[
                ScriptedToolCall(name="run_shell_command", arguments={"command": "touch deployed"})
            ],
        ),
        ModelTurn(text="Deployed."),
    )
    rig.start()
    try:
        yield rig
    finally:
        rig.stop()


def _push(channel: str, description: str) -> object:
    def matches(frame: WireFrame) -> bool:
        payload = frame.data.get("payload") or {}
        return frame.channel == channel and payload.get("description") == description

    return matches


async def _scheduled(client: LifecycleClient, what: str) -> dict:
    """``what`` scheduled two seconds out; the completion push once its run is over."""
    result = await client.command(f"/schedule {what} in 2 seconds")
    assert "Scheduled" in str(result.data.get("content")), result.data
    started = await client.wait_for(_push("scheduler_started", what), since=0, timeout=30)
    return started.data["payload"]


async def test_a_run_opens_its_own_session_and_the_pushes_name_it(rig: LifecycleRig) -> None:
    window = await rig.new_session("scheduler-window")
    own = window.session_id

    started = await _scheduled(window, REPORT)
    done = await window.wait_for(_push("scheduler_completed", REPORT), since=0, timeout=40)

    run_session = started["session_id"]
    assert run_session and run_session != own
    payload = done.data["payload"]
    assert (payload["session_id"], payload["outcome"], payload["result"]) == (
        run_session,
        "succeeded",
        "All green.",
    )
    assert not [f for f in window.mine() if f.type == "user_message_received"], (
        "the chat is untouched"
    )
    echoed = [
        f
        for f in window.frames
        if f.type == "user_message_received" and f.session_id == run_session
    ]
    assert [f.data.get("scheduled_task_id") for f in echoed] == [started["task_id"]]

    runs = await window.rpc("get_scheduled_task_runs", {"task_id": started["task_id"]})
    assert [(r["session_id"], r["outcome"]) for r in runs] == [(run_session, "succeeded")]
    assert runs[0]["tokens"] >= 0 and runs[0]["duration_seconds"] > 0

    viewer = await rig.window("run-viewer")
    await viewer.attach(run_session)
    history = await viewer.history()
    assert any("All green." in str(turn) for turn in history), history


async def test_an_approval_waits_in_the_run_s_session_until_a_window_answers_it(
    rig: LifecycleRig,
) -> None:
    window = await rig.new_session("deploy-window")

    started = await _scheduled(window, DEPLOY)
    run_session = started["session_id"]
    runs: list[dict] = []
    for _ in range(100):
        runs = await window.rpc("get_scheduled_task_runs", {"task_id": started["task_id"]})
        if runs and runs[0]["outcome"] == "waiting":
            break
        await asyncio.sleep(0.2)
    assert runs and runs[0]["outcome"] == "waiting", runs
    assert not (rig.project / "deployed").exists()

    viewer = await rig.window("deploy-viewer")
    await viewer.attach(run_session)
    paused = await viewer.wait_for(
        lambda f: f.type == "run_paused" and f.session_id == run_session, since=0, timeout=20
    )
    requirement_id = paused.data["requirements"][0]["requirement_id"]
    await viewer.answer("confirm", requirement_ids=[requirement_id])

    done = await window.wait_for(_push("scheduler_completed", DEPLOY), since=0, timeout=40)
    assert (done.data["payload"]["outcome"], done.data["payload"]["session_id"]) == (
        "succeeded",
        run_session,
    )
    assert (rig.project / "deployed").exists()
