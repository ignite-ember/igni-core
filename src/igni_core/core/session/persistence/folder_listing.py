"""The chats of the other folders a backend's sessions were opened in.

Each folder keeps its chats in its own store, so a session's own
listing only ever sees its folder. The sidebar lists every folder, so
the session list adds the chats of every other folder the global
session → folder registry knows, read from that folder's own store.
"""

from __future__ import annotations

import logging
from pathlib import Path

from agno.db.base import AsyncBaseDb

from igni_core.core.config.settings import Settings
from igni_core.core.db.locator import StorageLocator
from igni_core.core.memory.manager import StorageManager
from igni_core.core.session.persistence.listing import SessionListing
from igni_core.core.session.schemas import SessionListRow
from igni_core.core.session.session_directories import SessionDirectoryStore

logger = logging.getLogger(__name__)


class OtherFolderListing:
    """Lists the chats kept in every recorded folder but the one asked from."""

    def __init__(self, settings: Settings, directories: SessionDirectoryStore) -> None:
        self._settings = settings
        self._directories = directories
        self._locator = StorageLocator.from_settings(settings)
        self._dbs: list[tuple[str, AsyncBaseDb]] = []

    async def list_sessions(self, own_folder: str | Path) -> list[SessionListRow]:
        """The chats of every other folder that still exists, folder by folder."""
        own = Path(own_folder).resolve()
        rows: list[SessionListRow] = []
        for folder in self._directories.folders():
            path = Path(folder)
            if not path.is_dir() or path.resolve() == own or not self._has_store(path):
                continue
            try:
                listed = await SessionListing(self._db_for(folder)).list_sessions(limit=None)
            except Exception as exc:
                logger.debug("session list: could not read the chats of %s: %s", folder, exc)
                continue
            if listed.ok:
                rows.extend(listed.value)
        return rows

    def _has_store(self, folder: Path) -> bool:
        """A folder's store is read, never made: a folder without one has no chats."""
        if self._locator.shared:
            return True
        file = self._locator.project_url(folder).file
        return file is not None and file.exists()

    def _db_for(self, folder: str) -> AsyncBaseDb:
        """The folder's store, opened once per backend."""
        for known, db in self._dbs:
            if known == folder:
                return db
        db = StorageManager.build_db(self._settings, project_dir=folder)
        self._dbs.append((folder, db))
        return db


__all__ = ["OtherFolderListing"]
