"""Laya's multilingual checkpoint, fetched in the background the first time a decision needs it.

The install step fetches ``typed-decisions`` and ``english`` only. A
decision Laya would route to ``multilingual`` before that checkpoint is
on this machine is answered by ``english`` instead, and the first one
starts a single background download; from then on Laya routes as it
always does. Offline or air-gapped, nothing is ever fetched: the
checkpoint is used if the cache already holds it, ``english`` otherwise.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from typing import Any

from huggingface_hub import constants as hub
from huggingface_hub import snapshot_download, try_to_load_from_cache

from igni_core.core.activity.background import BackgroundTasks
from igni_core.core.air_gap import air_gapped_by_environment

logger = logging.getLogger(__name__)

#: Laya's general checkpoint for English text, which stands in until the other is here.
ENGLISH = "english"

#: Laya's general checkpoint for the rest, a subfolder of the bundle repository.
MULTILINGUAL = "multilingual"

#: The files laya's ``Agent`` fetches for one checkpoint, under its subfolder.
CHECKPOINT_FILES = ("rl_agent_config.json", "model.safetensors", "tokenizer/*", "encoder/*")

#: The files whose presence in the cache means the checkpoint was fully fetched.
WEIGHTS = ("rl_agent_config.json", "model.safetensors")

_TRUE = {"1", "on", "yes", "true"}


class MultilingualCheckpoint:
    """Whether the multilingual checkpoint is here, and the one download that brings it."""

    def __init__(self, repo: str, fetch: Callable[[], None] | None = None) -> None:
        self._repo = repo
        self._fetch = fetch or self._download
        self._lock = threading.Lock()
        self._present = False
        self._started = False
        self.thread: threading.Thread | None = None

    def present(self) -> bool:
        """Whether the checkpoint is fully in the local cache."""
        if not self._present and self._cached():
            self._present = True
        return self._present

    def route(self, router: Any, batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """``batch``, with what Laya would send to multilingual sent to english until it is here."""
        if self.present():
            return batch
        decisions = router.route_batch(batch)
        if not any(decision["model"] == MULTILINGUAL for decision in decisions):
            return batch
        self.fetch_in_background()
        return [
            {**item, "model": ENGLISH} if decision["model"] == MULTILINGUAL else item
            for item, decision in zip(batch, decisions, strict=True)
        ]

    def fetch_in_background(self) -> None:
        """Start the download once per process; never offline or air-gapped."""
        if self.offline():
            return
        with self._lock:
            if self._started:
                return
            self._started = True
        logger.warning(
            "laya: fetching its multilingual checkpoint in the background; "
            "English answers non-English text until it is here"
        )
        self.thread = BackgroundTasks.shared().thread(self._run, name="laya-multilingual")

    @staticmethod
    def offline() -> bool:
        """Whether this process must not reach the hub."""
        if air_gapped_by_environment() or hub.HF_HUB_OFFLINE:
            return True
        return os.environ.get("HF_HUB_OFFLINE", "").strip().lower() in _TRUE

    def _run(self) -> None:
        try:
            self._fetch()
        except Exception as exc:  # noqa: BLE001 — English keeps answering
            logger.warning(
                "laya: multilingual checkpoint not fetched (%s); English keeps answering",
                type(exc).__name__,
            )
            return
        self._present = True
        logger.warning("laya: multilingual checkpoint fetched")

    def _download(self) -> None:
        snapshot_download(
            self._repo,
            allow_patterns=[f"{MULTILINGUAL}/{name}" for name in CHECKPOINT_FILES],
            revision=self._revision(),
            token=os.environ.get("HF_TOKEN") or None,
        )

    def _cached(self) -> bool:
        revision = self._revision()
        return all(
            isinstance(
                try_to_load_from_cache(self._repo, f"{MULTILINGUAL}/{name}", revision=revision),
                str,
            )
            for name in WEIGHTS
        )

    def _revision(self) -> str | None:
        """The revision laya would load, when the deployment pins one."""
        if not os.environ.get("LAYA_REVISION", "").strip():
            return None
        from laya.revisions import resolve_revision  # noqa: PLC0415 — torch-heavy package

        return resolve_revision(self._repo)


__all__ = ["CHECKPOINT_FILES", "ENGLISH", "MULTILINGUAL", "WEIGHTS", "MultilingualCheckpoint"]
