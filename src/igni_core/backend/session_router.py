"""A message for a session, to that session's runtime.

Everything a window sends that is not a pool-level call routes by its
``session_id`` stamp: an empty one to the boot session, an id the pool
has not loaded to that session resumed. The session list is the boot
project's whatever the stamp says.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Protocol

from igni_core.backend.message_dispatcher import MessageDispatcher
from igni_core.backend.pool_directories import PoolDirectories
from igni_core.backend.pool_wiring import PoolWiring
from igni_core.backend.schemas_pool import AttachRefused
from igni_core.backend.schemas_rpc import AttachSessionResult
from igni_core.backend.session_pool import SessionPool, SessionRuntime
from igni_core.protocol import messages as msg
from igni_core.protocol.messages import Message

logger = logging.getLogger(__name__)


class InboundWatcher(Protocol):
    """Shown every message a window sends that a runtime handles."""

    def __call__(self, message: Message, /) -> None: ...


class SessionRouter:
    """The pool, and the routing of each message to one of its runtimes."""

    def __init__(
        self,
        *,
        pool: SessionPool,
        dirs: PoolDirectories,
        wiring: PoolWiring,
        default_dispatcher: MessageDispatcher,
    ) -> None:
        self._pool = pool
        self._dirs = dirs
        self._wiring = wiring
        self._default_dispatcher = default_dispatcher
        self._watchers: list[InboundWatcher] = []

    @property
    def pool(self) -> SessionPool:
        return self._pool

    def dir_for(self, session_id: str) -> Path:
        """The folder ``session_id`` works in; the backend's own when it has none that exists."""
        return self._dirs.dir_for(session_id)

    def watch_inbound(self, watcher: InboundWatcher) -> None:
        self._watchers.append(watcher)

    async def attach(
        self, session_id: str, project_dir: str | None
    ) -> AttachSessionResult | AttachRefused:
        """Bind or create a session, optionally in a specific directory.

        Attaching is not looking: a window says which session it shows by
        writing its model's ``session``, so nothing is announced here.
        """
        claimed = self._dirs.claim(session_id, project_dir)
        if isinstance(claimed, AttachRefused):
            return claimed
        # A binding, not a message: an id a runtime moved on from with
        # ``/clear`` is that old chat's, resumed apart (``get_or_resume``).
        runtime = await self._pool.get_or_resume(claimed)
        # HOOKS.md: SessionStart fires when a session begins or resumes —
        # in a window, when it opens or creates one (once per session).
        await runtime.backend.fire_session_start_hook()
        return AttachSessionResult(
            session_id=runtime.backend.session_id,
            project_dir=str(runtime.backend.project_dir),
        )

    async def open_in(self, session_id: str, project_dir: str | Path) -> SessionRuntime:
        """``session_id``'s runtime, recorded in ``project_dir`` first when it is new."""
        if self._pool.find(session_id) is None:
            self._dirs.record(session_id, project_dir)
        return await self._pool.get_or_create(session_id)

    def dispatcher_for(self, runtime: SessionRuntime) -> MessageDispatcher:
        if runtime is self._pool.default:
            return self._default_dispatcher
        return self._wiring.dispatcher_for(runtime)

    async def route(self, message: Message) -> None:
        for watcher in self._watchers:
            watcher(message)
        if isinstance(message, msg.SessionList):
            await self._default_dispatcher.dispatch(message)
            return
        runtime = await self._pool.get_or_create(message.session_id)
        # Before and after: handling it can change the runtime's id (``/clear``,
        # a resume), and the pool routes the old and the new id by ``known_ids``.
        runtime.register_id()
        await self.dispatcher_for(runtime).dispatch(message)
        runtime.register_id()
        self._dirs.record_if_changed(runtime)

    def refresh_agents(self) -> None:
        """Rebuild every live session's agents.

        What extensions do to the prompts and agents changed; a session
        built before it would otherwise keep the old ones until something
        else rebuilt it.
        """
        for runtime in self._pool.runtimes:
            runtime.backend.reload_agents()

    def follow_server(self, api_url: str, portal_url: str) -> None:
        """Point every live session at the server just chosen."""
        for runtime in self._pool.runtimes:
            try:
                runtime.backend.controllers.auth.follow_server(api_url, portal_url)
            except Exception:  # noqa: BLE001 — one session must not keep the rest behind
                logger.exception("a session could not follow the server choice")

    def follow_sign_in(self, api_url: str, portal_url: str) -> None:
        """Hand every live session the sign-in just made, with the server's models."""
        for runtime in self._pool.runtimes:
            try:
                runtime.backend.controllers.auth.follow_sign_in(api_url, portal_url)
            except Exception:  # noqa: BLE001 — one session must not keep the rest behind
                logger.exception("a session could not take on the sign-in")
