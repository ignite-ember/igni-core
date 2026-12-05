"""The decisions service scales by workers, and an approvals-only service never loads the rest.

``--workers N`` keeps ``N`` Laya copies, each with its own gate; a call
goes to the copy with the fewest callers. ``--approvals-only`` loads
``typed-decisions`` alone, never fetches ``english`` or
``multilingual``, and refuses an extension's call with a 503.
"""

from __future__ import annotations

import sys
import threading
import types
from typing import Any

import httpx
import pytest
from click.testing import CliRunner

from igni_core import prefetch_models
from igni_core.core.decisions.laya_wire import LayaQuestions, LayaResult
from igni_core.core.decisions.schemas import DecisionRequest, ModelUnavailable, Priority
from igni_core.decisions_server import __main__ as entry
from igni_core.decisions_server.app import DecisionsApp
from igni_core.decisions_server.model import APPROVALS, HubCache, LayaModel
from igni_core.decisions_server.pool import LayaPool

RESULT = {"answers": {"urgent": {"type": "noul", "noul": 0.8}}, "usage": {}, "routing": {}}
QUESTIONS = LayaQuestions.model_validate(
    {"urgent": {"type": "noul", "instructions": "Is `text` urgent?"}}
)
QUESTION = {"id": "urgent", "kind": "noul", "question": "Is `text` urgent?"}
REQUEST = DecisionRequest.model_validate({"contexts": [{"text": "a"}], "questions": [QUESTION]})


class Router:
    """Laya's router, recording what was asked of it."""

    built: list[int] = []

    def __init__(self, max_loaded: int = 3) -> None:
        self.max_loaded = max_loaded
        self.models: list[str] = []
        self.preloaded: list[str] = []
        Router.built.append(max_loaded)

    def predict(self, state, questions, model=None) -> Any:
        self.models.append(model)
        return RESULT

    def route_batch(self, batch) -> list[dict[str, str]]:
        return [{"model": "multilingual"} for _ in batch]

    def predict_batch(self, batch) -> list[Any]:
        self.models.extend(item.get("model", "routed") for item in batch)
        return [RESULT for _ in batch]

    def preload(self, names) -> Router:
        self.preloaded.extend(names)
        return self


@pytest.fixture
def router(monkeypatch) -> None:
    Router.built = []
    monkeypatch.setattr(LayaModel, "_build", lambda self: Router(1 if self.approvals_only else 3))


def with_router(model: LayaModel) -> Router:
    router = Router(1 if model.approvals_only else 3)
    model._router = router  # noqa: SLF001
    return router


class TestApprovalsOnly:
    def test_it_answers_the_guard_s_checkpoint(self) -> None:
        model = LayaModel(approvals_only=True)
        router = with_router(model)
        assert isinstance(
            model.predict({"t": "x"}, QUESTIONS, APPROVALS, Priority.APPROVAL), LayaResult
        )
        assert router.models == [APPROVALS]

    @pytest.mark.parametrize("checkpoint", ["english", "multilingual"])
    def test_it_never_loads_a_general_checkpoint(self, router, checkpoint) -> None:
        model = LayaModel(approvals_only=True)
        with pytest.raises(ModelUnavailable, match="approvals only"):
            model.predict({"t": "x"}, QUESTIONS, checkpoint, Priority.APPROVAL)
        assert not model.loaded
        assert Router.built == []

    def test_an_extension_s_call_is_refused_and_nothing_is_fetched(self, router) -> None:
        fetched: list[str] = []
        model = LayaModel(approvals_only=True)
        model.multilingual.fetch_in_background = lambda: fetched.append("multilingual")  # type: ignore[method-assign]
        with pytest.raises(ModelUnavailable, match="approvals only"):
            model.decide(REQUEST)
        assert (fetched, model.loaded, Router.built) == ([], False, [])

    def test_its_prefetch_fetches_typed_decisions_alone(self, monkeypatch) -> None:
        routers: list[Router] = []

        def load(self) -> Router:
            routers.append(Router(1 if self.approvals_only else 3))
            return routers[-1]

        monkeypatch.setattr(LayaModel, "load", load)
        LayaModel(approvals_only=True).prefetch()
        LayaModel().prefetch()
        assert [r.preloaded for r in routers] == [[APPROVALS], [APPROVALS, "english"]]

    def test_it_keeps_one_checkpoint_resident(self, router) -> None:
        LayaModel(approvals_only=True).load()
        LayaModel().load()
        assert Router.built == [1, 3]

    async def test_the_service_answers_an_extension_503_with_a_wait(self) -> None:
        model = LayaModel(approvals_only=True)
        transport = httpx.ASGITransport(app=DecisionsApp(model, "s").asgi)
        async with httpx.AsyncClient(transport=transport, base_url="http://d") as client:
            response = await client.post(
                "/v1/decide",
                json={"request": REQUEST.model_dump(mode="json")},
                headers={"Authorization": "Bearer s"},
            )
        assert response.status_code == 503
        assert response.headers["retry-after"] == "300"
        assert "approvals only" in response.json()["detail"]


class TestTheBuild:
    """``_build`` itself, over a stand-in ``laya`` and ``torch``."""

    @pytest.fixture
    def threads(self, monkeypatch) -> list[int]:
        set_to: list[int] = []
        Router.built = []
        monkeypatch.setitem(sys.modules, "laya", types.SimpleNamespace(Router=Router))
        monkeypatch.setitem(
            sys.modules, "torch", types.SimpleNamespace(set_num_threads=set_to.append)
        )
        monkeypatch.delenv("IGNI_AIR_GAPPED", raising=False)
        monkeypatch.setattr(HubCache, "has", staticmethod(lambda repo: False))
        return set_to

    def test_approvals_only_keeps_one_checkpoint_resident_and_the_rest_three(self, threads) -> None:
        LayaModel(approvals_only=True).load()
        LayaModel().load()
        assert Router.built == [1, 3]

    def test_torch_s_threads_are_set_only_when_asked(self, threads) -> None:
        LayaModel().load()
        assert threads == []
        LayaModel(threads=2).load()
        assert threads == [2]

    def test_the_installer_s_prefetch_reads_approvals_only(self, monkeypatch) -> None:
        seen: list[bool] = []
        monkeypatch.setattr(LayaModel, "prefetch", lambda self: seen.append(self.approvals_only))
        monkeypatch.delenv("IGNI_DECISIONS_APPROVALS_ONLY", raising=False)
        prefetch_models.main()
        monkeypatch.setenv("IGNI_DECISIONS_APPROVALS_ONLY", "true")
        prefetch_models.main()
        assert seen == [False, True]


class TestWorkers:
    def test_n_workers_are_n_models_with_their_own_gates_and_one_download(self) -> None:
        pool = LayaPool(3, approvals_only=True)
        assert len(pool.workers) == 3
        assert len({id(w.gate) for w in pool.workers}) == 3
        assert len({id(w.multilingual) for w in pool.workers}) == 1
        assert all(w.approvals_only for w in pool.workers)

    def test_one_worker_leaves_torch_s_threads_alone_and_more_split_them(self, monkeypatch) -> None:
        monkeypatch.setattr("os.cpu_count", lambda: 8)
        assert LayaPool(1).workers[0].threads is None
        assert {w.threads for w in LayaPool(4).workers} == {2}
        assert {w.threads for w in LayaPool(16).workers} == {1}

    def test_zero_workers_is_refused(self) -> None:
        with pytest.raises(ValueError, match="at least one worker"):
            LayaPool(0)

    def test_a_call_goes_to_an_idle_worker_while_another_is_busy(self) -> None:
        pool = LayaPool(2)
        holding, release = threading.Event(), threading.Event()
        used: list[int] = []

        class Slow(Router):
            def predict(self, state, questions, model=None) -> Any:
                used.append(0)
                holding.set()
                release.wait(5)
                return RESULT

        class Fast(Router):
            def predict(self, state, questions, model=None) -> Any:
                used.append(1)
                return RESULT

        pool.workers[0]._router = Slow()  # noqa: SLF001
        pool.workers[1]._router = Fast()  # noqa: SLF001
        first = threading.Thread(
            target=pool.predict, args=({"t": "x"}, QUESTIONS, APPROVALS, Priority.EXTENSION)
        )
        first.start()
        assert holding.wait(5)
        pool.predict({"t": "y"}, QUESTIONS, APPROVALS, Priority.APPROVAL)
        release.set()
        first.join(5)
        assert used == [0, 1]
        pool.predict({"t": "z"}, QUESTIONS, APPROVALS, Priority.APPROVAL)
        assert used == [0, 1, 0]

    def test_a_finished_call_frees_its_worker(self) -> None:
        pool = LayaPool(2)
        routers = [with_router(worker) for worker in pool.workers]
        for text in "abc":
            pool.predict({"t": text}, QUESTIONS, APPROVALS, Priority.APPROVAL)
        assert [len(r.models) for r in routers] == [3, 0]

    def test_decide_and_loaded_go_through_the_workers(self) -> None:
        pool = LayaPool(2)
        assert not pool.loaded
        router = with_router(pool.workers[0])
        router.route_batch = lambda batch: [{"model": "english"} for _ in batch]  # type: ignore[method-assign]
        assert pool.loaded
        assert len(pool.decide(REQUEST)) == 1

    def test_the_prefetch_fetches_once(self, monkeypatch) -> None:
        seen: list[int] = []
        monkeypatch.setattr(LayaModel, "prefetch", lambda self: seen.append(id(self)))
        pool = LayaPool(3)
        pool.prefetch()
        assert seen == [id(pool.workers[0])]


class TestTheCommandLine:
    @pytest.fixture
    def started(self, monkeypatch) -> list[DecisionsApp]:
        apps: list[DecisionsApp] = []
        monkeypatch.setenv("IGNI_DECISIONS_SECRET", "s")
        monkeypatch.setattr(entry.DecisionsServer, "serve", lambda self, sock: sock.close())
        original = entry.DecisionsApp

        def record(model, secret, **kwargs):
            apps.append(original(model, secret, **kwargs))
            return apps[-1]

        monkeypatch.setattr(entry, "DecisionsApp", record)
        return apps

    def test_by_default_one_worker_serving_everything(self, started) -> None:
        result = CliRunner().invoke(entry.main, ["--port", "0"])
        assert result.exit_code == 0, result.output
        pool = started[0]._model  # noqa: SLF001
        assert isinstance(pool, LayaPool)
        assert (len(pool.workers), pool.workers[0].approvals_only) == (1, False)

    def test_workers_and_approvals_only_from_flags(self, started) -> None:
        result = CliRunner().invoke(
            entry.main, ["--port", "0", "--workers", "3", "--approvals-only"]
        )
        assert result.exit_code == 0, result.output
        pool = started[0]._model  # noqa: SLF001
        assert len(pool.workers) == 3
        assert all(w.approvals_only for w in pool.workers)

    def test_workers_and_approvals_only_from_the_environment(self, started, monkeypatch) -> None:
        monkeypatch.setenv("IGNI_DECISIONS_WORKERS", "2")
        monkeypatch.setenv("IGNI_DECISIONS_APPROVALS_ONLY", "1")
        result = CliRunner().invoke(entry.main, ["--port", "0"])
        assert result.exit_code == 0, result.output
        pool = started[0]._model  # noqa: SLF001
        assert (len(pool.workers), pool.workers[0].approvals_only) == (2, True)

    def test_zero_workers_is_a_usage_error(self, started) -> None:
        result = CliRunner().invoke(entry.main, ["--port", "0", "--workers", "0"])
        assert result.exit_code == 2
        assert started == []
