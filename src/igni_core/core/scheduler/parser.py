"""Natural language time parser for scheduling.

Narrow-purpose leaf module: exposes a single ``parse_time`` free
function that takes a primitive string and returns a :class:`datetime`
(or ``None``). It is kept as a free function on purpose — it has no
shared implicit subject with any other helper (Rule 6 stateless-leaf
exception), and wrapping a one-line ``dateparser.parse`` call in a
class would be pure ceremony.

Recurrence parsing (``every 2 hours``, ``daily``, …) previously lived
here as free functions too. It now lives on the
:class:`~igni_core.core.scheduler.recurrence.Recurrence` value object
in the sibling ``recurrence.py`` module — an ``(amount, unit)`` pair
IS an object with behaviour, so callers use
``Recurrence.parse(...).next_after(...)`` / ``.canonical()`` instead
of the old free-function tuple protocol.

Uses ``dateparser`` for multilingual support (200+ languages).

Supports formats like:
- "in 5 minutes", "через 5 хвилин", "en 30 minutos"
- "at 5pm", "о 17:00", "a las 5pm"
- "tomorrow", "завтра", "mañana"
- "tomorrow at 9am", "завтра о 9:00"
- "2026-03-20 14:00"
"""

import re
from datetime import datetime, timedelta

import dateparser


def parse_time(text: str, now: datetime | None = None) -> datetime | None:
    """Parse a natural language time expression into a datetime.

    Uses dateparser for multilingual support. Falls back to None
    if the text can't be parsed. ``now`` is the wall-clock time the
    phrase is read against (the task's zone); the machine's when omitted.
    """
    text = text.strip()
    base = now or datetime.now()

    result = _read(text, base)

    if result is None:
        return None

    # An explicit date is the person's own: it is read as it is written.
    if re.search(r"\d{4}[-/]", text) or "tomorrow" in text.lower():
        return result

    if result > base and not _is_todays_clock_time(text, base, result):
        return result

    # A clock time that has already passed today comes back as the first
    # of the month (on 31 December, of next year's December), so the date it carries is not the one the text says.
    # The time of day is what the text says: it is placed at the next
    # occurrence of that clock time — today when it is still ahead,
    # tomorrow when today's has gone.
    occurrence = base.replace(
        hour=result.hour,
        minute=result.minute,
        second=result.second,
        microsecond=result.microsecond,
    )
    if occurrence <= base:
        occurrence += timedelta(days=1)
    return occurrence


def _read(text: str, base: datetime) -> datetime | None:
    return dateparser.parse(
        text,
        settings={
            "PREFER_DATES_FROM": "future",
            "RETURN_AS_TIMEZONE_AWARE": False,
            "RELATIVE_BASE": base,
        },
    )


def _is_todays_clock_time(text: str, base: datetime, result: datetime) -> bool:
    """Whether ``result`` is dateparser's first of next year's month for a bare clock time.

    Read from the start of today, a clock time is today, and a date the
    person named ("1 December at 17:00") is still that date.
    """
    if base.day == 1 or (result.year, result.month, result.day) != (base.year + 1, base.month, 1):
        return False
    from_midnight = _read(text, base.replace(hour=0, minute=0, second=0, microsecond=0))
    return from_midnight is not None and from_midnight.date() == base.date()
