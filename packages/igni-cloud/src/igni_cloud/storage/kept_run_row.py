"""One stored run as PostgreSQL sent it, with the row version it was read at."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class KeptRunRow:
    """A run's row: its id, the row version (``xmin``) and its ``run_data`` as text."""

    run_id: str
    version: str
    """The row's ``xmin``: every insert or update of the row changes it."""
    text: str


__all__ = ["KeptRunRow"]
