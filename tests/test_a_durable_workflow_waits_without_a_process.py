"""A durable workflow waits for a person or a time with no process, so its VM may sleep.

A script had no call of its own to ask a question, and a live run held a busy
lease until its process exited, so a workflow that needed a person for two
days kept its machine up for two days, and lost the question with a restart.
``ask()`` and ``waitFor()`` keep what is waited for in the database; the run is
put away while it only waits and goes on, from there, once it is settled.

Every test runs the real Node runtime over the real store, on SQLite and on
PostgreSQL. Only the agent and the tool are the test's own.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from igni_core.backend import standing_policy, workflow_run
from igni_core.backend.schemas_workflow_runs import WorkflowResumeRequest
from igni_core.backend.schemas_workflows import WorkflowCancelOutcome
from igni_core.core.activity import ActivityRegistry
from igni_core.core.db.urls import DatabaseUrl
from igni_core.core.workflows.records import DurableRunState
from igni_core.core.workflows.store import WorkflowSaveError
from igni_core.core.workflows.waits import WaitAnswer, WaitState
from igni_core.protocol import messages as msg
from igni_core.protocol.rpc import RpcMethod
from igni_core.protocol.schemas.envelope import Standing
from tests.durable_workflows import Igni, Project, until

pytestmark = pytest.mark.needs_node

REVIEW = """
let draft = await agent('draft', { key: 'draft' })
for (let round = 1; round <= 3; round++) {
  const decision = await ask({
    key: `approve-${round}`,
    title: 'Approve the review?',
    body: draft,
    options: ['approve', 'changes', 'reject'],
    timeoutSeconds: 2 * 24 * 3600,
    onExpire: 'return',
  })
  if (decision.status !== 'answered') return { outcome: 'no answer', draft }
  if (decision.option === 'reject') return { outcome: 'rejected', why: decision.comment }
  if (decision.option === 'approve') {
    await tool('mcp_records_file', { draft }, { key: 'file' })
    return { outcome: 'filed', by: decision.by, via: decision.via, at: decision.at }
  }
  draft = await agent(`revise: ${decision.comment}`, { key: `revise-${round}` })
}
return { outcome: 'not approved after 3 rounds' }
"""
ONE = "return await ask({ key: 'ok', title: 'Go on?', timeoutSeconds: 3600, onExpire: '%s' })"


@pytest.fixture
def project(database_url: DatabaseUrl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Project:
    ActivityRegistry.reset_shared()
    monkeypatch.setattr(workflow_run, "PARK_AFTER_SECONDS", 0.1)
    return Project(database_url, tmp_path / "project")


async def _held(run_id: str) -> list[str]:
    return [lease.reason for lease in ActivityRegistry.shared().busy() if run_id in lease.holder]


def _types(igni: Igni, run_id: str) -> list[str]:
    return [record.type for record in igni.records(run_id)]


# ── Put away ──────────────────────────────────────────────────────


async def test_a_waiting_run_has_no_process_and_no_lease_and_asks_to_be_woken_when_due(
    project: Project,
) -> None:
    project.script("review", REVIEW)
    igni = project.igni()
    run_id = await igni.start("review")
    assert await _held(run_id) == ["a workflow"]
    run = await igni.reaches(run_id, "waiting")
    await igni.keeper.look()

    assert await _held(run_id) == []
    assert not igni.runner.has_live_runs()
    row = await igni.store.get(run_id)
    assert (row.state, row.owner) == (DurableRunState.WAITING, "")
    [wait] = run.waits
    assert (wait.key, wait.title, wait.options) == (
        "approve-1",
        "Approve the review?",
        ["approve", "changes", "reject"],
    )
    assert wait.expires_at - wait.opened_at == 2 * 24 * 3600 * 1000
    [wake] = ActivityRegistry.shared().wakes()
    assert wake.holder == "workflows"
    assert wake.at == datetime.fromtimestamp(wait.expires_at / 1000, UTC)
    [listed] = await igni.runner.waits(session=igni.chat())
    assert (listed.workflow_run_id, listed.name, listed.body) == (run_id, "review", "<draft>")


async def test_a_review_survives_a_restart_at_every_point_and_is_filed_once(
    project: Project,
) -> None:
    project.script("review", REVIEW)
    igni = project.igni()
    run_id = await igni.start("review")
    await igni.reaches(run_id, "waiting")
    await igni.runner.close()

    igni = project.igni()
    await igni.keeper.look()
    assert not igni.runner.has_live_runs(), "a question still open starts nothing"
    await igni.answers(run_id, "approve-1", "changes", "shorter")
    await igni.asked("approve-2")
    await igni.dies()

    igni = project.igni()
    before = int(time.time() * 1000)
    await igni.answers(run_id, "approve-2", "approve", by="bo")
    await igni.keeper.look()
    run = await igni.reaches(run_id, "completed")

    at = run.result.pop("at")
    assert run.result == {"outcome": "filed", "by": "bo", "via": "window"}
    assert before <= at <= int(time.time() * 1000)
    assert project.work.prompts == ["draft", "revise: shorter"]
    assert project.work.tool_calls == [{"draft": "<revise: shorter>"}]
    types = _types(igni, run_id)
    assert types.count("workflow_wait_opened") == types.count("workflow_wait_resolved") == 2
    assert types.count("agent_completed") == 2
    assert run.waits == []
    await igni.keeper.look()
    assert ActivityRegistry.shared().wake_at() is None


async def test_an_answer_before_the_run_is_put_away_is_heard_by_the_same_process(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workflow_run, "PARK_AFTER_SECONDS", 30)
    project.script("review", REVIEW)
    igni = project.igni()
    run_id = await igni.start("review")
    await igni.asked("approve-1")
    await igni.answers(run_id, "approve-1", "reject", "no")
    run = await igni.reaches(run_id, "completed")

    assert run.result == {"outcome": "rejected", "why": "no"}
    assert "workflow_resumed" not in _types(igni, run_id)


@pytest.mark.parametrize("moment", ["before", "after"])
async def test_an_answer_while_the_run_is_being_put_away_is_not_lost(
    project: Project, moment: str
) -> None:
    project.script("one", ONE % "return")
    igni = project.igni()
    park = igni.store.park
    answered: list[asyncio.Task[None]] = []

    async def parks(run_id: str, claim: int) -> bool:
        if not answered and moment == "before":
            answered.append(asyncio.create_task(igni.answers(run_id, "ok", "approve")))
            await until(lambda: answered[0].done())
            return await park(run_id, claim)
        parked = await park(run_id, claim)
        if not answered:
            answered.append(asyncio.create_task(igni.answers(run_id, "ok", "approve")))
            await until(lambda: answered[0].done())
        return parked

    igni.store.park = parks  # type: ignore[method-assign]
    run_id = await igni.start("one")
    run = await igni.reaches(run_id, "completed")

    assert run.result["option"] == "approve"
    assert ("workflow_resumed" in _types(igni, run_id)) == (moment == "after")


async def test_closing_igni_puts_a_waiting_run_away_at_once(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workflow_run, "PARK_AFTER_SECONDS", 30)
    project.script("one", ONE % "return")
    igni = project.igni()
    run_id = await igni.start("one")
    await igni.asked("ok")
    run = igni.runner._registry.get(run_id)  # noqa: SLF001 — nothing else says so
    await until(lambda: run._parkable)  # noqa: SLF001
    await igni.runner.close()

    assert (await igni.store.get(run_id)).state is DurableRunState.WAITING
    assert igni.read(run_id).state == "waiting"


async def test_a_run_is_not_put_away_while_a_lane_works_or_a_timer_runs(project: Project) -> None:
    project.script(
        "lanes",
        """return await parallel([
          () => ask({ key: 'ok', title: 'Go on?', onExpire: 'return' }).then((d) => d.option),
          () => agent('slow'),
          async () => { await new Promise((done) => setTimeout(done, 700)); return 'timer' },
        ])""",
    )
    done = asyncio.Event()

    async def slow() -> str:
        await done.wait()
        return "slow"

    project.work.answers["slow"] = slow
    igni = project.igni()
    run_id = await igni.start("lanes")
    await igni.asked("ok")
    await asyncio.sleep(0.4)
    assert "workflow_waiting" not in _types(igni, run_id)
    done.set()
    await asyncio.sleep(0.2)
    assert "workflow_waiting" not in _types(igni, run_id), "the timer still runs"
    await igni.reaches(run_id, "waiting")

    await igni.answers(run_id, "ok", "approve")
    assert (await igni.reaches(run_id, "completed")).result == ["approve", "slow", "timer"]
    assert project.work.prompts == ["slow"]


async def test_one_of_two_questions_answered_leaves_the_other_open(project: Project) -> None:
    project.script(
        "two",
        """return (await Promise.all(['a', 'b'].map((key) =>
          ask({ key, title: key, onExpire: 'return' })))).map((d) => d.option)""",
    )
    igni = project.igni()
    run_id = await igni.start("two")
    await igni.reaches(run_id, "waiting")
    [_, b] = igni.read(run_id).waits
    await igni.answers(run_id, "a", "reject")
    await until(lambda: igni.read(run_id).waits == [b])
    assert (await igni.reaches(run_id, "waiting")).waits == [b], "with the same deadline"

    await igni.answers(run_id, "b", "approve")
    assert (await igni.reaches(run_id, "completed")).result == ["reject", "approve"]


async def test_a_waiting_run_outlives_fifty_later_ones(project: Project) -> None:
    project.script("one", ONE % "return")
    project.script("quick", "return 1")
    igni = project.igni()
    run_id = await igni.start("one")
    await igni.reaches(run_id, "waiting")
    log = igni.chat().event_log
    old = igni.records(run_id)[0]
    for n in range(60):
        payload = old.model_copy(update={"workflow_run_id": f"wf_{n}", "payload": {}})
        log.append(type(log[0])(seq=1000 + n, payload=payload))
    await igni.rests(await igni.start("quick"))

    await igni.answers(run_id, "ok", "approve")
    assert (await igni.reaches(run_id, "completed")).result["option"] == "approve"


# ── Answers ───────────────────────────────────────────────────────


async def test_of_two_answers_at_once_one_is_taken_and_the_other_is_told(project: Project) -> None:
    project.script("one", ONE % "return")
    igni, other = project.igni(), project.igni()
    run_id = await igni.start("one")
    await igni.reaches(run_id, "waiting")

    results = await asyncio.gather(
        igni.answers(run_id, "ok", "approve", by="ana"),
        other.answers(run_id, "ok", "reject", by="bo"),
        return_exceptions=True,
    )

    [refused] = [r for r in results if r is not None]
    assert isinstance(refused, ValueError) and "already answered" in str(refused)
    row = await igni.store.wait(run_id, "ok")
    taken = "ana" if results[0] is None else "bo"
    assert row.answered_by == taken and taken in str(refused)
    winner = igni if taken == "ana" else other
    run = await winner.reaches(run_id, "completed")
    assert (run.result["by"], run.result["option"]) == (row.answered_by, row.answer.option)
    assert (await igni.store.get(run_id)).claim == 2


async def test_an_answer_that_does_not_fit_is_refused_and_the_question_stays(
    project: Project,
) -> None:
    project.script("one", ONE % "return")
    igni = project.igni()
    run_id = await igni.start("one")
    await igni.reaches(run_id, "waiting")

    with pytest.raises(ValueError, match="takes 'approve', 'reject'"):
        await igni.answers(run_id, "ok", "maybe")
    with pytest.raises(ValueError, match="asks no question 'other'"):
        await igni.answers(run_id, "other", "approve")
    session = igni.chat("s-2")
    request = {"workflow_run_id": run_id, "key": "ok", "option": "approve"}
    with pytest.raises(ValueError, match="asks no question"):
        await igni.runner.answer(request=workflow_answer(request), session=session, by="ana")
    assert await igni.runner.waits(session=session) == []
    await igni.asked("ok")


def workflow_answer(request: dict[str, Any]) -> Any:
    from igni_core.backend.schemas_workflow_waits import WorkflowAnswerRequest

    return WorkflowAnswerRequest(**request)


@pytest.mark.parametrize("method", [RpcMethod.ANSWER_WORKFLOW_ASK, RpcMethod.RESUME_WORKFLOW_RUN])
@pytest.mark.parametrize("standing", list(Standing))
def test_only_the_person_or_a_program_they_let_approve_answers(
    method: RpcMethod, standing: Standing
) -> None:
    request = msg.RPCRequest(id="r", method=method, args={})
    request.mark_from("c-1", standing)
    refused = standing_policy.refusal(request) is not None
    # An agent reaches igni as a program at most.
    assert refused is (standing is Standing.PROGRAM)


async def test_an_answer_kept_while_nobody_could_go_on_from_it_is_found_by_the_keeper(
    project: Project,
) -> None:
    project.script("one", ONE % "return")
    igni = project.igni()
    run_id = await igni.start("one")
    await igni.reaches(run_id, "waiting")
    assert await igni.store.answer(run_id, "ok", WaitAnswer(option="approve"), by="", via="window")

    again = project.igni()
    await again.keeper.look()
    run = await again.reaches(run_id, "completed")
    assert (run.result["option"], run.result["by"]) == ("approve", None)


# ── Time ──────────────────────────────────────────────────────────


async def test_nobody_answering_is_told_as_that_and_never_as_an_approval(project: Project) -> None:
    project.script("one", ONE % "return")
    igni = project.igni()
    run_id = await igni.start("one")
    await igni.reaches(run_id, "waiting")
    await igni.runner.close()

    project.ahead = 3601
    again = project.igni()
    with pytest.raises(ValueError, match="the time to answer 'ok' has passed"):
        await again.answers(run_id, "ok", "approve")
    await again.keeper.look()
    run = await again.reaches(run_id, "completed")

    assert (run.result["status"], run.result["option"], run.result["by"]) == ("expired", None, None)
    assert (await again.store.wait(run_id, "ok")).state is WaitState.EXPIRED


async def test_a_question_that_must_be_answered_fails_the_run_and_is_asked_anew_on_resume(
    project: Project,
) -> None:
    project.script("one", ONE % "fail")
    igni = project.igni()
    run_id = await igni.start("one")
    await igni.reaches(run_id, "waiting")
    first = igni.read(run_id).waits[0]
    project.ahead = 3601
    await igni.keeper.look()
    failed = await igni.reaches(run_id, "failed")
    assert "nobody answered 'Go on?' in time" in failed.error

    await igni.runner.resume(
        request=WorkflowResumeRequest(workflow_run_id=run_id), session=igni.chat()
    )
    run = await igni.reaches(run_id, "waiting")
    [wait] = run.waits
    assert wait.expires_at >= first.expires_at + 3600 * 1000
    await igni.answers(run_id, "ok", "approve")
    assert (await igni.reaches(run_id, "completed")).result["option"] == "approve"


async def test_a_question_open_beside_a_step_that_failed_ends_with_the_run_and_is_asked_anew(
    project: Project,
) -> None:
    project.script(
        "lanes",
        """return await parallel([
          () => ask({ key: 'ok', title: 'Go on?', onExpire: 'return' }).then((d) => d.option),
          () => agent('b'),
        ])""",
    )
    project.work.answers["b"] = RuntimeError("down")
    igni = project.igni()
    run_id = await igni.start("lanes")
    assert (await igni.reaches(run_id, "failed")).waits == []
    assert await igni.runner.waits(session=igni.chat()) == []

    project.work.answers["b"] = "b"
    await igni.runner.resume(
        request=WorkflowResumeRequest(workflow_run_id=run_id), session=igni.chat()
    )
    await igni.reaches(run_id, "waiting")
    await igni.answers(run_id, "ok", "approve")
    assert (await igni.reaches(run_id, "completed")).result == ["approve", "b"]


async def test_a_time_waited_for_comes_by_the_wall_clock(project: Project) -> None:
    project.script(
        "later",
        """const at = (hours) => new Date(Date.now() + hours * 3600 * 1000)
        return await waitFor({ key: 'day', any: [{ until: at(48) }, { until: at(24).toISOString() }] })""",
    )
    igni = project.igni()
    run_id = await igni.start("later")
    run = await igni.reaches(run_id, "waiting")
    await igni.keeper.look()
    [wait] = run.waits
    assert (wait.kind, wait.expires_at) == ("wait", None)
    assert wait.until == pytest.approx((time.time() + 24 * 3600) * 1000, abs=30_000)
    assert ActivityRegistry.shared().wake_at() == datetime.fromtimestamp(wait.until / 1000, UTC)
    with pytest.raises(ValueError, match="asks no question"):
        await igni.answers(run_id, "day", "approve")

    project.ahead = 24 * 3600 + 60
    # A VM that comes back has its timers looked at again.
    igni.keeper.start()
    ActivityRegistry.shared().rearm()
    run = await igni.reaches(run_id, "completed")
    await igni.keeper.stop()
    assert run.result == {"status": "matched", "index": 1, "payload": None}


@pytest.mark.parametrize(
    ("on_expire", "state", "result"),
    [
        ("return", "completed", {"status": "expired", "index": None, "payload": None}),
        ("fail", "failed", None),
    ],
)
async def test_a_wait_may_give_up_before_its_time(
    project: Project, on_expire: str, state: str, result: Any
) -> None:
    project.script(
        "later",
        "return await waitFor({ key: 'day', until: '2999-01-01T00:00:00Z', "
        f"timeoutSeconds: 60, onExpire: '{on_expire}' }})",
    )
    igni = project.igni()
    run_id = await igni.start("later")
    await igni.reaches(run_id, "waiting")
    project.ahead = 61
    await igni.keeper.look()
    assert (await igni.reaches(run_id, state)).result == result


async def test_a_database_that_fails_when_a_time_comes_is_not_asked_without_pause(
    project: Project,
) -> None:
    project.script("one", ONE % "return")
    igni = project.igni()
    run_id = await igni.start("one")
    await igni.reaches(run_id, "waiting")
    await igni.keeper.look()
    project.ahead = 3601
    tries: list[float] = []

    async def fails() -> None:
        tries.append(time.monotonic())
        raise WorkflowSaveError("down")

    settle = igni.store.settle_due
    igni.store.settle_due = fails  # type: ignore[method-assign]
    igni.keeper.start()
    await asyncio.sleep(0.5)
    assert len(tries) == 1

    igni.store.settle_due = settle  # type: ignore[method-assign]
    igni.keeper.kick()
    await igni.reaches(run_id, "completed")
    await igni.keeper.stop()


async def test_a_time_already_past_is_no_wait_at_all(project: Project) -> None:
    project.script(
        "past", "return (await waitFor({ key: 'x', until: '2020-01-01T00:00:00Z' })).status"
    )
    igni = project.igni()
    igni.keeper.start()
    run_id = await igni.start("past")
    run = await igni.reaches(run_id, "completed")
    await igni.keeper.stop()
    assert run.result == "matched"


# ── Cancelled ─────────────────────────────────────────────────────


@pytest.mark.parametrize("park_after", [0.1, 30])
async def test_a_waiting_run_can_be_cancelled_and_takes_no_answer_then(
    project: Project, monkeypatch: pytest.MonkeyPatch, park_after: float
) -> None:
    monkeypatch.setattr(workflow_run, "PARK_AFTER_SECONDS", park_after)
    project.script("one", ONE % "return")
    igni = project.igni()
    run_id = await igni.start("one")
    await igni.asked("ok")
    if park_after < 1:
        await igni.reaches(run_id, "waiting")

    outcome = await igni.runner.cancel(run_id, session=igni.chat())
    run = await igni.reaches(run_id, "cancelled")

    assert outcome is WorkflowCancelOutcome.CANCELLED
    assert run.waits == []
    assert (await igni.store.wait(run_id, "ok")).state is WaitState.CANCELLED
    with pytest.raises(ValueError, match="has ended"):
        await igni.answers(run_id, "ok", "approve")


async def test_a_cancel_while_the_run_is_being_put_away_ends_it(project: Project) -> None:
    project.script("one", ONE % "return")
    igni = project.igni()
    park = igni.store.park
    cancels: list[asyncio.Task[Any]] = []

    async def parks(run_id: str, claim: int) -> bool:
        cancels.append(asyncio.create_task(igni.runner.cancel(run_id, session=igni.chat())))
        await asyncio.sleep(0.05)
        return await park(run_id, claim)

    igni.store.park = parks  # type: ignore[method-assign]
    run_id = await igni.start("one")
    await igni.reaches(run_id, "cancelled")

    assert await cancels[0] is WorkflowCancelOutcome.CANCELLED
    assert (await igni.store.get(run_id)).state is DurableRunState.CANCELLED


# ── What a script may ask for ─────────────────────────────────────


@pytest.mark.parametrize(
    ("call", "why"),
    [
        ("ask({ title: 'T', onExpire: 'return' })", "key is required"),
        ("ask({ key: 'k', onExpire: 'return' })", "title must be text"),
        ("ask({ key: 'k', title: 'T' })", "onExpire must be 'return' or 'fail'"),
        ("ask({ key: 'k', title: 'T', onExpire: 'approve' })", "onExpire must be"),
        ("ask({ key: 'k', title: 'T', onExpire: 'return', options: [] })", "1 to 6 answers"),
        ("ask({ key: 'k', title: 'T', onExpire: 'return', options: ['a', 'a'] })", "must differ"),
        ("ask({ key: 'k', title: 'T', onExpire: 'return', timeoutSeconds: 0 })", "timeoutSeconds"),
        ("ask({ key: 'k', title: 'T', onExpire: 'return', to: 'bo' })", "'to' is not available"),
        ("ask({ key: 'k', title: 'T', onExpire: 'return', about: {} })", "'about' is not avail"),
        ("ask({ key: 'k', title: 'T', onExpire: 'return', remind: 1 })", "no option 'remind'"),
        ("ask({ key: 'k', title: 'T', onExpire: 'return', body: {} })", "body must be text"),
        ("waitFor({ key: 'k' })", "either any or until"),
        ("waitFor({ key: 'k', until: '2027-01-01T09:00:00' })", "with an offset"),
        ("waitFor({ key: 'k', until: 'soon' })", "with an offset"),
        ("waitFor({ key: 'k', any: [{ event: 'x' }] })", "'event' is not available"),
        ("waitFor({ key: 'k', until: '2999-01-01T00:00Z', timeoutSeconds: 5 })", "onExpire must"),
    ],
)
async def test_a_call_that_could_not_be_kept_to_says_what_is_wrong(
    tmp_path: Path, call: str, why: str
) -> None:
    project = Project(DatabaseUrl.for_file(tmp_path / "w.db"), tmp_path / "project")
    project.script("bad", f"return await {call}")
    igni = project.igni()
    run = await igni.rests(await igni.start("bad"))
    assert run.state == "failed"
    assert why in run.error


@pytest.mark.parametrize("call", ["ask", "waitFor"])
async def test_a_workflow_that_is_not_durable_cannot_wait(tmp_path: Path, call: str) -> None:
    project = Project(DatabaseUrl.for_file(tmp_path / "w.db"), tmp_path / "project")
    project.script("plain", f"return await {call}({{ key: 'k' }})", meta="description: 'plain'")
    igni = project.igni()
    run = await igni.rests(await igni.start("plain"))
    assert run.error == f"{call}() needs meta.durable: true"
