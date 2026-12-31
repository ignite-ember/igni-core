"""The time a person takes to answer is not the workflow agent call's.

``timeoutSeconds`` bounds the work of an ``agent()`` call. The time an
approval waited counted too, in two clocks (the script runtime's and the
bridge's), so a call whose person answered after ten minutes had already
failed. Now only the bridge keeps a clock, and it stands still while a
person is being asked:

* a call that waits on a person for longer than its limit completes;
* the work after the answer is still held to what is left of the limit;
* the question itself still ends by its own expiry.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from igni_core.backend.workflow_agent_bridge import WorkflowAgentBridge
from igni_core.backend.workflow_hitl import WorkflowApprovalRelay
from igni_core.core.approvals.ask_stamp import AskStamp
from igni_core.core.config.group_policy.gate import RunGate
from tests.test_a_workflow_can_ask_the_person_for_approval import (
    _push,
    _request,
    _requirement,
    _Run,
    _session,
    _team,
    _wait_for_pause,
)

LIMIT = 0.3


def _asking(after_the_answer: Callable[[], Awaitable[Any]]) -> tuple[Any, Any, Any]:
    """A bridge whose agent call pauses for ``shell``, then does ``after_the_answer``."""
    team = _team(_Run("paused", [_requirement("shell", {"cmd": "ls"})]), _Run("completed"))

    async def resume(**_: Any) -> Any:
        return await after_the_answer()

    team.acontinue_run = resume
    session = _session(team)
    push, transport = _push()
    bridge = WorkflowAgentBridge(session, RunGate(), WorkflowApprovalRelay(session, push))
    return bridge, session, transport


async def _done() -> Any:
    return _Run("completed")


async def _never() -> Any:
    await asyncio.sleep(60)


async def test_a_call_that_waits_on_a_person_past_its_limit_completes() -> None:
    bridge, session, transport = _asking(_done)
    call = asyncio.create_task(
        bridge.answer(_request({"id": "r1", "prompt": "p", "timeout_seconds": LIMIT}))
    )
    paused = await _wait_for_pause(transport)

    await asyncio.sleep(LIMIT * 3)
    assert not call.done()
    await session.sub_agent_hitl.resolve(paused.requirements[0].requirement_id, "confirm")

    reply = await asyncio.wait_for(call, timeout=5)
    assert (reply.ok, reply.error) == (True, None)


async def test_the_work_after_the_answer_is_still_limited() -> None:
    bridge, session, transport = _asking(_never)
    call = asyncio.create_task(
        bridge.answer(_request({"id": "r2", "prompt": "p", "timeout_seconds": LIMIT}))
    )
    paused = await _wait_for_pause(transport)
    await asyncio.sleep(LIMIT * 2)
    await session.sub_agent_hitl.resolve(paused.requirements[0].requirement_id, "confirm")

    reply = await asyncio.wait_for(call, timeout=5)

    assert reply.ok is False
    assert (reply.timed_out, reply.retryable) == (True, True)
    assert reply.error == f"agent call timed out after {LIMIT}s"


async def test_an_unanswered_question_ends_by_its_own_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raise_for = AskStamp.raise_for

    def soon(*args: Any, **kwargs: Any) -> AskStamp:
        return raise_for(*args, **kwargs).model_copy(update={"expires_at": int(time.time()) + 1})

    monkeypatch.setattr(AskStamp, "raise_for", soon)
    bridge, _session_, transport = _asking(_done)

    # No limit of its own, so only the question's expiry can end the call.
    call = asyncio.create_task(
        bridge.answer(_request({"id": "r3", "prompt": "p", "timeout_seconds": 0}))
    )
    await _wait_for_pause(transport)
    reply = await asyncio.wait_for(call, timeout=5)

    assert (reply.ok, reply.timed_out) == (False, False)
    assert reply.error == "agent call stopped to ask for approval of shell, and nobody can answer"
