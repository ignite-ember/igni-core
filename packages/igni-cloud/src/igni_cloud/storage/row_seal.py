"""Sealing a producer life's rows under its rows key (AES-256-GCM).

``docs/CLOUD.md`` §9, "Sealed rows". Fleet keeps a **rows key** per
producer incarnation, wrapped by a key-service key of its own, and hands
it to the VM as a file (``IGNI_ROWS_KEY_FILE``: 128 hex characters, the
64 bytes of the key). Erasing the life destroys that key-service key, so
every sealed value — in the database and in every backup of it — is
unreadable from then on. A reset after inactivity or a person's removal
keeps it: the rows outlive both.

Nothing here imports igni or Agno: the admin's export
(:mod:`igni_cloud.db.producer_data`) opens the same values with the key
the node agent hands it.

* **A value** (a column's text, or a JSON document's text) becomes
  ``igni.s1.`` and the URL-safe base64, unpadded, of one flags byte, a
  random 96-bit nonce and the AES-256-GCM ciphertext with its tag. The
  additional data names where the value lives (``<table>.<column>``), so
  a value moved to another column does not open. A value longer than
  512 bytes is compressed first when that makes it shorter (flag 1):
  ciphertext does not compress, so PostgreSQL's own compression no longer
  would. The prefix tells a sealed value from one written before sealing
  (or a column's server default, ``""``), which is read as it is.
* **An upload's bytes** are sealed in frames of :attr:`RowSeal.FRAME`
  plaintext bytes, each a nonce and its ciphertext; the additional data
  names the upload, the frame's index and whether it is the last, so
  frames cannot be reordered, dropped or cut short undetected.
* **The key** is not used as it is: the AES key is HKDF-SHA256 of it,
  labelled ``igni database rows v1``.
"""

from __future__ import annotations

import base64
import os
import zlib
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import ClassVar

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


class RowsKeyError(RuntimeError):
    """The rows key is missing or is not a rows key."""


class SealBroken(ValueError):
    """A sealed value does not open: another key, another place, or altered."""


class RowsKey:
    """A producer life's rows key, as Fleet hands it over."""

    #: The environment variable naming the file the node agent writes.
    ENV: ClassVar[str] = "IGNI_ROWS_KEY_FILE"
    LENGTH: ClassVar[int] = 64
    _LABEL: ClassVar[bytes] = b"igni database rows v1"

    def __init__(self, material: bytes) -> None:
        if len(material) != self.LENGTH:
            raise RowsKeyError(f"a rows key is {self.LENGTH} bytes, not {len(material)}")
        self._aead = AESGCM(
            HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=self._LABEL).derive(material)
        )

    @classmethod
    def from_file(cls, path: str | Path) -> RowsKey:
        try:
            text = Path(path).read_text(encoding="ascii").strip()
        except FileNotFoundError as exc:
            raise RowsKeyError(f"{path}: no rows key there") from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise RowsKeyError(f"{path}: the rows key cannot be read ({exc})") from exc
        try:
            material = bytes.fromhex(text)
        except ValueError as exc:
            raise RowsKeyError(f"{path}: a rows key is {cls.LENGTH * 2} hex characters") from exc
        return cls(material)

    @classmethod
    def from_env(cls) -> RowsKey:
        path = os.environ.get(cls.ENV, "").strip()
        if not path:
            raise RowsKeyError(
                f"{cls.ENV} is not set: Fleet hands every VM its life's rows key, "
                "and igni writes no row it cannot seal"
            )
        return cls.from_file(path)

    @property
    def aead(self) -> AESGCM:
        return self._aead


class RowSeal:
    """Seals and opens one life's values with its :class:`RowsKey`."""

    PREFIX: ClassVar[str] = "igni.s1."
    #: The plaintext bytes in one frame of an upload.
    FRAME: ClassVar[int] = 64 * 1024
    #: Nonce and tag: what each sealed value or frame adds.
    OVERHEAD: ClassVar[int] = 12 + 16
    _COMPRESS_FROM: ClassVar[int] = 512
    _PLAIN: ClassVar[int] = 0
    _ZLIB: ClassVar[int] = 1
    _VALUE: ClassVar[bytes] = b"igni rows v1\0value\0"
    _UPLOAD: ClassVar[bytes] = b"igni rows v1\0upload\0"

    def __init__(self, key: RowsKey) -> None:
        self._aead = key.aead

    @classmethod
    def is_sealed(cls, value: object) -> bool:
        return isinstance(value, str) and value.startswith(cls.PREFIX)

    @staticmethod
    def upload(attachment_id: str) -> str:
        """What an upload's frames are sealed for: its table and id."""
        return f"attachments.{attachment_id}"

    # ── Values ────────────────────────────────────────────────────

    def seal(self, where: str, plaintext: bytes) -> str:
        """``plaintext``, sealed for the column ``where`` (``<table>.<column>``)."""
        flags, body = self._PLAIN, plaintext
        if len(plaintext) > self._COMPRESS_FROM:
            packed = zlib.compress(plaintext, 1)
            if len(packed) < len(plaintext):
                flags, body = self._ZLIB, packed
        nonce = os.urandom(12)
        sealed = self._aead.encrypt(nonce, body, self._VALUE + where.encode() + bytes([flags]))
        raw = bytes([flags]) + nonce + sealed
        return self.PREFIX + base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def open(self, where: str, value: str) -> bytes:
        """The plaintext of a value :meth:`seal` made for ``where``."""
        if not self.is_sealed(value):
            raise SealBroken(f"{where}: not a sealed value")
        body = value[len(self.PREFIX) :]
        try:
            raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        except ValueError as exc:
            raise SealBroken(f"{where}: a sealed value that is not base64") from exc
        if len(raw) < 1 + self.OVERHEAD or raw[0] not in (self._PLAIN, self._ZLIB):
            raise SealBroken(f"{where}: not a sealed value of this version")
        flags, nonce, sealed = raw[0], raw[1:13], raw[13:]
        try:
            body_bytes = self._aead.decrypt(
                nonce, sealed, self._VALUE + where.encode() + bytes([flags])
            )
        except InvalidTag as exc:
            raise SealBroken(f"{where}: the value does not open with this life's rows key") from exc
        return zlib.decompress(body_bytes) if flags == self._ZLIB else body_bytes

    def seal_text(self, where: str, text: str) -> str:
        return self.seal(where, text.encode("utf-8"))

    def open_text(self, where: str, value: str) -> str:
        """A sealed value's text, or ``value`` itself when it was never sealed."""
        if not self.is_sealed(value):
            return value
        return self.open(where, value).decode("utf-8")

    # ── Uploads ───────────────────────────────────────────────────

    def seal_frames(self, upload: str, chunks: Iterable[bytes]) -> Iterator[bytes]:
        """``chunks`` as sealed frames of :attr:`FRAME` plaintext bytes each (the last shorter)."""
        index = 0
        pending = b""
        for chunk in chunks:
            pending += chunk
            while len(pending) > self.FRAME:
                yield self._frame(upload, index, pending[: self.FRAME], last=False)
                pending = pending[self.FRAME :]
                index += 1
        yield self._frame(upload, index, pending, last=True)

    def frame_size(self, plaintext: int) -> int:
        """The sealed size of a frame of ``plaintext`` bytes."""
        return plaintext + self.OVERHEAD

    def sealed_size(self, size: int) -> int:
        """How many bytes an upload of ``size`` plaintext bytes takes, sealed."""
        frames = max(1, -(-size // self.FRAME))
        return size + frames * self.OVERHEAD

    def open_frames(self, upload: str, frames: Iterable[bytes]) -> Iterator[bytes]:
        """The plaintext of an upload's sealed frames, one frame's worth at a time."""
        last = False
        for index, frame in enumerate(frames):
            if last:
                raise SealBroken(f"upload {upload}: a frame after the last one")
            if len(frame) < self.OVERHEAD:
                raise SealBroken(f"upload {upload}: frame {index} is cut short")
            if len(frame) < self.frame_size(self.FRAME):
                last = True
                yield self._open_frame(upload, index, frame, last=True)
                continue
            # A full frame is the last one when the size is a multiple of FRAME.
            try:
                plain = self._open_frame(upload, index, frame, last=False)
            except SealBroken:
                plain = self._open_frame(upload, index, frame, last=True)
                last = True
            yield plain
        if not last:
            raise SealBroken(f"upload {upload}: its last frame is missing")

    def _frame(self, upload: str, index: int, data: bytes, *, last: bool) -> bytes:
        nonce = os.urandom(12)
        return nonce + self._aead.encrypt(nonce, data, self._frame_ad(upload, index, last))

    def _open_frame(self, upload: str, index: int, frame: bytes, *, last: bool) -> bytes:
        try:
            return self._aead.decrypt(frame[:12], frame[12:], self._frame_ad(upload, index, last))
        except InvalidTag as exc:
            raise SealBroken(f"upload {upload}: frame {index} does not open") from exc

    def _frame_ad(self, upload: str, index: int, last: bool) -> bytes:
        return self._UPLOAD + f"{upload}\0{index}\0{int(last)}".encode()


__all__ = ["RowSeal", "RowsKey", "RowsKeyError", "SealBroken"]
