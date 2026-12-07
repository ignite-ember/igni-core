"""A session's token usage, counted per run so that no save counts it twice."""

from __future__ import annotations

import asyncio
import functools
import logging
from typing import Any, ClassVar

from agno.db.base import SessionType
from agno.metrics import RunMetrics, SessionMetrics
from agno.run.base import RunStatus

logger = logging.getLogger(__name__)

LEDGER_KEY = "session_usage"
"""The ``session_data`` key the per-run usage ledger lives under."""

BASE_KEY = "_base"
"""The ledger entry holding what a session used before the ledger began."""

REPORTED = "reported"
"""The part of a run's entry holding what the run itself reported."""

OBSERVED = "observed"
"""The part of a run's entry holding what the run's finished calls used."""

PAUSED = "paused"
"""The part of a run's entry holding what the run's calls had used when it paused."""

COUNTS = ("input_tokens", "output_tokens", "total_tokens")
"""The token counts a ledger part keeps."""

ENDED = frozenset({RunStatus.completed, RunStatus.cancelled, RunStatus.error})
"""The statuses a run ends in: its tokens were spent, and it says so once."""


class SessionUsage:
    """What a session's runs used, one entry per run.

    Agno keeps a session's totals by adding each run's metrics to the
    totals the session already holds. A run that is stored twice is
    then counted twice, and a save that carries older totals than the
    row holds drops the newer ones. The ledger answers both: every
    run's usage is kept under its own id, and the session's totals are
    their sum.

    A run's entry holds two parts. ``reported`` is what the run said
    about itself when it ended; ``observed`` is what its finished calls
    were seen to use, counted as they finished. A run that was killed
    before it ended never reports, and the tokens its calls spent would
    then be lost — the observed part keeps them. The two parts are kept
    apart, so the second one is never mistaken for the first, and a
    run's usage is the larger of the two.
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
        """Keep what ``run_id`` reported about itself; a run stored again keeps the larger count."""
        if not run_id or metrics is None:
            return
        ledger = cls.ledger(session_data)
        cls.keep(ledger, run_id, REPORTED, metrics.to_dict())
        cls.apply(session_data)

    @classmethod
    def observe(
        cls, ledger: dict[str, Any], run_id: str, input_tokens: int, output_tokens: int
    ) -> dict[str, int]:
        """Add what a call used to ``run_id``'s observed part; what the run's calls used.

        A run that has said what it used is the truth about its own
        tokens: a call counted after that is the same call counted
        twice, and it is not counted again.
        """
        if not run_id:
            return _counts(None)
        entry = ledger.get(run_id)
        if isinstance(entry, dict) and entry.get(REPORTED):
            # The run has said what it used, and its own account is the truth:
            # a call counted after that is the same call counted twice.
            return _counts(entry.get(REPORTED))
        observed = _counts(entry.get(OBSERVED)) if isinstance(entry, dict) else _counts(None)
        counts = _add(observed, input_tokens, output_tokens)
        cls.keep(ledger, run_id, OBSERVED, counts)
        return counts

    @classmethod
    def keep(cls, ledger: dict[str, Any], run_id: str, part: str, counts: dict[str, Any]) -> None:
        """Keep ``counts`` in ``run_id``'s ``part``; the larger count of two wins."""
        entry = ledger.get(run_id)
        if not isinstance(entry, dict):
            entry = {}
            ledger[run_id] = entry
        held = entry.get(part)
        entry[part] = _larger(held if isinstance(held, dict) else {}, counts)

    @classmethod
    def merge(cls, session_data: dict[str, Any], stored_data: dict[str, Any] | None) -> None:
        """Take the runs the stored row holds into this one."""
        stored = stored_data or {}
        stored_ledger = stored.get(LEDGER_KEY) or {}
        own_ledger = session_data.get(LEDGER_KEY)
        if own_ledger is None:
            if not stored_ledger:
                # Neither row holds a ledger: what they hold is what the session used before one began.
                base = _larger(
                    session_data.get("session_metrics") or {}, stored.get("session_metrics") or {}
                )
                if base:
                    session_data[LEDGER_KEY] = {
                        BASE_KEY: {REPORTED: base, OBSERVED: {}, PAUSED: {}}
                    }
                cls.apply(session_data)
                return
            session_data[LEDGER_KEY] = {
                run_id: _entry(entry) for run_id, entry in stored_ledger.items()
            }
            cls.apply(session_data)
            return
        for run_id, entry in stored_ledger.items():
            if not isinstance(entry, dict):
                continue
            for part in (REPORTED, OBSERVED, PAUSED):
                counts = entry.get(part)
                if isinstance(counts, dict) and counts:
                    cls.keep(own_ledger, run_id, part, counts)
        cls.apply(session_data)

    @classmethod
    def apply(cls, session_data: dict[str, Any]) -> None:
        """The session's totals: the sum of what its runs used."""
        ledger = session_data.get(LEDGER_KEY)
        if ledger is None:
            return
        metrics = SessionMetrics()
        for entry in ledger.values():
            if not isinstance(entry, dict):
                continue
            reported = entry.get(REPORTED) or {}
            observed = entry.get(OBSERVED) or {}
            paused = entry.get(PAUSED) or {}
            if reported:
                metrics.accumulate_from_run(RunMetrics.from_dict(reported))
            spent = _most(_counts(observed), _counts(paused))
            excess = _excess(spent, _counts(reported))
            if excess["input_tokens"] or excess["output_tokens"]:
                metrics.accumulate_from_run(RunMetrics.from_dict(excess))
        totals = metrics.to_dict()
        for field in COUNTS:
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
                ledger[BASE_KEY] = {REPORTED: dict(base), OBSERVED: {}, PAUSED: {}}
            session_data[LEDGER_KEY] = ledger
        return ledger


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


def _entry(entry: dict[str, Any]) -> dict[str, Any]:
    """A ledger entry in the shape the ledger keeps."""
    return {
        REPORTED: dict(entry.get(REPORTED) or {}),
        OBSERVED: dict(entry.get(OBSERVED) or {}),
        PAUSED: dict(entry.get(PAUSED) or {}),
    }


def _counts(entry: dict[str, Any] | None) -> dict[str, int]:
    """The token counts of a ledger part."""
    entry = entry or {}
    counts = {
        "input_tokens": int(entry.get("input_tokens") or 0),
        "output_tokens": int(entry.get("output_tokens") or 0),
    }
    counts["total_tokens"] = counts["input_tokens"] + counts["output_tokens"]
    return counts


def _add(current: dict[str, int], input_tokens: int, output_tokens: int) -> dict[str, int]:
    """What a call used, added to what the run's calls used before it."""
    counts = {
        "input_tokens": current.get("input_tokens", 0) + input_tokens,
        "output_tokens": current.get("output_tokens", 0) + output_tokens,
    }
    counts["total_tokens"] = counts["input_tokens"] + counts["output_tokens"]
    return counts


def _most(*counts: dict[str, int]) -> dict[str, int]:
    """What two counts of one run spent at most: the larger of each number."""
    inputs = max((c.get("input_tokens", 0) for c in counts), default=0)
    outputs = max((c.get("output_tokens", 0) for c in counts), default=0)
    return {
        "input_tokens": inputs,
        "output_tokens": outputs,
        "total_tokens": inputs + outputs,
    }


def _excess(observed: dict[str, int], reported: dict[str, int]) -> dict[str, int]:
    """What the calls used that the run did not report."""
    counts = {
        "input_tokens": max(0, observed.get("input_tokens", 0) - reported.get("input_tokens", 0)),
        "output_tokens": max(
            0, observed.get("output_tokens", 0) - reported.get("output_tokens", 0)
        ),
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


def _has_ended(run_response: Any) -> bool:
    """Whether the run has ended — a run that is still going is not counted yet."""
    status = getattr(run_response, "status", None)
    if status is None:
        return False
    try:
        return RunStatus(status) in ENDED
    except ValueError:
        return False


def _has_paused(run_response: Any) -> bool:
    """Whether the run is paused — it has spent its tokens and will say the whole when it ends."""
    status = getattr(run_response, "status", None)
    if status is None:
        return False
    try:
        return RunStatus(status) is RunStatus.paused
    except ValueError:
        return False


def _count_run(session: Any, run_response: Any) -> None:
    """Put what the run used into the session's ledger.

    Whatever became of the run: a run that was cancelled or that
    ended in an error still spent the tokens its finished calls used.
    A run that paused says what its calls have used so far, and those
    tokens are spent — they are kept as what the run had used when it
    paused, which says the same as its observed calls do, so the run
    saying the whole again when it ends does not count them twice. A
    run that is still running has said nothing at all.
    """
    run_id = getattr(run_response, "run_id", None)
    metrics = getattr(run_response, "metrics", None)
    if not run_id or metrics is None:
        return
    ended = _has_ended(run_response)
    paused = not ended and _has_paused(run_response)
    if not ended and not paused:
        return
    data = session.session_data
    if data is None:
        session.session_data = data = {}
    if ended:
        SessionUsage.record(data, run_id, metrics)
        return
    ledger = SessionUsage.ledger(data)
    SessionUsage.keep(ledger, run_id, PAUSED, _counts(metrics.to_dict()))
    SessionUsage.apply(data)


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
            # The row alone: only its ``session_data`` is read. The read is the class's own, not the
            # instance's: in the cloud the instance scopes the id it is given, and the id here is
            # already scoped, so the scope would land twice and the row would not be found.
            stored = await db_class.get_session(
                self,
                session_id=session.session_id,
                session_type=_session_type(session),
                user_id=getattr(self, "_scoped_user_id", None),
                deserialize=False,
                runs_limit=0,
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


__all__ = [
    "BASE_KEY",
    "LEDGER_KEY",
    "OBSERVED",
    "PAUSED",
    "REPORTED",
    "SessionLocks",
    "SessionUsage",
]
