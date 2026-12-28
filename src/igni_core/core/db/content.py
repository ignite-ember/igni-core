"""Which columns hold what someone wrote, and who seals them.

``docs/CLOUD.md`` §9, "Sealed rows". A column holding what a person, an
agent or a tool wrote — a message, a prompt, a tool's arguments or
result, a memory, a setting's value, a title — is declared
:class:`SealableText` (or :class:`SealableString`). The columns rows are
found, kept apart, sorted and keyed by (ids, the scope, times, statuses)
are not: they stay as they are, so every query and row-level security
still work.

On the desktop nothing changes: no seal is in use, and a sealable column
reads and writes as its plain type would. In a shared database the layer
may give one (:meth:`~igni_core.core.layer.Layer.row_seal`): the cloud
seals each value under its producer life's rows key, which Fleet hands
the VM and destroys when the life is erased, so the rows — and every
backup of them — are unreadable from then on. :meth:`ContentSealing.ensure`
asks the layer before the first scoped database opens; a layer that must
seal and cannot (no key) raises there, and nothing is read or written.

The types ask for the seal on every value they bind or read, rather than
being swapped for sealing ones: a statement built before the seal was in
use (the ORM keeps its inserts) seals all the same.
"""

from __future__ import annotations

import importlib
import threading
from collections.abc import Iterator
from typing import Any, ClassVar, Protocol

from sqlalchemy import Column, MetaData, String, Table, Text, event
from sqlalchemy.types import TypeDecorator


class ColumnSeal(Protocol):
    """Seals and opens the values of sealable columns (``<table>.<column>`` says which)."""

    def seal_text(self, where: str, text: str) -> str:
        """``text``, sealed for the column ``where``."""

    def open_text(self, where: str, value: str) -> str:
        """A sealed value's text, or ``value`` itself when it was never sealed."""


class Sealable:
    """The seal in use in this process: ``None`` (the desktop) writes values as they are."""

    _seal: ClassVar[ColumnSeal | None] = None

    @classmethod
    def use(cls, seal: ColumnSeal | None) -> None:
        cls._seal = seal

    @classmethod
    def current(cls) -> ColumnSeal | None:
        return cls._seal


class _SealableType(TypeDecorator[str]):
    """A text column whose values are sealed while a seal is in use."""

    cache_ok = True

    def __init__(self) -> None:
        super().__init__()
        #: ``<table>.<column>``, learnt when the column joins its table.
        self.where: str | None = None

    def _set_parent(self, parent: Any, **kw: Any) -> None:
        # A type decorator is told the column it is given to (SQLAlchemy's
        # schema event, as ``Enum`` is); the table comes later.
        super()._set_parent(parent, **kw)
        if isinstance(parent, Column):
            event.listen(parent, "after_parent_attach", self._attached)

    def _attached(self, column: Column[Any], table: Table) -> None:
        self.where = f"{table.name}.{column.name}"

    def _place(self) -> str:
        if self.where is None:
            raise RuntimeError("a sealable column outside any table is never sealed")
        return self.where

    def process_bind_param(self, value: Any, dialect: Any) -> Any:
        seal = Sealable.current()
        if seal is None or value is None:
            return value
        return seal.seal_text(self._place(), str(value))

    def process_result_value(self, value: Any, dialect: Any) -> Any:
        seal = Sealable.current()
        if seal is None or value is None:
            return value
        return seal.open_text(self._place(), value)

    def process_literal_param(self, value: Any, dialect: Any) -> str:
        if Sealable.current() is not None:
            raise TypeError(f"{self.where} is sealed: it is never written into SQL text")
        return str(self.impl_instance.literal_processor(dialect)(value))  # type: ignore[misc]


class SealableText(_SealableType):
    """``Text`` holding what someone wrote."""

    impl = Text
    # SQLAlchemy reads it from each class, not its bases: without it every
    # statement on the column is compiled afresh.
    cache_ok = True


class SealableString(_SealableType):
    """``String`` holding what someone wrote."""

    impl = String
    cache_ok = True


class Content:
    """igni's sealable columns, and the modules that declare its tables."""

    #: Every module that declares igni's tables, so that one import finds
    #: them all (``migrations/env.py`` and the tests alike).
    MODEL_MODULES: ClassVar[tuple[str, ...]] = (
        "igni_core.core.approvals.tables",
        "igni_core.core.loop.db_models",
        "igni_core.core.scheduler.db_models",
        "igni_core.core.scheduler.run_db_models",
        "igni_core.core.session.client_state",
        "igni_core.core.session.pending_messages",
        "igni_core.core.session.queued_messages",
        "igni_core.core.session.session_directories",
        "igni_core.core.session.session_preferences",
        "igni_core.core.session.session_reads",
        "igni_core.core.tools.process_store",
        "igni_core.core.utils.attachment_store",
        "igni_core.core.utils.memory_files",
        "igni_core.extensions.service_events",
        "igni_core.extensions.service_threads",
        "igni_core.extensions.settings_values",
        "igni_core.notifications.local_store",
    )

    @classmethod
    def import_models(cls) -> None:
        """Import every module that declares a table of igni's."""
        for name in cls.MODEL_MODULES:
            importlib.import_module(name)

    @staticmethod
    def sealable(column: Column[Any]) -> bool:
        return isinstance(column.type, _SealableType)

    @classmethod
    def columns(cls, metadata: MetaData) -> Iterator[Column[Any]]:
        """The sealable columns of every table in ``metadata``."""
        for table in metadata.tables.values():
            for column in table.columns:
                if cls.sealable(column):
                    yield column


class ContentSealing:
    """Asks the process's layer, before a scoped database opens, for its seal."""

    _lock: ClassVar[threading.Lock] = threading.Lock()
    #: The layer that answered.
    _asked: ClassVar[object | None] = None

    @classmethod
    def ensure(cls) -> None:
        """Put the layer's seal in use, if it has one.

        Raises what the layer raises when it must seal and cannot — the
        cloud without its rows key — every time it is asked, so no
        producer database ever opens unsealed.
        """
        from igni_core.core.layer import layers

        layer = layers.current()
        if cls._asked is layer:
            return
        with cls._lock:
            if cls._asked is layer:
                return
            Sealable.use(layer.row_seal())
            cls._asked = layer

    @classmethod
    def reset(cls) -> None:
        """Forget the answer, and write values as they are again (tests)."""
        with cls._lock:
            Sealable.use(None)
            cls._asked = None


__all__ = [
    "ColumnSeal",
    "Content",
    "ContentSealing",
    "Sealable",
    "SealableString",
    "SealableText",
]
