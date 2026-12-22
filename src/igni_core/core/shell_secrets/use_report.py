"""Tells igni server which scheduled tasks and workflows limit their runs to named secrets.

Names only, never a value. The report replaces the VM's previous one
(``PUT /v1/me/secrets/uses``), so each is the whole set: the scheduled tasks
and the workflows that name ``secrets``. Sent from a cloud VM only, a moment
after the last change, and best-effort: a failure is logged and the next
change sends again; a run never waits on it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable
from typing import ClassVar, Literal

from pydantic import BaseModel, Field

from igni_core.core.activity import background

logger = logging.getLogger(__name__)

#: A secret's name as igni server stores it; another name names no secret it holds.
_SERVER_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")


class SecretUse(BaseModel):
    """One scheduled task or workflow that limits its runs to these named secrets."""

    kind: Literal["scheduled_task", "workflow"]
    name: str = Field(min_length=1, max_length=200)
    secrets: list[str] = Field(max_length=100)


class SecretUsesReport(BaseModel):
    """Every such job in this VM, as igni server takes it."""

    uses: list[SecretUse] = Field(max_length=1000)


#: Sends a report; ``True`` when igni server stored it.
Sender = Callable[[SecretUsesReport], Awaitable[bool]]


class SecretUseReporter:
    """Keeps the VM's uses and sends them, debounced, through the sender a cloud VM sets."""

    #: How long after the last change the report goes out.
    DELAY_SECONDS: ClassVar[float] = 2.0
    MAX_USES: ClassVar[int] = 1000
    MAX_SECRETS: ClassVar[int] = 100
    MAX_NAME: ClassVar[int] = 200

    _shared: ClassVar[SecretUseReporter | None] = None

    def __init__(self, delay: float | None = None) -> None:
        self._delay = self.DELAY_SECONDS if delay is None else delay
        self._sender: Sender | None = None
        self._tasks: list[SecretUse] = []
        self._workflows: list[SecretUse] = []
        self._sent: SecretUsesReport | None = None
        self._pending: asyncio.Task[None] | None = None
        #: Whether the scheduled tasks were read: until then a report would wipe the server's.
        self._tasks_known = False

    @classmethod
    def shared(cls) -> SecretUseReporter:
        if cls._shared is None:
            cls._shared = cls()
        return cls._shared

    def use_sender(self, sender: Sender | None) -> None:
        """Send through ``sender`` from now on; ``None`` turns reporting off (not a cloud VM).

        Nothing goes out before the scheduled tasks are read: an empty report
        would replace what the VM reported before its restart.
        """
        self._sender = sender
        if sender is not None:
            self._sent = None
            self._schedule()

    def scheduled_tasks(self, uses: list[tuple[str, list[str] | None]]) -> None:
        """The scheduled tasks as they stand now, by name: each one's ``secrets`` or ``None``."""
        self._tasks = self._clean("scheduled_task", uses)
        self._tasks_known = True
        self._schedule()

    def workflows(self, uses: list[tuple[str, list[str] | None]]) -> None:
        """The workflows as loaded now, by name: each one's ``meta.secrets`` or ``None``."""
        self._workflows = self._clean("workflow", uses)
        self._schedule()

    def report(self) -> SecretUsesReport:
        """What would be sent now."""
        uses = (self._tasks + self._workflows)[: self.MAX_USES]
        return SecretUsesReport(uses=uses)

    async def flush(self) -> bool:
        """Send the report now if it changed since the last one stored; ``True`` when stored."""
        sender = self._sender
        if sender is None or not self._tasks_known:
            return False
        report = self.report()
        if report == self._sent:
            return True
        try:
            stored = await sender(report)
        except Exception as exc:  # noqa: BLE001 — best-effort: a failed report never stops anything
            logger.warning("secret uses: the report was not sent (%s)", type(exc).__name__)
            return False
        if stored:
            self._sent = report
        else:
            logger.warning("secret uses: igni server did not store the report")
        return stored

    def _schedule(self) -> None:
        """Send a moment after the last change, once; nothing without a sender or a loop."""
        if self._sender is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._pending is not None and not self._pending.done():
            self._pending.cancel()
        self._pending = background.start(
            self._later(),
            holder="secret-uses",
            reason="telling igni server which jobs name secrets",
            loop=loop,
        )

    async def _later(self) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(self._delay)
            await self.flush()

    def _clean(
        self, kind: Literal["scheduled_task", "workflow"], uses: list[tuple[str, list[str] | None]]
    ) -> list[SecretUse]:
        """Jobs that name secrets, one per name, each name as igni server stores names."""
        seen: dict[str, SecretUse] = {}
        for name, secrets in uses:
            if secrets is None or not name.strip():
                continue
            kept = sorted({s for s in secrets if _SERVER_NAME.match(s)})
            if len(kept) != len(set(secrets)):
                logger.info("secret uses: %s %r names secrets igni server cannot hold", kind, name)
            seen[name] = SecretUse(
                kind=kind, name=name.strip()[: self.MAX_NAME], secrets=kept[: self.MAX_SECRETS]
            )
        return [seen[name] for name in sorted(seen)]


__all__ = ["SecretUse", "SecretUseReporter", "SecretUsesReport", "Sender"]
