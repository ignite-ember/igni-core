"""A model is built with the output limit igni server or its entry names, and no model name decides one.

The server reports each model's ``max_output_tokens`` (an admin's, the
connection's, or what the provider listed). With none, an OpenAI-compatible
request carries no ``max_tokens`` and the provider's own maximum applies;
Anthropic's Messages API requires one, so it gets
``ANTHROPIC_FALLBACK_MAX_TOKENS`` and a warning, once a model.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import httpx
import pytest

from igni_core.core.config.cloud_models import CloudModelCatalogClient
from igni_core.core.config.llm_call_logger import LlmCallLogger
from igni_core.core.config.model_entry import ModelRegistryEntry
from igni_core.core.config.output_limits.constants import ANTHROPIC_FALLBACK_MAX_TOKENS
from igni_core.core.config.provider_builders import (
    AnthropicBuilder,
    GeminiBuilder,
    OpenAILikeBuilder,
)

_REAL_CLIENT = httpx.Client
API = "http://localhost:19010"
FALLBACK_WARNING = "No max output is known for"


def _fetch(monkeypatch: pytest.MonkeyPatch, models: list[dict]) -> dict[str, ModelRegistryEntry]:
    def respond(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": models})

    monkeypatch.setattr(
        "httpx.Client", lambda **_: _REAL_CLIENT(transport=httpx.MockTransport(respond))
    )
    result = CloudModelCatalogClient(API, "tok").fetch()
    assert result.ok
    return {entry.model_id: entry for entry in result.entries}


def _built(entry: ModelRegistryEntry, builder):
    return builder.build(entry, cloud_token="tok", llm_logger=LlmCallLogger())


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if FALLBACK_WARNING in r.getMessage()]


class TestTheCloudCatalogue:
    def test_the_servers_max_output_tokens_becomes_the_entrys_max_tokens(self, monkeypatch):
        entries = _fetch(
            monkeypatch,
            [
                {"id": "claude-opus-5-5", "api": "anthropic", "max_output_tokens": 100_000},
                {"id": "gpt-5", "max_output_tokens": 50_000, "max_output_tokens_source": "set"},
            ],
        )

        assert entries["claude-opus-5-5"].max_tokens == 100_000
        assert entries["gpt-5"].max_tokens == 50_000

    @pytest.mark.parametrize("value", [None, 0, -5, "lots", True])
    def test_a_null_or_unusable_value_is_no_limit_and_keeps_the_catalogue(self, monkeypatch, value):
        entries = _fetch(monkeypatch, [{"id": "claude-opus-5-5", "max_output_tokens": value}])

        assert entries["claude-opus-5-5"].max_tokens is None

    def test_an_older_server_without_the_field_still_lists_the_model(self, monkeypatch):
        entries = _fetch(monkeypatch, [{"id": "claude-opus-5-5", "api": "anthropic"}])

        assert entries["claude-opus-5-5"].max_tokens is None

    def test_the_servers_limit_reaches_the_built_claude_model(self, monkeypatch, caplog):
        entries = _fetch(
            monkeypatch,
            [{"id": "claude-sonnet-5-5", "api": "anthropic", "max_output_tokens": 96_000}],
        )

        assert _built(entries["claude-sonnet-5-5"], AnthropicBuilder()).max_tokens == 96_000
        assert _warnings(caplog) == []

    def test_the_servers_limit_reaches_the_built_openai_wire_model(self, monkeypatch):
        entries = _fetch(monkeypatch, [{"id": "MiniMax-M2", "max_output_tokens": 128_000}])

        assert _built(entries["MiniMax-M2"], OpenAILikeBuilder()).max_tokens == 128_000


class TestNoneKnown:
    def test_an_openai_wire_model_sends_no_max_tokens_whatever_its_name(self, monkeypatch):
        entries = _fetch(monkeypatch, [{"id": "gpt-5"}, {"id": "claude-haiku-4-5"}, {"id": "m"}])

        for name in ("gpt-5", "claude-haiku-4-5", "m"):
            builder = OpenAILikeBuilder()
            assert _built(entries[name], builder).max_tokens is None
            assert "max_tokens" not in builder._build_kwargs(entries[name], cloud_token="tok")

    def test_a_messages_api_model_gets_the_fallback(self, monkeypatch, caplog):
        entries = _fetch(monkeypatch, [{"id": "claude-opus-5-5", "api": "anthropic"}])

        with caplog.at_level(logging.WARNING):
            model = _built(entries["claude-opus-5-5"], AnthropicBuilder())

        assert ANTHROPIC_FALLBACK_MAX_TOKENS == 8192
        assert model.max_tokens == ANTHROPIC_FALLBACK_MAX_TOKENS
        assert _warnings(caplog) == [
            "No max output is known for 'claude-opus-5-5', and the Messages API requires one: "
            "using 8192. Set a max output on its connection in the portal, or max_tokens on its entry."
        ]

    def test_the_fallback_is_logged_once_a_model(self, caplog):
        builder = AnthropicBuilder()
        opus = ModelRegistryEntry(model_id="claude-opus-5-5", provider="anthropic", api_key="k")
        haiku = ModelRegistryEntry(model_id="claude-haiku-4-5", provider="anthropic", api_key="k")

        with caplog.at_level(logging.WARNING):
            for entry in (opus, opus, haiku, opus):
                assert _built(entry, builder).max_tokens == ANTHROPIC_FALLBACK_MAX_TOKENS

        assert [m.split("'")[1] for m in _warnings(caplog)] == [
            "claude-opus-5-5",
            "claude-haiku-4-5",
        ]

    def test_gemini_sends_none_either(self):
        entry = ModelRegistryEntry(model_id="openai/gpt-5", provider="gemini", api_key="g")

        kwargs = GeminiBuilder()._build_kwargs(entry, cloud_token=None)

        assert "max_output_tokens" not in kwargs
        assert "max_tokens" not in kwargs


class TestAnExplicitLimitWins:
    def test_a_pinned_registry_entry_keeps_its_max_tokens_over_the_servers(self, monkeypatch):
        entries = _fetch(monkeypatch, [{"id": "claude-opus-5-5", "max_output_tokens": 100_000}])
        pinned = ModelRegistryEntry(model_id="claude-opus-5-5", max_tokens=2_000)
        registry = {"claude-opus-5-5": pinned}

        CloudModelCatalogClient(API, "tok").merge_into(registry, entries=list(entries.values()))

        assert registry["claude-opus-5-5"].max_tokens == 2_000

    def test_an_explicit_max_tokens_reaches_each_built_model(self, caplog):
        anthropic = ModelRegistryEntry(
            model_id="claude-opus-5-5", provider="anthropic", api_key="k", max_tokens=1_234
        )
        openai = ModelRegistryEntry(model_id="gpt-5", api_key="k", max_tokens=1_234)
        gemini = ModelRegistryEntry(
            model_id="gemini-2.5-pro", provider="gemini", api_key="g", max_tokens=1_234
        )

        assert _built(anthropic, AnthropicBuilder()).max_tokens == 1_234
        assert _built(openai, OpenAILikeBuilder()).max_tokens == 1_234
        assert GeminiBuilder()._build_kwargs(gemini, cloud_token=None)["max_output_tokens"] == 1_234
        assert _warnings(caplog) == []


def test_no_model_name_decides_a_limit_anywhere_in_igni_core():
    """The family table is gone: no source maps a model family to a maximum output."""
    src = Path(__file__).resolve().parent.parent / "src" / "igni_core"
    table = re.compile(
        r"FAMILY_MAX_OUTPUT|family_output_limit|['\"](claude-|gpt-5)[^'\"]*['\"]\s*:\s*\d"
    )
    offenders = [str(p) for p in src.rglob("*.py") if table.search(p.read_text(encoding="utf-8"))]

    assert offenders == []
