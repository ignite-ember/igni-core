"""File-completion (``@``-mention picker) service.

Extracted from :mod:`igni_core.backend.rpc_router` — the RPC router
used to carry a lazily-built ``FileIndex`` as its only real state
beyond the four injected refs (backend/transport/login/push). Moving
the cache onto its own service class clarifies both classes: the
router becomes stateless composition, this class owns the index
lifecycle.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from igni_core.backend.project_files_watcher import ProjectFilesWatcher
from igni_core.backend.schemas_rpc import FileCompletion
from igni_core.core.utils.file_index import FileIndex


class FileCompletionService:
    """Warm-cache wrapper around :class:`FileIndex`.

    ``FileIndex`` is expensive to build (walks the project tree). The
    RPC handler pins a single service instance for the process
    lifetime so repeated ``complete_files`` calls hit the warm index.
    Once built, a :class:`ProjectFilesWatcher` keeps it current and calls
    ``on_change`` whenever the list moves.
    """

    def __init__(
        self,
        project_dir: Path,
        *,
        on_change: Callable[[], None] | None = None,
        watched: Callable[[], bool] | None = None,
    ) -> None:
        self._project_dir = project_dir
        self._file_index: FileIndex | None = None
        self._on_change = on_change
        self._watched = watched
        self._watcher: ProjectFilesWatcher | None = None

    async def complete(self, query: str, limit: int) -> FileCompletion:
        if self._file_index is None:
            self._file_index = FileIndex(self._project_dir)
        if self._file_index.is_loaded:
            await self._file_index.refresh_if_stale()
        else:
            await self._file_index.ensure_loaded()
        self._watch(self._file_index)
        matches, total = self._file_index.match_with_total(query, limit=limit)
        directories = [] if query else self._file_index.empty_dirs[: max(limit, 0)]
        return FileCompletion(matches=matches, total=total, directories=directories)

    def _watch(self, index: FileIndex) -> None:
        if self._on_change is None or self._watched is None:
            return
        if self._watcher is None:
            self._watcher = ProjectFilesWatcher(
                index=index, on_change=self._on_change, watched=self._watched
            )
        self._watcher.start()

    async def close(self) -> None:
        """Stop keeping the index current."""
        if self._watcher is not None:
            await self._watcher.stop()
