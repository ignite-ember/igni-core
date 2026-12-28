"""Uploads in PostgreSQL: a large object per upload, a row per object.

``docs/CLOUD.md`` §9. Written and read through the server-side ``lo_*``
functions, inside one transaction — so a failed upload leaves neither a
row nor an orphaned object behind — and a chunk at a time, so an upload
is never held whole in memory. Named ``attachment:<id>``; a reader asks
:meth:`LargeObjectAttachments.local_path` for a readable copy.

In the cloud an upload's bytes are sealed under the life's rows key
(:class:`~igni_cloud.storage.row_seal.RowSeal`, in frames) and its
filename with the row's other content; ``size`` stays the plaintext
size. An upload written before sealing is read as it is: its object is
exactly ``size`` bytes long, a sealed one longer.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterable, Iterator
from pathlib import Path

from sqlalchemy import delete, select, text

from igni_cloud.storage.row_seal import RowSeal, SealBroken
from igni_cloud.storage.sealed_columns import SealedRows
from igni_core.core.db.database import Database
from igni_core.core.db.urls import Dialect
from igni_core.core.utils.attachment_store import AttachmentModel, Attachments, StoredAttachment


class LargeObjectAttachments(Attachments):
    """The cloud's: a PostgreSQL large object per upload, a row per object."""

    #: ``INV_WRITE`` and ``INV_READ`` from ``libpq-fs.h``.
    _INV_WRITE = 0x20000
    _INV_READ = 0x40000

    def __init__(self, db: Database, project_dir: Path | None = None) -> None:
        if db.url.dialect is not Dialect.POSTGRESQL:
            raise ValueError("large objects are PostgreSQL's")
        self._db = db
        #: Where :meth:`local_path` writes readable copies.
        self._project_dir = project_dir if project_dir is not None else Path.cwd()

    def save(self, session_id: str, filename: str, chunks: Iterable[bytes]) -> StoredAttachment:
        attachment_id = uuid.uuid4().hex
        size = 0

        def counted() -> Iterator[bytes]:
            nonlocal size
            for chunk in chunks:
                if chunk:
                    size += len(chunk)
                    yield chunk

        sealed = SealedRows.current()
        written: Iterable[bytes] = (
            counted()
            if sealed is None
            else sealed.seal.seal_frames(RowSeal.upload(attachment_id), counted())
        )
        with self._db.sync_session() as session, session.begin():
            connection = session.connection()
            oid = int(connection.scalar(text("SELECT lo_create(0)")))
            fd = connection.scalar(
                text("SELECT lo_open(:oid, :mode)"), {"oid": oid, "mode": self._INV_WRITE}
            )
            for chunk in written:
                connection.execute(text("SELECT lowrite(:fd, :data)"), {"fd": fd, "data": chunk})
            connection.execute(text("SELECT lo_close(:fd)"), {"fd": fd})
            session.add(
                AttachmentModel(
                    **self._db.scope.stamp(),
                    id=attachment_id,
                    session_id=session_id,
                    filename=self.safe_name(filename),
                    oid=oid,
                    size=size,
                    created_at=int(time.time()),
                )
            )
        return StoredAttachment(ref=f"{self.REF_PREFIX}{attachment_id}", size=size)

    def _row(self, ref: str) -> AttachmentModel | None:
        attachment_id = ref.removeprefix(self.REF_PREFIX)
        with self._db.sync_session() as session:
            return session.scalar(
                select(AttachmentModel).where(
                    self._db.scope.where(AttachmentModel), AttachmentModel.id == attachment_id
                )
            )

    def local_path(self, ref: str) -> Path | None:
        if not ref.startswith(self.REF_PREFIX):
            return self._kept_file(ref)
        row = self._row(ref)
        if row is None:
            return None
        cache = (
            self.directory(self._project_dir)
            / self.session_directory(row.session_id)
            / f"{row.id}-{row.filename}"
        )
        if cache.is_file() and cache.stat().st_size == row.size:
            return cache
        cache.parent.mkdir(parents=True, exist_ok=True)
        partial = cache.with_name(cache.name + ".partial")
        with partial.open("wb") as out:
            for chunk in self.open(ref):
                out.write(chunk)
        partial.replace(cache)
        return cache

    def open(self, ref: str) -> Iterator[bytes]:
        if not ref.startswith(self.REF_PREFIX):
            path = self._kept_file(ref)
            if path is None:
                raise FileNotFoundError(f"{ref}: not an upload this project keeps")
            return self._file_chunks(path)
        return self._read_object(ref)

    def _read_object(self, ref: str) -> Iterator[bytes]:
        row = self._row(ref)
        if row is None:
            raise FileNotFoundError(ref)
        with self._db.sync_session() as session, session.begin():
            connection = session.connection()
            fd = connection.scalar(
                text("SELECT lo_open(:oid, :mode)"), {"oid": row.oid, "mode": self._INV_READ}
            )
            length = int(connection.scalar(text("SELECT lo_lseek64(:fd, 0, 2)"), {"fd": fd}))
            connection.execute(text("SELECT lo_lseek64(:fd, 0, 0)"), {"fd": fd})

            def read(size: int) -> Iterator[bytes]:
                while True:
                    chunk = connection.scalar(
                        text("SELECT loread(:fd, :size)"), {"fd": fd, "size": size}
                    )
                    if not chunk:
                        return
                    yield bytes(chunk)

            if length == row.size:
                # Written before sealing: the bytes as they are.
                yield from read(self.CHUNK)
            else:
                sealed = SealedRows.current()
                if sealed is None:
                    raise SealBroken(f"{ref}: sealed, and this process has no rows key")
                if length != sealed.seal.sealed_size(row.size):
                    raise SealBroken(f"{ref}: {length} bytes stored for {row.size}")
                yield from sealed.seal.open_frames(
                    RowSeal.upload(row.id), read(sealed.seal.frame_size(RowSeal.FRAME))
                )
            connection.execute(text("SELECT lo_close(:fd)"), {"fd": fd})

    def delete(self, ref: str) -> bool:
        row = self._row(ref)
        if row is None:
            return False
        with self._db.sync_session() as session, session.begin():
            session.execute(text("SELECT lo_unlink(:oid)"), {"oid": row.oid})
            session.execute(
                delete(AttachmentModel).where(
                    self._db.scope.where(AttachmentModel), AttachmentModel.id == row.id
                )
            )
        return True


__all__ = ["LargeObjectAttachments"]
