"""A vision model sees the image ``read_document`` opens; a text-only model is told what it always was.

Each test runs an Agno agent with the ``read_document`` toolkit over the
model class igni builds for the provider, with the network replaced, and
reads the request that carries the tool's result: Anthropic gets the image
inside the ``tool_result``, Chat Completions in a user message after it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest
from agno.agent import Agent
from agno.media import Image
from agno.models.message import Message

from igni_core.core.config.llm_call_logger import LlmCallLogger
from igni_core.core.config.model_entry import ModelRegistryEntry
from igni_core.core.config.provider_builders import AnthropicBuilder, OpenAILikeBuilder
from igni_core.core.config.tool_result_images import ToolResultImages
from igni_core.core.documents.image_file import ImageFile
from igni_core.core.documents.notes import DocumentNotes
from igni_core.core.tools.read_document import ReadDocumentTools

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MEDIA = FIXTURES / "media"
FROZEN_DESCRIPTION = next(
    d["description"]
    for d in json.loads((FIXTURES / "contracts" / "builtin-tool-definitions.json").read_text())
    if d["name"] == "read_document"
)
FORMATS = [
    ("seven-by-three.png", "image/png"),
    ("seven-by-three.jpg", "image/jpeg"),
    ("seven-by-three.gif", "image/gif"),
    ("seven-by-three.webp", "image/webp"),
]


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    for name, _ in FORMATS:
        shutil.copy(MEDIA / name, path / name)
    return path.resolve()


def _entry(provider: str, *, vision: bool) -> ModelRegistryEntry:
    return ModelRegistryEntry(
        provider=provider, model_id="m", api_key="k", url="http://model.test/v1", vision=vision
    )


def _unsupported(path: Path) -> str:
    return DocumentNotes.unsupported(str(path))


# ── Anthropic ────────────────────────────────────────────────────────


def _anthropic_run(project: Path, name: str, *, vision: bool) -> list[dict[str, Any]]:
    """The Messages API bodies one ``read_document`` call and its answer send."""
    import httpx2

    bodies: list[dict[str, Any]] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            content = [
                {"type": "tool_use", "id": "tu_1", "name": "read_document", "input": {"path": name}}
            ]
            stop = "tool_use"
        else:
            content, stop = [{"type": "text", "text": "seen"}], "end_turn"
        return httpx2.Response(
            200,
            json={
                "id": f"msg_{len(bodies)}",
                "type": "message",
                "role": "assistant",
                "model": "m",
                "content": content,
                "stop_reason": stop,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    model = AnthropicBuilder().build(
        _entry("anthropic", vision=vision), cloud_token=None, llm_logger=LlmCallLogger()
    )
    model.http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
    agent = Agent(model=model, tools=[ReadDocumentTools(base_dir=str(project))])

    asyncio.run(agent.arun("look at it"))
    assert len(bodies) == 2
    return bodies


def _tool_result(body: dict[str, Any]) -> dict[str, Any]:
    blocks = [
        block
        for message in body["messages"]
        if isinstance(message["content"], list)
        for block in message["content"]
        if block.get("type") == "tool_result"
    ]
    assert len(blocks) == 1
    return blocks[0]


@pytest.mark.parametrize(("name", "mime"), FORMATS)
def test_a_vision_claude_gets_the_image_inside_the_tool_result(project, name, mime):
    body = _anthropic_run(project, name, vision=True)[1]

    result = _tool_result(body)
    text, image = result["content"]
    assert text == {"type": "text", "text": DocumentNotes.image(str(project / name), "7x3 px")}
    assert image["type"] == "image"
    assert image["source"]["media_type"] == mime
    assert base64.b64decode(image["source"]["data"]) == (project / name).read_bytes()
    # The image goes inside the result, not in a separate user message.
    assert ToolResultImages.FOLLOW_UP not in json.dumps(body)


def test_a_text_only_claude_is_told_the_format_is_not_read(project):
    body = _anthropic_run(project, "seven-by-three.png", vision=False)[1]

    assert _tool_result(body)["content"] == _unsupported(project / "seven-by-three.png")
    assert '"image"' not in json.dumps(body)
    (tool,) = [t for t in body["tools"] if t["name"] == "read_document"]
    assert tool["description"] == FROZEN_DESCRIPTION


# ── Chat Completions ─────────────────────────────────────────────────


def _openai_run(project: Path, name: str, *, vision: bool) -> list[dict[str, Any]]:
    """The Chat Completions bodies one ``read_document`` call and its answer send."""
    bodies: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            message: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "read_document",
                            "arguments": json.dumps({"path": name}),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        else:
            message, finish = {"role": "assistant", "content": "seen"}, "stop"
        return httpx.Response(
            200,
            json={
                "id": "c",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [{"index": 0, "finish_reason": finish, "message": message}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    model = OpenAILikeBuilder().build(
        _entry("openai_like", vision=vision), cloud_token=None, llm_logger=LlmCallLogger()
    )
    model.http_client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    agent = Agent(model=model, tools=[ReadDocumentTools(base_dir=str(project))])

    asyncio.run(agent.arun("look at it"))
    assert len(bodies) == 2
    return bodies


@pytest.mark.parametrize(("name", "mime"), FORMATS)
def test_a_vision_chat_model_gets_the_image_after_the_tool_result(project, name, mime):
    messages = _openai_run(project, name, vision=True)[1]["messages"]

    tool_at = next(i for i, m in enumerate(messages) if m["role"] == "tool")
    assert messages[tool_at]["content"] == DocumentNotes.image(str(project / name), "7x3 px")
    follow = messages[tool_at + 1]
    assert follow["role"] == "user"
    text, image = follow["content"]
    assert text == {"type": "text", "text": ToolResultImages.FOLLOW_UP}
    data = (project / name).read_bytes()
    assert image["image_url"]["url"] == f"data:{mime};base64,{base64.b64encode(data).decode()}"


def test_a_text_only_chat_model_is_told_the_format_is_not_read(project):
    body = _openai_run(project, "seven-by-three.png", vision=False)[1]
    messages = body["messages"]
    (sent,) = [t for t in body["tools"] if t["function"]["name"] == "read_document"]
    assert sent["function"]["description"] == FROZEN_DESCRIPTION

    tool = next(m for m in messages if m["role"] == "tool")
    assert tool["content"] == _unsupported(project / "seven-by-three.png")
    assert "image_url" not in json.dumps(messages)
    assert ToolResultImages.FOLLOW_UP not in json.dumps(messages)


# ── the limits ───────────────────────────────────────────────────────


def _read(project: Path, name: str, *, vision: bool) -> Any:
    return ReadDocumentTools(base_dir=str(project))._read(name, "", vision)


def test_an_image_over_the_size_cap_is_refused_as_too_large(project, monkeypatch):
    monkeypatch.setattr(ImageFile, "MAX_BYTES", 100)
    big = project / "big.png"
    big.write_bytes((project / "seven-by-three.png").read_bytes() + b"\0" * 200)

    assert _read(project, "big.png", vision=True) == DocumentNotes.too_large(str(big))


def test_an_image_wider_than_a_provider_takes_is_refused_as_too_large(project, monkeypatch):
    monkeypatch.setattr(ImageFile, "MAX_SIDE", 6)

    path = project / "seven-by-three.png"
    assert _read(project, "seven-by-three.png", vision=True) == DocumentNotes.too_large(str(path))


def test_a_file_named_as_an_image_that_is_not_one_gets_the_old_note(project):
    (project / "fake.png").write_bytes(b"\0\1\2 not an image")

    assert _read(project, "fake.png", vision=True) == _unsupported(project / "fake.png")


def test_a_vision_model_still_may_not_read_an_image_outside_the_project(project, tmp_path):
    outside = tmp_path / "elsewhere.png"
    shutil.copy(MEDIA / "seven-by-three.png", outside)

    assert _read(project, str(outside), vision=True) == DocumentNotes.outside_project(
        str(outside.resolve())
    )


def test_a_vision_model_still_may_not_read_a_key_named_as_an_image(project):
    keys = project / ".ssh"
    keys.mkdir()
    key = keys / "id_rsa.png"
    shutil.copy(MEDIA / "seven-by-three.png", key)

    assert _read(project, ".ssh/id_rsa.png", vision=True) == DocumentNotes.protected(str(key))


# ── a history that moves between providers ───────────────────────────


def _image() -> Image:
    return Image(content=(MEDIA / "seven-by-three.png").read_bytes(), mime_type="image/png")


def _history() -> list[Message]:
    calls = [
        {
            "id": f"c{i}",
            "type": "function",
            "function": {"name": "read_document", "arguments": "{}"},
        }
        for i in (1, 2)
    ]
    return [
        Message(role="user", content="look"),
        Message(role="assistant", content="", tool_calls=calls),
        Message(role="tool", content="a", tool_call_id="c1", images=[_image()]),
        Message(role="tool", content="b", tool_call_id="c2"),
        Message(role="assistant", content="seen"),
    ]


def test_a_text_only_chat_model_is_sent_no_image_a_claude_run_left_on_a_tool_message():
    history = _history()

    sent = ToolResultImages.chat_completions(history, vision=False)

    assert [m.role for m in sent] == [m.role for m in history]
    assert not any(m.images for m in sent)
    assert history[2].images, "the run's own message keeps its image"


def test_a_vision_chat_model_gets_such_an_image_after_the_last_tool_result():
    sent = ToolResultImages.chat_completions(_history(), vision=True)

    assert [m.role for m in sent] == ["user", "assistant", "tool", "tool", "user", "assistant"]
    assert sent[4].content == ToolResultImages.FOLLOW_UP
    assert sent[4].images is not None and len(sent[4].images) == 1
    assert not sent[2].images


def test_a_history_with_no_tool_images_is_the_same_list():
    history = [Message(role="user", content="hi")]

    assert ToolResultImages.chat_completions(history, vision=True) is history
    assert ToolResultImages.anthropic(history) is history
