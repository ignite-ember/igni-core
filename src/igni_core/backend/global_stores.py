"""The stores in the global database, built when first asked for.

Not when a session's controllers are wired: the settings a test hands in
need not name a real database, and a store nobody asks of never needs one.
"""

from __future__ import annotations

from functools import cached_property

from igni_core.core.config.settings import Settings
from igni_core.core.db.locator import StorageLocator
from igni_core.core.session.persistence.folder_listing import OtherFolderListing
from igni_core.core.session.schemas import SessionListRow, SessionReadRow
from igni_core.core.session.session_directories import SessionDirectoryStore
from igni_core.core.session.session_reads import SessionReadStore


class GlobalStores:
    """The global database's stores, each built from the settings on first use."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @cached_property
    def _locator(self) -> StorageLocator:
        return StorageLocator.from_settings(self._settings)

    @cached_property
    def session_directories(self) -> SessionDirectoryStore:
        return SessionDirectoryStore.from_locator(self._locator)

    @cached_property
    def session_reads(self) -> SessionReadStore:
        return SessionReadStore.from_locator(self._locator)

    @cached_property
    def other_folders(self) -> OtherFolderListing:
        return OtherFolderListing(self._settings, self.session_directories)

    def directory_of(self, session_id: str) -> str | None:
        """The project folder ``session_id`` is bound to, or ``None``."""
        return self.session_directories.get_dir(session_id)

    def session_marks(self) -> list[SessionReadRow]:
        """Each chat's read mark and when its last message was."""
        return self.session_reads.rows()

    async def other_folder_sessions(self, own_folder: str) -> list[SessionListRow]:
        """The chats of every recorded folder but ``own_folder``."""
        return await self.other_folders.list_sessions(own_folder)


__all__ = ["GlobalStores"]
