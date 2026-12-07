"""A workflow ``agent()`` call the provider refuses fails with the provider's reason.

Customer bug D-B3: a ``schema`` whose objects lacked ``additionalProperties:
false`` went to Claude (Microsoft Foundry, through igni server's Messages
proxy), which answered 400. Agno returns a non-streamed run that failed as
``status=error`` with the error text as its content; the bridge parsed that
text as the answer and the script read "the answer is not JSON: Expecting
value". The failed run is now a refusal carrying the provider's message, and
a schema Claude's structured output would refuse is refused before the call,
unchanged: rewriting it would change what the model is asked for.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx2
import pytest

from igni_core.backend.workflow_agent_bridge import WorkflowAgentBridge
from igni_core.backend.workflow_provider_failure import ProviderFailure
from igni_core.backend.workflow_structured_output import StructuredOutput
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.config.logging_claude import LoggingClaude
from tests.workflow_agent_rig import ScriptedOpenAI, pool_agent, request, session_with

#: What igni server's ``/v1/messages`` answers when Foundry refuses the schema.
REFUSED = {
    "type": "error",
    "error": {
        "type": "invalid_request_error",
        "message": "The inference node refused the request (400): output_config.format.schema: "
        "For 'object' type, 'additionalProperties' must be explicitly set to false",
    },
}

CLOSED = {
    "type": "object",
    "properties": {
        "verdict": {"enum": ["pass", "fail"]},
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdict", "steps"],
    "additionalProperties": False,
}

OPEN = {
    "type": "object",
    "properties": {
        "verdict": {"enum": ["pass", "fail"]},
        "steps": {
            "type": "array",
            "items": {"type": "object", "properties": {"name": {"type": "string"}}},
        },
    },
    "required": ["verdict", "steps"],
}


class FakeMessagesApi:
    """An Anthropic Messages endpoint that answers every call with one status and body."""

    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self.body = body
        self.requests: list[dict[str, Any]] = []

    def handle(self, req: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(req.content))
        return httpx2.Response(self.status, json=self.body)

    def claude(self) -> LoggingClaude:
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(self.handle))
        return LoggingClaude(
            logger=MagicMock(),
            id="claude-sonnet-4-5",
            api_key="k",
            client_params={"base_url": "https://igni-server.test/anthropic"},
            http_client=client,
            max_tokens=1024,
            retries=0,
        )


def _ask(schema: dict[str, Any] | None) -> dict[str, Any]:
    fields: dict[str, Any] = {"id": "r1", "prompt": "Analyse IGN-7", "agent": "qa-ticket-analyst"}
    if schema is not None:
        fields["schema"] = schema
    return fields


def _bridge(settings: Any, tmp_path: Path, model: Any) -> WorkflowAgentBridge:
    analyst = pool_agent("qa-ticket-analyst", model, "You analyse tickets.")
    return WorkflowAgentBridge(
        session_with(settings, tmp_path, {"qa-ticket-analyst": analyst}), RunGate()
    )


async def test_a_schema_the_provider_refuses_fails_with_the_providers_reason(
    settings: Any, tmp_path: Path
) -> None:
    api = FakeMessagesApi(400, REFUSED)

    reply = await _bridge(settings, tmp_path, api.claude()).answer(request(_ask(CLOSED)))

    assert reply.ok is False
    assert reply.error == f"schema refused by the provider: {REFUSED['error']['message']}"
    [sent] = api.requests
    assert sent["output_config"]["format"] == {"type": "json_schema", "schema": CLOSED}


async def test_a_call_without_schema_the_provider_refuses_fails_too(
    settings: Any, tmp_path: Path
) -> None:
    body = {
        "type": "error",
        "error": {"type": "invalid_request_error", "message": "prompt is too long"},
    }
    api = FakeMessagesApi(400, body)

    reply = await _bridge(settings, tmp_path, api.claude()).answer(request(_ask(None)))

    assert reply.ok is False
    assert reply.error == "agent call failed: prompt is too long"


async def test_a_schema_with_an_open_object_is_refused_before_claude_is_called(
    settings: Any, tmp_path: Path
) -> None:
    api = FakeMessagesApi(200, {})

    reply = await _bridge(settings, tmp_path, api.claude()).answer(request(_ask(OPEN)))

    assert reply.ok is False
    assert reply.error == (
        "schema refused before the call: Claude's structured output needs "
        '"additionalProperties": false on every object in the schema; it is missing at '
        "#, #/properties/steps/items"
    )
    assert api.requests == []


async def test_an_openai_connection_takes_the_open_schema_unchanged(
    settings: Any, tmp_path: Path
) -> None:
    model = ScriptedOpenAI(['{"verdict": "pass", "steps": []}'])

    reply = await _bridge(settings, tmp_path, model).answer(request(_ask(OPEN)))

    assert reply.result == {"verdict": "pass", "steps": []}
    assert model.calls[0]["response_format"]["json_schema"]["schema"] == OPEN


@pytest.mark.parametrize(
    ("schema", "missing"),
    [
        (CLOSED, []),
        ({"type": "string"}, []),
        ({"properties": {"a": {"type": "string"}}}, ["#"]),
        ({"type": ["object", "null"], "additionalProperties": True}, ["#"]),
        (
            {
                "type": "object",
                "additionalProperties": False,
                "properties": {"a/b": {"anyOf": [{"type": "object"}, {"type": "null"}]}},
                "$defs": {"node": {"type": "object", "properties": {}}},
            },
            ["#/properties/a~1b/anyOf/0", "#/$defs/node"],
        ),
        (
            {"type": "array", "prefixItems": [{"type": "string"}, {"type": "object"}]},
            ["#/prefixItems/1"],
        ),
    ],
)
def test_every_open_object_is_named_by_its_path(schema: dict[str, Any], missing: list[str]) -> None:
    error = StructuredOutput(schema).provider_error(FakeMessagesApi(200, {}).claude())

    if not missing:
        assert error == ""
    else:
        assert error.endswith("it is missing at " + ", ".join(missing))


def test_an_sdk_error_with_a_python_dict_body_gives_its_message() -> None:
    failure = ProviderFailure.of(f"Error code: 400 - {REFUSED!r}")

    assert failure.status_code == 400
    assert failure.message == REFUSED["error"]["message"]
    assert failure.about_schema is True


def test_an_sdk_error_with_a_json_body_gives_its_message() -> None:
    failure = ProviderFailure.of('Error code: 401 - {"error": {"message": "bad key"}}')

    assert (failure.status_code, failure.message, failure.about_schema) == (401, "bad key", False)


def test_a_failure_that_is_not_an_sdk_error_is_said_as_it_is() -> None:
    failure = ProviderFailure.of("No model configured")

    assert failure.status_code is None
    assert failure.refusal(with_schema=True) == "agent call failed: No model configured"


def test_a_schema_word_in_a_call_without_schema_is_not_blamed_on_a_schema() -> None:
    failure = ProviderFailure.of(f"Error code: 400 - {REFUSED!r}")

    assert failure.refusal(with_schema=False).startswith("agent call failed: ")
