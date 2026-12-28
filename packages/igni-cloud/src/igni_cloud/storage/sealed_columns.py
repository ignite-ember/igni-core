"""The cloud's seal on igni's and Agno's content columns.

``docs/CLOUD.md`` §9, "Sealed rows". :class:`SealedRows` is what the cloud
layer answers to :meth:`~igni_core.core.layer.Layer.row_seal`: in use
(:class:`~igni_core.core.db.content.Sealable`), it seals every value bound
to one of igni's sealable columns and opens every value read from one,
so every store — written with SQLAlchemy statements built from the
tables — reads and writes as before. Agno's tables are not igni's:
:class:`~igni_cloud.storage.scoped_agno.ScopedAsyncPostgresDb` gives the
content columns of the tables it looks up a sealing type
(:meth:`SealedRows.seal_agno_table`), and does itself what Agno would do
to those columns inside the database. Uploads are sealed by
:class:`~igni_cloud.storage.attachments.LargeObjectAttachments`.

The keys, ids, scope, times and statuses rows are found by stay as they
are, so queries, keys and row-level security are unchanged. A value
written before sealing reads as it is, and is sealed the next time it is
written.
"""

from __future__ import annotations

import json
import threading
from typing import Any, ClassVar

from sqlalchemy import Column, Table, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.types import TypeDecorator, TypeEngine

from igni_cloud.storage.row_seal import RowSeal, RowsKey
from igni_core.core.db.content import Sealable


class SealedRows:
    """The process's seal on its life's rows: the cloud layer's ``row_seal()``."""

    #: Agno's content columns, by Agno's table type; everything else of
    #: theirs (ids, ``user_id``, types, statuses, times) stays as it is.
    AGNO_CONTENT: ClassVar[dict[str, tuple[str, ...]]] = {
        "sessions": (
            "session_data",
            "agent_data",
            "team_data",
            "workflow_data",
            "metadata",
            "summary",
        ),
        "runs": ("run_data",),
        "memories": ("memory", "input", "feedback", "topics"),
        "learnings": ("content", "metadata"),
    }

    _lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self, seal: RowSeal) -> None:
        self.seal = seal

    @classmethod
    def from_env(cls) -> SealedRows:
        """The rows key Fleet handed this VM (``IGNI_ROWS_KEY_FILE``); raises without one."""
        return cls(RowSeal(RowsKey.from_env()))

    @classmethod
    def current(cls) -> SealedRows | None:
        """The seal in use in this process; ``None`` where rows are written as they are."""
        seal = Sealable.current()
        return seal if isinstance(seal, SealedRows) else None

    # ── igni's columns (``ColumnSeal``) ───────────────────────────

    def seal_text(self, where: str, text: str) -> str:
        return self.seal.seal_text(where, text)

    def open_text(self, where: str, value: str) -> str:
        return self.seal.open_text(where, value)

    # ── Agno's tables ─────────────────────────────────────────────

    @classmethod
    def seal_agno_table(cls, table_type: str, table: Table) -> None:
        """Give the content columns of one of Agno's tables, as Agno found it, a sealing type."""
        names = [n for n in cls.AGNO_CONTENT.get(table_type, ()) if n in table.c]
        if all(isinstance(table.c[n].type, SealedJson | SealedAgnoText) for n in names):
            return
        with cls._lock:
            for name in names:
                cls._seal_column(table.c[name])

    @staticmethod
    def _seal_column(column: Column[Any]) -> None:
        original = column.type
        if isinstance(original, SealedJson | SealedAgnoText):
            return
        where = f"{column.table.name}.{column.name}"
        if isinstance(original, JSONB) or original.__class__.__name__ in {"JSON", "JSONB"}:
            column.type = SealedJson(where, original)
        else:
            column.type = SealedAgnoText(where, original)


class SealedAgnoText(TypeDecorator[str]):
    """One of Agno's text columns, sealed while :class:`SealedRows` is in use."""

    impl = Text
    cache_ok = True

    def __init__(self, where: str, original: TypeEngine[Any]) -> None:
        super().__init__()
        self.where = where
        self._original = original

    def load_dialect_impl(self, dialect: Any) -> TypeEngine[Any]:
        return dialect.type_descriptor(self._original)

    def process_bind_param(self, value: Any, dialect: Any) -> Any:
        rows = SealedRows.current()
        if rows is None or value is None:
            return value
        return rows.seal_text(self.where, str(value))

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        rows = SealedRows.current()
        if rows is None or value is None:
            return value
        return rows.open_text(self.where, value)


class SealedJson(TypeDecorator[Any]):
    """One of Agno's JSON document columns, stored as one sealed JSON string while sealing."""

    impl = JSONB
    cache_ok = True

    def __init__(self, where: str, original: TypeEngine[Any]) -> None:
        super().__init__()
        self.where = where
        self._original = original

    def load_dialect_impl(self, dialect: Any) -> TypeEngine[Any]:
        return dialect.type_descriptor(self._original)

    def process_bind_param(self, value: Any, dialect: Any) -> Any:
        rows = SealedRows.current()
        if rows is None or value is None:
            return value
        # A JSON string scalar: a ``jsonb_set`` on it fails loudly rather
        # than adding a plaintext key beside the seal.
        return rows.seal_text(self.where, json.dumps(value))

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        rows = SealedRows.current()
        if rows is not None and RowSeal.is_sealed(value):
            return json.loads(rows.open_text(self.where, value))
        return value


__all__ = ["SealedAgnoText", "SealedJson", "SealedRows"]
