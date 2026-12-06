"""Which chat's runs: the database (password hidden), the runs table and the stored session id."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RunRowsKey:
    """One chat's runs in one database's runs table."""

    database: str
    table: str
    session_id: str
    """The id the session is stored under, its scope included."""


__all__ = ["RunRowsKey"]
