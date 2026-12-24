"""Every open terminal, by the session it was opened for."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from igni_core.backend.schemas_terminal import TerminalAttached, TerminalInfo, TerminalOpened
from igni_core.backend.terminal.exceptions import TerminalLimitReached
from igni_core.backend.terminal.terminal import Send, Terminal
from igni_core.backend.terminal.terminal_process import TerminalProcess
from igni_core.core.activity.background import BackgroundTasks
from igni_core.core.utils.audit import AuditEntry, AuditLogger, TerminalDetails

logger = logging.getLogger(__name__)

#: Builds the PTY a new terminal runs on: ``(cwd, cols, rows)``.
Spawn = Callable[[Path, int, int], TerminalProcess]


class TerminalRegistry:
    """Opens, lists, reattaches and ends the terminals of each session.

    A terminal is its session's: a window reaches only the terminals of
    the session it names, and another session's id is not found. Its
    output goes to the windows watching it; when a window's connection
    goes away it stops watching, and the shell runs on for the next
    window to reattach. A terminal ends when it is closed, when its shell
    exits, when its session is deleted, when a VM's profile turns the
    terminal off, and when igni stops. Each open and each end is written to the audit log; what was typed or printed
    never is.
    """

    MAX_PER_SESSION = 8
    MAX_OPEN = 64

    def __init__(
        self,
        *,
        send: Send,
        cwd: Path,
        audit: AuditLogger | None = None,
        spawn: Spawn = TerminalProcess.for_this_platform,
    ) -> None:
        self._send = send
        self._cwd = cwd
        self._audit = audit
        self._spawn = spawn
        self._by_session: dict[str, dict[str, Terminal]] = {}
        self._closing: set[asyncio.Task[None]] = set()

    def count(self, session_id: str) -> int:
        """How many terminals ``session_id`` has open."""
        return len(self._by_session.get(session_id, {}))

    def total(self) -> int:
        """How many terminals are open, in every session."""
        return sum(len(by_id) for by_id in self._by_session.values())

    def open(
        self, session_id: str, client_id: str, cols: int, rows: int, cwd: Path | None = None
    ) -> TerminalOpened:
        """Start a shell for ``session_id`` in ``cwd`` (else the launch folder), watched by ``client_id``."""
        if self.count(session_id) >= self.MAX_PER_SESSION:
            raise TerminalLimitReached(
                f"a chat may have at most {self.MAX_PER_SESSION} terminals open; close one first"
            )
        if self.total() >= self.MAX_OPEN:
            raise TerminalLimitReached(
                f"igni may have at most {self.MAX_OPEN} terminals open; close one first"
            )
        where = cwd or self._cwd
        terminal = Terminal(
            terminal_id=f"term-{secrets.token_hex(8)}",
            session_id=session_id,
            client_id=client_id,
            process=self._spawn(where, cols, rows),
            cwd=str(where),
            send=self._send,
        )
        terminal.start(self._ended)
        self._by_session.setdefault(session_id, {})[terminal.terminal_id] = terminal
        self._write_audit(terminal, "opened")
        return TerminalOpened(
            terminal_id=terminal.terminal_id, shell=terminal.shell, cwd=terminal.cwd
        )

    def of_session(self, session_id: str) -> list[TerminalInfo]:
        """``session_id``'s running terminals, in the order they were opened."""
        return [
            TerminalInfo(terminal_id=t.terminal_id, shell=t.shell, cwd=t.cwd)
            for t in self._by_session.get(session_id, {}).values()
        ]

    def attach(self, session_id: str, terminal_id: str, client_id: str) -> TerminalAttached:
        """Watch ``session_id``'s terminal from ``client_id``, with what it printed before."""
        terminal = self.get(session_id, terminal_id)
        scrollback = terminal.watch(client_id)
        return TerminalAttached(
            terminal_id=terminal.terminal_id,
            shell=terminal.shell,
            cwd=terminal.cwd,
            scrollback=scrollback,
        )

    def get(self, session_id: str, terminal_id: str) -> Terminal:
        """``session_id``'s terminal ``terminal_id``; ``LookupError`` when it has none by that id."""
        terminal = self._by_session.get(session_id, {}).get(terminal_id)
        if terminal is None:
            raise LookupError(f"no terminal {terminal_id!r} is open in this chat")
        return terminal

    def detached(self, client_id: str) -> None:
        """``client_id`` went away: it stops watching, and every shell runs on."""
        for by_id in self._by_session.values():
            for terminal in by_id.values():
                terminal.unwatch(client_id)

    def session_deleted(self, session_id: str) -> None:
        """``session_id`` was deleted: end its terminals, in the background."""
        self._close_in_background(list(self._by_session.get(session_id, {}).values()))

    def close_every_one(self) -> None:
        """The terminal was turned off: end them all, in the background."""
        self._close_in_background(
            [t for by_id in self._by_session.values() for t in by_id.values()]
        )

    async def close_all(self) -> None:
        """End every terminal: igni is stopping."""
        terminals = [t for by_id in self._by_session.values() for t in by_id.values()]
        await asyncio.gather(*(self._close_quietly(t) for t in terminals))
        if self._closing:
            await asyncio.gather(*self._closing, return_exceptions=True)

    def connection_watcher(self, event: str, client_id: str) -> None:
        """What the transport tells of a connection: on ``detached``, it stops watching."""
        if event == "detached":
            self.detached(client_id)

    def _close_in_background(self, terminals: list[Terminal]) -> None:
        for terminal in terminals:
            task = BackgroundTasks.shared().daemon(
                self._close_quietly(terminal), name=f"terminal-close-{terminal.terminal_id}"
            )
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)

    async def _close_quietly(self, terminal: Terminal) -> None:
        try:
            await terminal.close()
        except Exception:
            logger.exception("terminal %s did not close cleanly", terminal.terminal_id)

    def _ended(self, terminal: Terminal, exit_code: int | None) -> None:
        by_id = self._by_session.get(terminal.session_id, {})
        if by_id.pop(terminal.terminal_id, None) is None:
            return
        if not by_id:
            self._by_session.pop(terminal.session_id, None)
        self._write_audit(terminal, "closed", exit_code=exit_code)

    def _write_audit(
        self,
        terminal: Terminal,
        action: Literal["opened", "closed"],
        *,
        exit_code: int | None = None,
    ) -> None:
        if self._audit is None:
            return
        closed = action == "closed"
        details = TerminalDetails(
            action=action,
            terminal_id=terminal.terminal_id,
            shell=terminal.shell,
            cwd=terminal.cwd,
            exit_code=exit_code if closed else None,
            duration_s=round(time.monotonic() - terminal.opened_at, 3) if closed else None,
        )
        self._audit.log(AuditEntry.terminal(details))


__all__ = ["Spawn", "TerminalRegistry"]
