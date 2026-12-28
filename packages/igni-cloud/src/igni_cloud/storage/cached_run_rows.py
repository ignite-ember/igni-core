"""A chat's run rows, fetched once and then only the rows that changed.

What a read returns is what Agno's own read returns — every run row of
the session, ``run_data`` as text, in the same order — so the history
the model is shown is byte for byte the same. The first read of a chat
fetches every row with its version (``xmin``). Each later read fetches
the session's (run id, version) list in order, then the text of the rows
that are new or whose version changed. Every insert or update of a row,
by any committed transaction, changes its ``xmin``, and a deleted row is
not in the list, so nothing written elsewhere is missed: another process
on the same chat, ``igni-cloud db erase-producer`` or an admin's SQL.
No transaction that reads runs here writes a run, so a version is read only once committed.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import Select, Table, Text, literal_column, select

from igni_cloud.storage.kept_run_row import KeptRunRow
from igni_cloud.storage.row_seal import RowSeal
from igni_cloud.storage.run_rows_cache import RunRowsCache
from igni_cloud.storage.run_rows_key import RunRowsKey
from igni_cloud.storage.sealed_columns import SealedRows


class CachedRunRows:
    """One database's run reads through a :class:`RunRowsCache`."""

    def __init__(self, cache: RunRowsCache, database: str) -> None:
        self._cache = cache
        self._database = database

    def key(self, runs_table: Table, session_id: str) -> RunRowsKey:
        return RunRowsKey(database=self._database, table=runs_table.fullname, session_id=session_id)

    async def read(self, sess: Any, runs_table: Table, session_id: str) -> list[KeptRunRow]:
        """Every run row of ``session_id``, in Agno's order, unchanged rows from the cache."""
        key = self.key(runs_table, session_id)
        kept = self._cache.get(key)
        if kept is None:
            rows = await self._fetch(sess, runs_table, session_id, None)
        else:
            rows = await self._refresh(sess, runs_table, session_id, kept)
        self._cache.keep(key, rows)
        return rows

    def forget(self, runs_table: Table, session_id: str) -> None:
        self._cache.forget(self.key(runs_table, session_id))

    async def _refresh(
        self, sess: Any, runs_table: Table, session_id: str, kept: list[KeptRunRow]
    ) -> list[KeptRunRow]:
        """The rows now: the versions listed, the changed rows fetched, the rest kept."""
        by_id = {row.run_id: row for row in kept}
        listed = (
            await sess.execute(
                self._ordered(
                    select(runs_table.c.run_id, self._version()).where(
                        runs_table.c.session_id == session_id
                    ),
                    runs_table,
                )
            )
        ).fetchall()
        changed = [
            run_id
            for run_id, version in listed
            if run_id not in by_id or by_id[run_id].version != version
        ]
        fetched = {
            row.run_id: row for row in await self._fetch(sess, runs_table, session_id, changed)
        }
        rows: list[KeptRunRow] = []
        for run_id, version in listed:
            row = fetched.get(run_id)
            if row is None and run_id in by_id and by_id[run_id].version == version:
                row = by_id[run_id]
            # Missing only when deleted between the two reads: gone, as a later read finds it.
            if row is not None:
                rows.append(row)
        return rows

    async def _fetch(
        self, sess: Any, runs_table: Table, session_id: str, run_ids: list[str] | None
    ) -> list[KeptRunRow]:
        """The rows of ``run_ids`` (every row when ``None``) with their text, in order."""
        if run_ids is not None and not run_ids:
            return []
        stmt = select(runs_table.c.run_id, self._version(), runs_table.c.run_data.cast(Text)).where(
            runs_table.c.session_id == session_id
        )
        if run_ids is not None:
            stmt = stmt.where(runs_table.c.run_id.in_(run_ids))
        result = await sess.execute(self._ordered(stmt, runs_table))
        where = f"{runs_table.name}.run_data"
        return [
            KeptRunRow(run_id=run_id, version=version, text=self._text(run_data, where))
            for run_id, version, run_data in result.fetchall()
        ]

    @staticmethod
    def _text(run_data: Any, where: str) -> str:
        """The run's JSON text, as Agno's own read hands it on.

        Read as text, a sealed run is the JSON string of its seal
        (``core/db/content.py``): opened here, to the run's own JSON text.
        """
        text = run_data if isinstance(run_data, str) else json.dumps(run_data)
        sealed = SealedRows.current()
        if sealed is not None and text.startswith('"' + RowSeal.PREFIX):
            return sealed.seal.open_text(where, json.loads(text))
        return text

    @staticmethod
    def _version() -> Any:
        """The row's version: PostgreSQL gives every inserted or updated row a new ``xmin``."""
        return literal_column("xmin::text").label("version")

    @staticmethod
    def _ordered(stmt: Select[Any], runs_table: Table) -> Select[Any]:
        """Agno's order for a session's runs (``AsyncPostgresDb._get_session_run_rows``)."""
        return stmt.order_by(
            runs_table.c.run_index.asc(),
            runs_table.c.created_at.asc(),
            runs_table.c.run_id.asc(),
        )


__all__ = ["CachedRunRows"]
