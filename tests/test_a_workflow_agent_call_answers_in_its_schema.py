"""A workflow ``agent()`` call with a ``schema`` gets the validated object back.

The runtime used to keep the schema to itself (only its key names reached
an event), so ``(await agent(p, {schema})).verdict`` read free text. The
schema now goes to the provider as its own structured output, and the
answer is checked against it: the script gets the object, or ``ok=false``
saying where the answer broke the schema.

Only native structured output is used. A model class Agno would answer by
adding JSON instructions to the prompt is refused before it is called:
the model contract is frozen, and that is text the model never saw.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agno.models.anthropic import Claude
from agno.utils.prompts import get_json_output_prompt

from igni_core.backend.workflow_agent_bridge import WorkflowAgentBridge
from igni_core.backend.workflow_structured_output import StructuredOutput
from igni_core.core.config.group_policy.gate import RunGate
from tests.workflow_agent_rig import (
    PlainModel,
    ScriptedOpenAI,
    pool_agent,
    request,
    session_with,
    system_text,
)

VERDICT = {
    "type": "object",
    "properties": {
        "verdict": {"enum": ["pass", "fail"]},
        "failures": {"type": "integer", "minimum": 0},
    },
    "required": ["verdict", "failures"],
}


def _ask(schema: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {"id": "r1", "prompt": "Test IGN-1", "agent": "qa-tester", "schema": schema, **fields}


def _rig(settings: Any, tmp_path: Path, model: Any):  # type: ignore[no-untyped-def]
    tester = pool_agent("qa-tester", model, "You test tickets.")
    return session_with(settings, tmp_path, {"qa-tester": tester}), tester


async def test_the_script_gets_the_object_the_provider_was_held_to(
    settings: Any, tmp_path: Path
) -> None:
    model = ScriptedOpenAI(['{"verdict": "fail", "failures": 2}'])
    session, _ = _rig(settings, tmp_path, model)

    reply = await WorkflowAgentBridge(session, RunGate()).answer(request(_ask(VERDICT)))

    assert reply.ok is True
    assert reply.result == {"verdict": "fail", "failures": 2}
    [call] = model.calls
    assert call["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "workflow_result", "schema": VERDICT},
    }


async def test_no_json_instructions_are_added_to_the_prompt(settings: Any, tmp_path: Path) -> None:
    model = ScriptedOpenAI(['{"verdict": "pass", "failures": 0}'])
    session, _ = _rig(settings, tmp_path, model)

    await WorkflowAgentBridge(session, RunGate()).answer(request(_ask(VERDICT)))

    [call] = model.calls
    assert get_json_output_prompt(VERDICT).strip() not in system_text(call)
    assert "JSON" not in system_text(call)


async def test_an_answer_that_breaks_the_schema_is_refused_saying_where(
    settings: Any, tmp_path: Path
) -> None:
    session, _ = _rig(settings, tmp_path, ScriptedOpenAI(['{"verdict": "maybe", "failures": 1}']))

    reply = await WorkflowAgentBridge(session, RunGate()).answer(request(_ask(VERDICT)))

    assert reply.ok is False
    assert reply.error is not None
    assert reply.error.startswith("the answer does not match the schema at verdict:")


async def test_an_answer_that_is_not_json_is_refused(settings: Any, tmp_path: Path) -> None:
    session, _ = _rig(settings, tmp_path, ScriptedOpenAI(["It failed twice."]))

    reply = await WorkflowAgentBridge(session, RunGate()).answer(request(_ask(VERDICT)))

    assert reply.ok is False
    assert (reply.error or "").startswith("the answer is not JSON:")


async def test_a_model_without_native_structured_output_is_refused_uncalled(
    settings: Any, tmp_path: Path
) -> None:
    model = PlainModel()
    session, _ = _rig(settings, tmp_path, model)

    reply = await WorkflowAgentBridge(session, RunGate()).answer(request(_ask(VERDICT)))

    assert reply.ok is False
    assert reply.error == (
        "the model connection for this agent (plain-model) does not support "
        "structured output; call agent() without schema"
    )
    assert model.calls == 0


async def test_a_schema_that_is_not_a_json_schema_is_refused(settings: Any, tmp_path: Path) -> None:
    model = ScriptedOpenAI([])
    session, _ = _rig(settings, tmp_path, model)

    reply = await WorkflowAgentBridge(session, RunGate()).answer(request(_ask({"type": "objekt"})))

    assert reply.ok is False
    assert (reply.error or "").startswith("schema is not a valid JSON Schema:")
    assert model.calls == []


async def test_the_pool_agent_is_left_without_the_calls_format(
    settings: Any, tmp_path: Path
) -> None:
    session, tester = _rig(
        settings, tmp_path, ScriptedOpenAI(['{"verdict": "pass", "failures": 0}'])
    )

    await WorkflowAgentBridge(session, RunGate()).answer(request(_ask(VERDICT)))

    assert tester.output_schema is None


async def test_the_main_team_answers_a_schema_call_on_a_copy(settings: Any, tmp_path: Path) -> None:
    model = ScriptedOpenAI(['{"verdict": "pass", "failures": 0}'])
    team = pool_agent("main", model, "You lead.")
    session, _ = _rig(settings, tmp_path, ScriptedOpenAI([]))
    session.main_team = team

    reply = await WorkflowAgentBridge(session, RunGate()).answer(
        request({"id": "r1", "prompt": "Test IGN-1", "schema": VERDICT})
    )

    assert reply.result == {"verdict": "pass", "failures": 0}
    assert model.calls[0]["response_format"]["json_schema"]["schema"] == VERDICT
    # The team's other calls are not answered in this format.
    assert team.output_schema is None


def test_a_claude_connection_gets_anthropics_format() -> None:
    model = Claude(id="claude-sonnet-4-5", api_key="k")

    assert StructuredOutput(VERDICT).response_format(model) == {
        "type": "json_schema",
        "schema": VERDICT,
    }


def test_a_claude_model_agno_marks_unsupported_gets_none() -> None:
    model = Claude(id="claude-sonnet-4-5", api_key="k")
    model.supports_native_structured_outputs = False

    assert StructuredOutput(VERDICT).response_format(model) is None


class _TextTeam:
    """A team whose answer comes back as the JSON text, not a parsed object."""

    def __init__(self, text: str) -> None:
        self.model = ScriptedOpenAI([])
        self.output_schema: Any = None
        self._text = text

    async def arun(self, prompt: Any, stream: bool = False, session_id: str = "") -> str:
        return self._text


async def test_an_answer_given_as_json_text_reaches_the_script_as_the_object(
    settings: Any, tmp_path: Path
) -> None:
    session, _ = _rig(settings, tmp_path, ScriptedOpenAI([]))
    session.main_team = _TextTeam('{"verdict": "pass", "failures": 0}')

    reply = await WorkflowAgentBridge(session, RunGate()).answer(
        request({"id": "r1", "prompt": "Test IGN-1", "schema": VERDICT})
    )

    assert reply.result == {"verdict": "pass", "failures": 0}
