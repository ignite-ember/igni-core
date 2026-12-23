"""Acts when a VM profile's terminal or files move while igni runs."""

from __future__ import annotations

import asyncio

from igni_core.backend.terminal.terminal import Send
from igni_core.backend.terminal.terminal_registry import TerminalRegistry
from igni_core.core.activity.background import BackgroundTasks
from igni_core.core.workspace_access.in_effect import WorkspaceAccessInEffect
from igni_core.protocol.schemas.push import push_workspace_access_changed
from igni_core.protocol.schemas.push_payloads import WorkspaceAccessChangedPayload


class WorkspaceAccessWatch:
    """Closes the open terminals once the terminal is off, and tells every window what moved."""

    def __init__(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        terminals: TerminalRegistry,
        send: Send,
    ) -> None:
        self._loop = loop
        self._terminals = terminals
        self._send = send
        self._telling: set[asyncio.Task[None]] = set()
        self._told = WorkspaceAccessInEffect.current()
        WorkspaceAccessInEffect.listen(self)

    def access_read(self) -> None:
        """The policy was read again: act on igni's own loop, whichever thread read it."""
        if not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._act)

    def _act(self) -> None:
        if WorkspaceAccessInEffect.terminal_refusal() is not None:
            self._terminals.close_every_one()
        now = WorkspaceAccessInEffect.current()
        if now != self._told:
            self._told = now
            task = BackgroundTasks.shared().daemon(self._tell(), name="workspace-access-changed")
            self._telling.add(task)
            task.add_done_callback(self._telling.discard)

    async def _tell(self) -> None:
        await self._send(push_workspace_access_changed(WorkspaceAccessChangedPayload()))


__all__ = ["WorkspaceAccessWatch"]
