"""A session's token usage, counted per run so that no save counts it twice."""

from __future__ import annotations

import asyncio
import functools
import logging
from typing import Any, ClassVar

from agno.db.base import SessionType
from agno.metrics import RunMetrics, SessionMetrics

logger = logging.getLogger(__name__)

LEDGER_KEY = "session_usage"
"""The ``session_data`` key the per-run usage ledger lives under."""

BASE_KEY = "_base"
"""The ledger entry holding what a session used before the ledger began."""


class SessionUsage:
    """What a session's runs used, one entry per run.

    Agno keeps a session's totals by adding each run's metrics to the
    totals the session already holds. A run that is stored twice is
    then counted twice, and a save that carries older totals than the
    row holds drops the newer ones. The ledger answers both: every
    run's usage is kept under its own id, and the session's totals are
    their sum.

    A run's usage is what its model calls used. A run that was
    cancelled keeps the calls it finished — the tokens were spent —
    and a call that never finished used nothing, so it is not counted.
    """

    _installed: ClassVar[bool] = False

    # ── Installing ──────────────────────────────────────────────

    @classmethod
    def install(cls) -> None:
        """Patch Agno's session-metrics update and the session write, once per process."""
        if cls._installed:
            return
        _patch_agent_metrics()
        _patch_team_metrics()
        _patch_session_write()
        cls._installed = True

    # ── The ledger ──────────────────────────────────────────────

    @classmethod
    def record(cls, session_data: dict[str, Any], run_id: str, metrics: RunMetrics | None) -> None:
        """Keep what ``run_id`` used; a run stored again keeps the larger count."""
        if not run_id or metrics is None:
            return
        ledger = cls.ledger(session_data)
        cls.keep(ledger, run_id, metrics.to_dict())
        cls.apply(session_data)

    @classmethod
    def keep(cls, ledger: dict[str, Any], run_id: str, entry: dict[str, Any]) -> None:
        """Keep ``entry`` under ``run_id`` in ``ledger``; the larger count of two wins."""
        ledger[run_id] = _larger(ledger.get(run_id) or {}, entry)

    @classmethod
    def merge(cls, session_data: dict[str, Any], stored_data: dict[str, Any] | None) -> None:
        """Take the runs the stored row holds into this one."""
        stored = stored_data or {}
        stored_ledger = stored.get(LEDGER_KEY) or {}
        own_ledger = session_data.get(LEDGER_KEY)
        if own_ledger is not None:
            for run_id, entry in stored_ledger.items():
                cls.keep(own_ledger, run_id, entry)
            cls.apply(session_data)
            return
        if stored_ledger:
            session_data[LEDGER_KEY] = dict(stored_ledger)
            cls.apply(session_data)
            return
        # Neither row holds a ledger: what they hold is what the session used before one began.
        base = _larger(
            session_data.get("session_metrics") or {}, stored.get("session_metrics") or {}
        )
        if not base:
            return
        session_data[LEDGER_KEY] = {BASE_KEY: base}
        cls.apply(session_data)

    @classmethod
    def apply(cls, session_data: dict[str, Any]) -> None:
        """The session's totals: the sum of what its runs used."""
        ledger = session_data.get(LEDGER_KEY)
        if ledger is None:
            return
        metrics = SessionMetrics()
        for entry in ledger.values():
            if isinstance(entry, dict):
                metrics.accumulate_from_run(RunMetrics.from_dict(entry))
        totals = metrics.to_dict()
        for field in ("input_tokens", "output_tokens", "total_tokens"):
            totals.setdefault(field, getattr(metrics, field))
        session_data["session_metrics"] = totals

    @classmethod
    def ledger(cls, session_data: dict[str, Any]) -> dict[str, Any]:
        """The session's ledger, begun with what the session used before one began."""
        ledger = session_data.get(LEDGER_KEY)
        if ledger is None:
            ledger = {}
            base = session_data.get("session_metrics")
            if isinstance(base, dict) and base:
                ledger[BASE_KEY] = dict(base)
            session_data[LEDGER_KEY] = ledger
        return ledger


class RunUsage:
    """What a session's model calls used, counted per run as they finish.

    A run that is killed before it ends never reports its usage, and
    the tokens its calls spent are then lost. The calls are counted as
    they finish instead: each call adds what it used to its run, and
    the run's entry in the ledger grows with it.
    """

    def __init__(self) -> None:
        self._used: dict[str, dict[str, int]] = {}

    def observe(
        self,
        run_id: str,
        input_tokens: int,
        output_tokens: int,
        seed: dict[str, Any] | None = None,
    ) -> dict[str, int]:
        """What ``run_id`` has used so far, as the ledger should hold it."""
        current = self._used.get(run_id)
        if current is None:
            current = _counts(seed)
        counts = {
            "input_tokens": current.get("input_tokens", 0) + input_tokens,
            "output_tokens": current.get("output_tokens", 0) + output_tokens,
        }
        counts["total_tokens"] = counts["input_tokens"] + counts["output_tokens"]
        self._used[run_id] = counts
        return dict(counts)


class SessionLocks:
    """One lock per session, so a session's row is written by one writer at a time."""

    _locks: ClassVar[dict[str, tuple[Any, asyncio.Lock]]] = {}

    @classmethod
    def for_session(cls, session_id: str) -> asyncio.Lock:
        """The lock for ``session_id``, in the loop that asks for it."""
        loop = asyncio.get_running_loop()
        held = cls._locks.get(session_id)
        if held is None or held[0] is not loop:
            lock = asyncio.Lock()
            cls._locks[session_id] = (loop, lock)
            return lock
        return held[1]


def _counts(entry: dict[str, Any] | None) -> dict[str, int]:
    """The token counts of a ledger entry."""
    entry = entry or {}
    counts = {
        "input_tokens": int(entry.get("input_tokens") or 0),
        "output_tokens": int(entry.get("output_tokens") or 0),
    }
    counts["total_tokens"] = counts["input_tokens"] + counts["output_tokens"]
    return counts


def _larger(current: dict[str, Any], entry: dict[str, Any]) -> dict[str, Any]:
    """Two counts of one run: the larger of each number kept."""
    merged = dict(current)
    for key, value in entry.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            if key not in merged or merged[key] in (None, {}, []):
                merged[key] = value
            continue
        merged[key] = max(value, current.get(key) or 0)
    return merged


# ── The patches ──────────────────────────────────────────────────


def _patch_agent_metrics() -> None:
    """Agno's agent counts a run into its session's totals; the ledger counts it once."""
    import agno.agent._storage as agent_storage

    @functools.wraps(agent_storage.update_session_metrics)
    def update_session_metrics(agent: Any, session: Any, run_response: Any) -> None:
        """What the run used, kept under the run's own id."""
        _count_run(session, run_response)

    agent_storage.update_session_metrics = update_session_metrics


def _patch_team_metrics() -> None:
    """Agno's team counts a run and its members into its session's totals."""
    import agno.team._session as team_session

    @functools.wraps(team_session.update_session_metrics)
    def update_session_metrics(team: Any, session: Any, run_response: Any) -> None:
        """What the run and its members used, kept under each run's own id."""
        _count_run(session, run_response)
        for member in getattr(run_response, "member_responses", None) or []:
            _count_run(session, member)

    team_session.update_session_metrics = update_session_metrics


def _count_run(session: Any, run_response: Any) -> None:
    """Put what the run used into the session's ledger.

    Whatever became of the run: a run that was cancelled or that
    ended in an error still spent the tokens its finished calls used.
    """
    run_id = getattr(run_response, "run_id", None)
    if not run_id:
        return
    data = session.session_data
    if data is None:
        session.session_data = data = {}
    SessionUsage.record(data, run_id, getattr(run_response, "metrics", None))


def _patch_session_write() -> None:
    """Every session row that is written keeps the runs the stored row holds.

    Agno writes the whole row, so a save that carries an older ledger
    than the row has drops the runs the newer ledger counted. The write
    takes the session's lock, takes the stored ledger into the one it
    writes, and only then stores the row.
    """
    for db_class in _session_db_classes():
        _patch_db_class(db_class)


def _patch_db_class(db_class: Any) -> None:
    """One database's session write keeps the runs the stored row holds."""
    original = db_class.upsert_session

    @functools.wraps(original)
    async def upsert_session(self: Any, session: Any, deserialize: bool = True) -> Any:
        """The session's row, with every run it holds counted once."""
        async with SessionLocks.for_session(session.session_id):
            stored = await self.get_session(
                session_id=session.session_id,
                session_type=_session_type(session),
                deserialize=False,
                runs_limit=1,
            )
            stored_data = (stored or {}).get("session_data") if isinstance(stored, dict) else None
            data = session.session_data
            if data is None:
                if not (stored_data or {}).get(LEDGER_KEY):
                    return await original(self, session, deserialize)
                session.session_data = data = {}
            SessionUsage.merge(data, stored_data)
            return await original(self, session, deserialize)

    db_class.upsert_session = upsert_session


def _session_db_classes() -> list[Any]:
    """The databases a session's row is written to."""
    from agno.db.sqlite.async_sqlite import AsyncSqliteDb

    found = [AsyncSqliteDb]
    try:
        from agno.db.postgres.async_postgres import AsyncPostgresDb
    except ImportError:  # pragma: no cover - the cloud extra is not always installed
        pass
    else:
        found.append(AsyncPostgresDb)
    return found


def _session_type(session: Any) -> SessionType | None:
    """The kind of session ``session`` is, for the row it is stored in."""
    from agno.session.agent import AgentSession
    from agno.session.team import TeamSession

    if isinstance(session, TeamSession):
        return SessionType.TEAM
    if isinstance(session, AgentSession):
        return SessionType.AGENT
    return None


__all__ = ["BASE_KEY", "LEDGER_KEY", "RunUsage", "SessionLocks", "SessionUsage"]
