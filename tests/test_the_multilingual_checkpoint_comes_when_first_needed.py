"""Laya's multilingual checkpoint is fetched the first time a decision needs it, never offline.

The install step fetches ``typed-decisions`` and ``english`` only. A
decision Laya routes to ``multilingual`` before that checkpoint is here
is answered by ``english``, and the first one starts one background
download. Offline or air-gapped, nothing is fetched.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import pytest
from huggingface_hub import constants as hub

from igni_core.core.decisions.schemas import DecisionRequest
from igni_core.decisions_server.model import BUNDLE_REPO, LayaModel
from igni_core.decisions_server.multilingual import MultilingualCheckpoint

RESULT = {
    "answers": {"urgent": {"type": "noul", "noul": 0.8}},
    "usage": {},
    "routing": {"model": "english"},
}
REQUEST = DecisionRequest.model_validate(
    {
        "contexts": [
            {"text": "Mein Konto wurde zweimal belastet"},
            {"text": "I was charged twice"},
        ],
        "questions": [{"id": "urgent", "kind": "noul", "question": "Is `text` urgent?"}],
    }
)


class RoutingRouter:
    """Laya's router: German goes to multilingual, the rest to english."""

    def __init__(self) -> None:
        self.batches: list[list[dict[str, Any]]] = []
        self.preloaded: list[Any] = []

    def route_batch(self, batch: list[dict[str, Any]]) -> list[dict[str, str]]:
        return [
            {"model": "multilingual" if "Konto" in item["state"]["text"] else "english"}
            for item in batch
        ]

    def predict_batch(self, batch: list[dict[str, Any]]) -> list[Any]:
        self.batches.append(batch)
        return [RESULT for _ in batch]

    def preload(self, names: Any = None) -> RoutingRouter:
        self.preloaded.append(names)
        return self


class Fetches:
    """A download that counts its calls and finishes when told to."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls = 0
        self.release = threading.Event()
        self.error = error

    def __call__(self) -> None:
        self.calls += 1
        assert self.release.wait(5)
        if self.error is not None:
            raise self.error


@pytest.fixture
def online(tmp_path, monkeypatch) -> Path:
    """An online process with an empty Hugging Face cache."""
    cache = tmp_path / "hub"
    cache.mkdir()
    monkeypatch.setattr(hub, "HF_HUB_CACHE", str(cache))
    monkeypatch.setattr(hub, "HF_HUB_OFFLINE", False)
    monkeypatch.delenv("IGNI_AIR_GAPPED", raising=False)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("LAYA_REVISION", raising=False)
    return cache


def over(router: RoutingRouter, fetch: Fetches) -> LayaModel:
    model = LayaModel()
    model._router = router  # noqa: SLF001 — the stand-in for a loaded router
    model.multilingual = MultilingualCheckpoint(BUNDLE_REPO, fetch=fetch)
    return model


def seed_multilingual(cache: Path) -> None:
    repo = cache / ("models--" + BUNDLE_REPO.replace("/", "--"))
    (repo / "refs").mkdir(parents=True)
    (repo / "refs" / "main").write_text("abc123")
    folder = repo / "snapshots" / "abc123" / "multilingual"
    folder.mkdir(parents=True)
    for name in ("rl_agent_config.json", "model.safetensors"):
        (folder / name).write_text("x")


class TestThePrefetch:
    def test_it_fetches_typed_decisions_and_english_only(self, monkeypatch) -> None:
        router = RoutingRouter()
        monkeypatch.setattr(LayaModel, "load", lambda self: router)

        LayaModel().prefetch()

        assert router.preloaded == [["typed-decisions", "english"]]


class TestANonEnglishDecision:
    def test_it_is_answered_by_english_and_starts_one_download(self, online, caplog) -> None:
        router, fetch = RoutingRouter(), Fetches()
        model = over(router, fetch)

        with caplog.at_level(logging.WARNING):
            model.decide(REQUEST)
            model.decide(REQUEST)

        german, english = router.batches[0]
        assert german["model"] == "english"
        assert "model" not in english  # Laya routes it, as before
        assert router.batches[1] == router.batches[0]
        fetch.release.set()
        assert model.multilingual.thread is not None
        model.multilingual.thread.join(5)
        assert fetch.calls == 1
        fetching = [r for r in caplog.records if "fetching its multilingual" in r.getMessage()]
        assert len(fetching) == 1

    def test_once_it_is_fetched_laya_routes_as_it_always_did(self, online) -> None:
        router, fetch = RoutingRouter(), Fetches()
        fetch.release.set()
        model = over(router, fetch)

        model.decide(REQUEST)
        assert model.multilingual.thread is not None
        model.multilingual.thread.join(5)
        model.decide(REQUEST)

        assert all("model" not in item for item in router.batches[1])

    def test_a_failed_download_leaves_english_answering(self, online) -> None:
        router, fetch = RoutingRouter(), Fetches(error=OSError("no route to host"))
        fetch.release.set()
        model = over(router, fetch)

        model.decide(REQUEST)
        assert model.multilingual.thread is not None
        model.multilingual.thread.join(5)
        model.decide(REQUEST)

        assert router.batches[1][0]["model"] == "english"
        assert fetch.calls == 1

    def test_english_text_starts_no_download(self, online) -> None:
        router, fetch = RoutingRouter(), Fetches()
        model = over(router, fetch)

        model.decide(
            DecisionRequest.model_validate(
                {**REQUEST.model_dump(), "contexts": [{"text": "I was charged twice"}]}
            )
        )

        assert fetch.calls == 0
        assert model.multilingual.thread is None

    def test_a_cached_checkpoint_is_used_without_a_download(self, online) -> None:
        seed_multilingual(online)
        router, fetch = RoutingRouter(), Fetches()

        over(router, fetch).decide(REQUEST)

        assert all("model" not in item for item in router.batches[0])
        assert fetch.calls == 0


class TestOffline:
    @pytest.mark.parametrize(
        "env",
        [{"HF_HUB_OFFLINE": "1"}, {"IGNI_AIR_GAPPED": "1"}],
        ids=["hub-offline", "air-gapped"],
    )
    def test_nothing_is_ever_downloaded_and_english_answers(self, online, monkeypatch, env) -> None:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        router, fetch = RoutingRouter(), Fetches()
        model = over(router, fetch)

        model.decide(REQUEST)
        model.decide(REQUEST)

        assert router.batches[0][0]["model"] == "english"
        assert fetch.calls == 0
        assert model.multilingual.thread is None

    def test_the_hub_s_own_offline_switch_counts(self, online, monkeypatch) -> None:
        monkeypatch.setattr(hub, "HF_HUB_OFFLINE", True)
        assert MultilingualCheckpoint.offline()


class TestTheRealDownload:
    def test_it_asks_the_hub_for_the_multilingual_subfolder_only(self, online, monkeypatch) -> None:
        from igni_core.decisions_server import multilingual

        seen: list[tuple[str, dict[str, Any]]] = []
        monkeypatch.setattr(
            multilingual, "snapshot_download", lambda repo, **kw: seen.append((repo, kw))
        )

        MultilingualCheckpoint(BUNDLE_REPO)._download()  # noqa: SLF001

        [(repo, kw)] = seen
        assert repo == BUNDLE_REPO
        assert kw["revision"] is None
        assert sorted(kw["allow_patterns"]) == sorted(
            [
                "multilingual/rl_agent_config.json",
                "multilingual/model.safetensors",
                "multilingual/tokenizer/*",
                "multilingual/encoder/*",
            ]
        )
