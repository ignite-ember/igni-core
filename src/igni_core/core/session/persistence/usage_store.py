"""Token-usage store — keeps what a session's runs used, one entry per run.

Composes :class:`SessionDataService`. The rules live in
:mod:`igni_core.core.session.session_usage`; the store reads the
ledger, adds what a model call used to its run's entry, and writes
the ledger back.
"""

from __future__ import annotations

from typing import Any

from igni_core.core.session.persistence.data_service import SessionDataService
from igni_core.core.session.schemas import LoadResult, PersistResult
from igni_core.core.session.session_usage import LEDGER_KEY, RunUsage, SessionUsage


def _ledger(raw: object) -> dict[str, Any] | None:
    """The ledger as it is stored, or ``None`` when it is not one."""
    return raw if isinstance(raw, dict) else None


class SessionUsageStore:
    """Coordinator for the token usage of a session's runs."""

    KEY = LEDGER_KEY

    def __init__(self, data_service: SessionDataService) -> None:
        self._data = data_service
        self._usage = RunUsage()

    async def load(self) -> LoadResult[dict[str, Any]]:
        """Read the session's ledger of what its runs used."""
        return await self._data.read_key(self.KEY, _ledger)

    async def record(self, run_id: str, input_tokens: int, output_tokens: int) -> PersistResult:
        """Add what a model call used to its run's entry in the ledger.

        A run that ends reports its own usage; a run that is killed
        before it ends never does, and the tokens its calls spent are
        then lost. The calls are counted as they finish instead, so the
        session's total keeps them either way.
        """
        loaded = await self.load()
        ledger = dict(loaded.value or {})
        entry = self._usage.observe(run_id, input_tokens, output_tokens, ledger.get(run_id))
        SessionUsage.keep(ledger, run_id, entry)
        return await self._data.write_key(self.KEY, ledger)
