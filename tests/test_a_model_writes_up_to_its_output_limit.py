"""A model is built with its real output limit: the entry's, igni server's, else its family's — never Agno's 8192."""

from __future__ import annotations

import httpx
import pytest

from igni_core.core.config.cloud_models import CloudModelCatalogClient
from igni_core.core.config.llm_call_logger import LlmCallLogger
from igni_core.core.config.model_entry import ModelRegistryEntry
from igni_core.core.config.provider_builders import (
    AnthropicBuilder,
    GeminiBuilder,
    OpenAILikeBuilder,
)

_REAL_CLIENT = httpx.Client
API = "http://localhost:19010"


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


class TestTheCloudCatalogue:
    def test_the_servers_max_output_tokens_becomes_the_entrys_max_tokens(self, monkeypatch):
        entries = _fetch(
            monkeypatch,
            [
                {"id": "claude-opus-5-5", "api": "anthropic", "max_output_tokens": 100_000},
                {"id": "gpt-5", "max_output_tokens": 50_000},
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

    def test_the_servers_limit_reaches_the_built_claude_model(self, monkeypatch):
        entries = _fetch(
            monkeypatch,
            [{"id": "claude-sonnet-5-5", "api": "anthropic", "max_output_tokens": 96_000}],
        )

        assert _built(entries["claude-sonnet-5-5"], AnthropicBuilder()).max_tokens == 96_000

    def test_a_claude_5_entry_from_an_older_server_is_not_built_with_8192(self, monkeypatch):
        entries = _fetch(monkeypatch, [{"id": "claude-opus-5-5", "api": "anthropic"}])

        model = _built(entries["claude-opus-5-5"], AnthropicBuilder())

        assert model.max_tokens == 128_000
        assert model.max_tokens != 8192

    def test_an_openai_wire_cloud_model_gets_its_family_limit(self, monkeypatch):
        entries = _fetch(monkeypatch, [{"id": "gpt-5"}, {"id": "claude-haiku-4-5"}])

        assert _built(entries["gpt-5"], OpenAILikeBuilder()).max_tokens == 128_000
        assert _built(entries["claude-haiku-4-5"], OpenAILikeBuilder()).max_tokens == 64_000


class TestTheFamilyDefault:
    @pytest.mark.parametrize(
        ("model_id", "limit"),
        [
            ("claude-opus-5-5", 128_000),
            ("claude-fable-5-1", 128_000),
            ("claude-sonnet-4-6", 128_000),
            ("claude-haiku-4-5", 64_000),
            ("claude-sonnet-4-5-20250929", 64_000),
            ("claude-opus-4-1-20250805", 32_000),
            ("claude-opus-4-20250514", 32_000),
            ("claude-3-haiku-20240307", 4_096),
            ("claude-some-future-model", 64_000),
            ("us.anthropic.claude-opus-5-5", 128_000),
            ("anthropic/claude-sonnet-5", 128_000),
            ("gpt-5", 128_000),
            ("gpt-5.1-codex", 128_000),
            ("openai/gpt-5-mini", 128_000),
            ("Claude-Opus-5", 128_000),
        ],
    )
    def test_a_known_family_has_its_maximum(self, model_id, limit):
        assert ModelRegistryEntry(model_id=model_id).output_limit() == limit

    @pytest.mark.parametrize("model_id", ["gpt-4o", "gemini-2.5-pro", "igni", "notclaude-x"])
    def test_an_unknown_family_has_none_and_is_left_to_the_provider(self, model_id):
        assert ModelRegistryEntry(model_id=model_id).output_limit() is None


class TestAnExplicitLimitWins:
    def test_a_configured_max_tokens_beats_the_family_default(self):
        entry = ModelRegistryEntry(model_id="claude-opus-5-5", max_tokens=4_000)

        assert entry.output_limit() == 4_000

    def test_a_pinned_registry_entry_keeps_its_max_tokens_over_the_servers(self, monkeypatch):
        entries = _fetch(monkeypatch, [{"id": "claude-opus-5-5", "max_output_tokens": 100_000}])
        pinned = ModelRegistryEntry(model_id="claude-opus-5-5", max_tokens=2_000)
        registry = {"claude-opus-5-5": pinned}

        CloudModelCatalogClient(API, "tok").merge_into(registry, entries=list(entries.values()))

        assert registry["claude-opus-5-5"].max_tokens == 2_000


class TestEveryProviderPath:
    def test_a_desktop_anthropic_entry_without_max_tokens_gets_the_family_limit(self):
        entry = ModelRegistryEntry(model_id="claude-opus-5-5", provider="anthropic", api_key="k")

        model = _built(entry, AnthropicBuilder())

        assert model.max_tokens == 128_000

    def test_a_desktop_openai_like_entry_without_max_tokens_gets_the_family_limit(self):
        entry = ModelRegistryEntry(model_id="gpt-5", url="http://llm.local/v1", api_key="k")

        assert _built(entry, OpenAILikeBuilder()).max_tokens == 128_000

    def test_an_explicit_max_tokens_reaches_each_built_model(self):
        anthropic = ModelRegistryEntry(
            model_id="claude-opus-5-5", provider="anthropic", api_key="k", max_tokens=1_234
        )
        openai = ModelRegistryEntry(model_id="gpt-5", api_key="k", max_tokens=1_234)

        assert _built(anthropic, AnthropicBuilder()).max_tokens == 1_234
        assert _built(openai, OpenAILikeBuilder()).max_tokens == 1_234

    def test_gemini_gets_the_limit_under_its_own_name(self):
        builder = GeminiBuilder()
        entry = ModelRegistryEntry(model_id="openai/gpt-5", provider="gemini", api_key="g")

        kwargs = builder._build_kwargs(entry, cloud_token=None)

        assert kwargs["max_output_tokens"] == 128_000
        assert "max_tokens" not in kwargs
