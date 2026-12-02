"""The recent output of a terminal, kept so a window coming back can replay it."""

from __future__ import annotations

from collections import deque


class TerminalScrollback:
    """The last ``limit`` characters a terminal printed, oldest first.

    A ring of the chunks as they were sent: when the total passes the
    limit the oldest are dropped, and a chunk cut in two keeps only what
    follows its first line break, so a replay starts on a whole line (a
    single line longer than the room left is kept as its tail).
    """

    LIMIT = 256 * 1024

    def __init__(self, limit: int = LIMIT) -> None:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        self._limit = limit
        self._chunks: deque[str] = deque()
        self._size = 0

    @property
    def size(self) -> int:
        """How many characters are kept."""
        return self._size

    def add(self, text: str) -> None:
        """Keep ``text``, dropping the oldest output past the limit."""
        if not text:
            return
        self._chunks.append(text)
        self._size += len(text)
        while self._size > self._limit:
            oldest = self._chunks.popleft()
            self._size -= len(oldest)
            room = self._limit - self._size
            if room <= 0:
                continue
            tail = oldest[-room:]
            line = tail.find("\n")
            if line >= 0:
                tail = tail[line + 1 :]
            if tail:
                self._chunks.appendleft(tail)
                self._size += len(tail)

    def text(self) -> str:
        """Everything kept, as one string."""
        return "".join(self._chunks)


__all__ = ["TerminalScrollback"]
