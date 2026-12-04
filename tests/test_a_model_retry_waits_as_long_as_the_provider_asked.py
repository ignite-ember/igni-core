"""A rate-limited model call is retried after the wait the provider asked for.

Agno retried a failed model call one second later, whatever the provider
said, so a provider answering 429 with "Please wait 60 seconds before
retrying" saw three retries inside three seconds and the agent's run
failed. The model igni builds now reads the wait (the ``Retry-After``
header, or the message) and sleeps it before the retry, up to a cap.

The model is igni's real OpenAI-compatible one over a real OpenAI client;
only the HTTP transport is scripted, and only the sleep is recorded.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from agno.models.message import Message

from igni_core.core.config.llm_call_logger import LlmCallLogger
from igni_core.core.config.logging_model import LoggingModel
from igni_core.core.config.provider_wait import ProviderWait

_REPLY = {
    "id": "c1",
    "object": "chat.completion",
    "created": 0,
    "model": "m",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "done"},
            "finish_reason": "stop",
        }
    ],
}


def _model(tmp_path: Path, answers: list[httpx.Response]) -> LoggingModel:
    def answer(request: httpx.Request) -> httpx.Response:
        return answers.pop(0)

    model = LoggingModel(
        logger=LlmCallLogger(log_dir=tmp_path),
        id="m",
        base_url="https://models.example.test/v1",
        api_key="k",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(answer)),
    )
    model.retries = 2
    return model


def _limited(
    headers: dict[str, str] | None = None, message: str = "Rate limited"
) -> httpx.Response:
    return httpx.Response(
        429, headers=headers or {}, content=json.dumps({"error": {"message": message}})
    )


@pytest.fixture
def slept(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    delays: list[float] = []

    async def record(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr("agno.models.base.asyncio.sleep", record)
    return delays


async def _ask(model: LoggingModel) -> Any:
    return await model.aresponse(messages=[Message(role="user", content="hi")])


async def test_the_retry_after_header_is_waited(tmp_path: Path, slept: list[float]) -> None:
    model = _model(tmp_path, [_limited({"retry-after": "7"}), httpx.Response(200, json=_REPLY)])

    reply = await _ask(model)

    assert reply.content == "done"
    assert slept == [7.0]


async def test_retry_after_ms_is_read_in_milliseconds(tmp_path: Path, slept: list[float]) -> None:
    model = _model(
        tmp_path, [_limited({"retry-after-ms": "2500"}), httpx.Response(200, json=_REPLY)]
    )

    await _ask(model)

    assert slept == [2.5]


async def test_a_wait_the_message_names_is_waited(tmp_path: Path, slept: list[float]) -> None:
    model = _model(
        tmp_path,
        [
            _limited(message="Please wait 60 seconds before retrying."),
            httpx.Response(200, json=_REPLY),
        ],
    )

    await _ask(model)

    assert slept == [60.0]


async def test_a_longer_wait_is_cut_to_the_cap(tmp_path: Path, slept: list[float]) -> None:
    model = _model(tmp_path, [_limited({"retry-after": "900"}), httpx.Response(200, json=_REPLY)])

    await _ask(model)

    assert slept == [ProviderWait.CAP_SECONDS]


async def test_without_a_wait_the_retry_keeps_its_own_delay(
    tmp_path: Path, slept: list[float]
) -> None:
    model = _model(tmp_path, [_limited(), _limited(), httpx.Response(200, json=_REPLY)])

    await _ask(model)

    assert slept == [1, 1]


async def test_each_retry_waits_what_its_own_failure_asked(
    tmp_path: Path, slept: list[float]
) -> None:
    model = _model(
        tmp_path,
        [_limited({"retry-after": "5"}), _limited(), httpx.Response(200, json=_REPLY)],
    )

    await _ask(model)

    assert slept == [5.0, 1]
