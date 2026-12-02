"""igni server's ``multimodal`` flag on a catalogue model becomes the entry's ``vision``, and the built model's."""

from __future__ import annotations

import httpx
import pytest

from igni_core.core.config.cloud_models import CloudModelCatalogClient
from igni_core.core.config.llm_call_logger import LlmCallLogger
from igni_core.core.config.provider_builders import AnthropicBuilder, OpenAILikeBuilder

_REAL_CLIENT = httpx.Client
API = "http://localhost:19010"


def _fetch(monkeypatch: pytest.MonkeyPatch, models: list[dict]):
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": models})

    monkeypatch.setattr(
        "httpx.Client", lambda **_: _REAL_CLIENT(transport=httpx.MockTransport(respond))
    )
    result = CloudModelCatalogClient(API, "tok").fetch()
    assert result.ok
    return {entry.model_id: entry for entry in result.entries}


def test_a_multimodal_model_is_a_vision_entry_on_either_wire(monkeypatch):
    entries = _fetch(
        monkeypatch,
        [
            {"id": "claude", "api": "anthropic", "multimodal": True},
            {"id": "gpt", "api": "openai", "multimodal": True},
        ],
    )

    assert entries["claude"].vision is True
    assert entries["gpt"].vision is True


def test_a_model_not_flagged_or_from_an_older_server_has_no_vision(monkeypatch):
    entries = _fetch(
        monkeypatch, [{"id": "igni", "multimodal": False}, {"id": "old", "api": "anthropic"}]
    )

    assert entries["igni"].vision is False
    assert entries["old"].vision is False


def test_the_flag_reaches_the_model_igni_builds(monkeypatch):
    entries = _fetch(
        monkeypatch,
        [
            {"id": "claude", "api": "anthropic", "multimodal": True},
            {"id": "gpt", "multimodal": True},
            {"id": "igni"},
        ],
    )

    def built(name: str, builder):
        return builder.build(entries[name], cloud_token="tok", llm_logger=LlmCallLogger())

    assert built("claude", AnthropicBuilder()).vision is True
    assert built("gpt", OpenAILikeBuilder()).vision is True
    assert built("igni", OpenAILikeBuilder()).vision is False
