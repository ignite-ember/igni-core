"""Session-naming coordinator.

Owns the ``auto_name`` / ``rename`` / ``get_name`` flow that
used to sit inline in the pre-refactor
:class:`SessionPersistence`. Composes:

* :class:`SessionDataService` for reads (so a corrupt row on
  disk drops silently rather than sinking the whole read),
* Agno's ``db.rename_session`` directly for the write path (it's
  a dedicated column-level update, not a ``session_data`` merge),
* :class:`TitleAsker` for the model call that makes a title — not
  Agno's ``aset_session_name``, which blocks the event loop (see
  that module).

A title is asked of the model after a run, which takes seconds. A
name given in them — ``/rename``, a service's :meth:`SessionNamer.title`
— is the one the session keeps: every name write takes the namer's
lock, and the auto-title looks again under it before writing. The
title is for the chat whose run ended, though ``/clear`` moves the
namer on to the new chat meanwhile.

A chat has no row until its first run completes, and ``/rename`` then
has nothing to write on: a name given before it — while the first reply
is still streaming, say — is held, and written the moment the run's end
titles the chat, in place of the title.

The wrapper-stripping rule (``**Title**`` / ``# Title`` /
``"Title"``) is expressed via :class:`SessionTitle` — the model
owns the ``@model_validator`` that populates ``cleaned`` at
construction, so this class stays a small orchestrator.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from agno.db.base import SessionType

from igni_core.core.session.persistence.data_service import SessionDataService
from igni_core.core.session.persistence.db_protocol import AgnoSessionDb
from igni_core.core.session.persistence.title_asker import TitleAsker
from igni_core.core.session.schemas import PersistResult, SessionTitle

logger = logging.getLogger(__name__)


class SessionNamer:
    """Coordinator for the session name orbit."""

    # A title is made from the first message, and the second when the
    # first is too short to say what the session is about.
    _OPENING_RUNS = 2

    def __init__(
        self,
        db: AgnoSessionDb | None,
        session_id: str,
        data_service: SessionDataService,
    ) -> None:
        self._db = db
        self._session_id = session_id
        self._data = data_service
        # One name write at a time. The auto-title holds it to look and
        # write as one step, so a name given while the model was asked is
        # seen there and kept, and one given while the title is written
        # lands after it.
        self._writing = asyncio.Lock()
        # Names given before their chat had a row, by chat id, until the
        # first run that ends writes them.
        self._held: dict[str, str] = {}

    def rebind(self, new_session_id: str) -> None:
        """Retarget the coordinator at a new session id after a
        ``rotate_id`` / ``fork`` — mirrors the identity swap that
        also updates :attr:`SessionDataService.session_id`.
        """
        self._session_id = new_session_id

    async def auto_name(self, model: Any, *, model_busy: bool = False, session_id: str = "") -> str:
        """Title a session that has none, from its first message(s).

        Returns the title, or ``""`` when the session has nothing to
        title yet; the name it has when it has one, given before or
        while the model was asked. The model is asked through
        :class:`TitleAsker` — async, bounded, with the opening only —
        and when it is busy with the person's work (``model_busy``) it
        is not asked at all: the title is the opening's first words, so
        naming never queues behind a run on the only GPU slot.

        ``session_id`` is the chat to title, fixed by the caller when its
        run ended; empty is the chat the namer is on now. The id is held
        from here on: ``/clear`` while the model is asked rebinds the
        namer to the new chat, and the title is still this one's.
        """
        target = session_id or self._session_id
        # Fast path: if the session already has a name, return the
        # cleaned form without asking the model. Pre-cleanup DB
        # rows surface clean this way too — :meth:`_name_of`
        # routes through :class:`SessionTitle` on every read.
        existing = await self._name_of(target)
        if existing:
            return existing
        title = ""
        if target not in self._held:
            opening = TitleAsker.opening(await self._opening_messages(target))
            if not opening:
                return ""
            if model_busy:
                title = TitleAsker.fallback(opening)
            else:
                title = await TitleAsker(model).ask(opening)
        async with self._writing:
            # The model took seconds; a name given in them is the person's.
            given = await self._name_of(target)
            if given:
                return given
            # So is one given before the chat had a row to hold it.
            name = self._held.get(target) or title
            if not name:
                return ""
            # The row is there: its runs made the opening. Renaming it
            # is the whole write, and a row deleted meanwhile stays gone.
            written = await self._rename_row(target, name)
            if not written.ok or not await self._name_of(target):
                return ""
            self._held.pop(target, None)
        return name

    async def _opening_messages(self, session_id: str) -> list[str]:
        """What the person sent in the session's first runs."""
        if self._db is None:
            return []
        try:
            session = await self._db.get_session(
                session_id=session_id,
                session_type=SessionType.AGENT,
                deserialize=True,
            )
        except Exception as exc:
            logger.debug("Failed to read the session to title it: %s", exc)
            return []
        texts: list[str] = []
        for run in (getattr(session, "runs", None) or [])[: self._OPENING_RUNS]:
            content = getattr(getattr(run, "input", None), "input_content", None)
            if isinstance(content, str) and content.strip():
                texts.append(content)
        return texts

    async def rename(self, new_name: str) -> PersistResult:
        """Manually rename the current session.

        Returns a :class:`PersistResult` envelope. Legacy callers
        that don't check the return value keep working — the
        historic "log-and-swallow" semantic is preserved (no
        exception escapes). Waits for an auto-title being written,
        then writes over it.

        A chat with no row yet keeps the name until its first run ends
        (:meth:`held_name`): the write updated nothing, and the run's end
        writes it instead of a title.
        """
        session_id = self._session_id
        async with self._writing:
            result = await self._rename_row(session_id, new_name)
            if not result.ok or self._db is None:
                return result
            if await self._name_of(session_id):
                self._held.pop(session_id, None)
            else:
                self._held[session_id] = new_name
            return result

    def held_name(self) -> str:
        """The name given to the current chat before it had a row; ``""`` when none waits."""
        return self._held.get(self._session_id, "")

    async def _rename_row(self, session_id: str, new_name: str) -> PersistResult:
        """Write ``new_name`` on ``session_id``'s row; nothing when it has none."""
        if self._db is None:
            return PersistResult(ok=True)
        try:
            await self._db.rename_session(
                session_id=session_id,
                session_type=SessionType.AGENT,
                session_name=new_name,
            )
        except Exception as exc:
            logger.debug("Failed to rename session: %s", exc)
            return PersistResult(ok=False, error=str(exc))
        return PersistResult(ok=True)

    async def title(self, name: str) -> PersistResult:
        """Name the session, whether or not it has a row yet.

        :meth:`rename` updates a row, and a session has none until its
        first run completes. A chat opened for a service's thread
        (``docs/CLOUD.md`` §6.1) is titled before anything has run in it,
        so this writes the name into the row, creating it if it is not
        there — the run that comes fills the rest in.
        """
        session_id = self._session_id
        async with self._writing:
            # The latest name given wins, a held one included.
            self._held.pop(session_id, None)
            renamed = await self._rename_row(session_id, name)
            if not renamed.ok or await self._name_of(session_id):
                return renamed
            return await self._data.write_key("session_name", name)

    async def get_name(self, session_id: str = "") -> str:
        """Get the current session's name from the database.

        Routes the persisted value through :class:`SessionTitle`
        so pre-cleanup DB rows (persisted before :meth:`auto_name`
        learned to sanitise) surface clean too — the belt-and-
        braces guarantee that used to live inline in the god
        class now lives on the model that defines the shape.
        ``session_id`` names another chat's; empty is the current one.
        """
        return await self._name_of(session_id or self._session_id)

    async def _name_of(self, session_id: str) -> str:
        """``session_id``'s name, clean; ``""`` when it has none."""
        return SessionTitle.clean(await self._get_name_raw(session_id))

    async def _get_name_raw(self, session_id: str = "") -> str:
        """Read the persisted session name verbatim (no cleanup).

        Split out of :meth:`get_name` so :meth:`auto_name` can
        compare the freshly-written raw string against the cleaned
        form and re-persist only when the two differ. Empty
        ``session_id`` is the chat the namer is on.
        """
        if self._db is None:
            return ""
        try:
            # The row alone: the name is on it, and the runs are the whole chat.
            session = await self._db.get_session(
                session_id=session_id or self._session_id,
                session_type=SessionType.AGENT,
                deserialize=True,
                runs_limit=0,
            )
        except Exception as exc:
            logger.debug("Failed to get session name: %s", exc)
            return ""
        if session and session.session_data:
            return session.session_data.get("session_name", "") or ""
        return ""
