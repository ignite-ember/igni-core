"""Where igni's state lives: files on the desktop, one database in the cloud.

The one place that turns configuration into a :class:`Database`:

* ``storage.database_url`` unset (the desktop) — a project's state is
  its ``state.db`` under ``<data_dir>/projects/<id>/``, and what is not
  any one project's (which folder a session is in, window state, local
  notifications) is the global ``<data_dir>/igni.db``. Unchanged paths,
  the empty scope.
* ``storage.database_url`` set (``IGNI_DATABASE_URL``; PostgreSQL in the
  cloud) — every project and the global state are the same database,
  told apart by the scope columns: the signed-in producer and org from
  :data:`~igni_core.core.db.scope.tenancy`, the project from the
  session's folder.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import ValidationError

from igni_core.core.config.settings import Settings
from igni_core.core.data_paths import global_db_path, state_db_path
from igni_core.core.db.content import ContentSealing
from igni_core.core.db.database import Database
from igni_core.core.db.providers import SharedStorages
from igni_core.core.db.scope import StorageScope, tenancy
from igni_core.core.db.urls import DatabaseUrl, Dialect
from igni_core.core.layer import layers
from igni_core.core.paths import DEFAULT_DATA_DIR


class StorageLocator:
    """Turns ``storage.database_url`` and ``storage.data_dir`` into databases."""

    def __init__(self, *, database_url: str | None, data_dir: str | Path) -> None:
        if not database_url and layers.current().requires_database():
            raise RuntimeError(
                f"the {layers.current().name} layer keeps igni's state in a database: "
                "set IGNI_DATABASE_URL"
            )
        self._database_url = DatabaseUrl.parse(database_url) if database_url else None
        self._data_dir = data_dir

    @classmethod
    def from_settings(cls, settings: Settings) -> StorageLocator:
        return cls(
            database_url=settings.storage.database_url,
            data_dir=settings.storage.data_dir,
        )

    @classmethod
    def current(cls) -> StorageLocator:
        """From this process's settings, for a store built without any.

        A configuration that does not load falls back to the defaults —
        the data directory igni would use anyway, and the database URL
        straight from the environment, which is where a deployment puts it.
        """
        try:
            return cls.from_settings(Settings())
        except (ImportError, FileNotFoundError, ValidationError):
            return cls(database_url=None, data_dir=DEFAULT_DATA_DIR)

    @property
    def shared(self) -> bool:
        """Several producers' rows in one database — the cloud."""
        return self._database_url is not None

    def project_url(self, project_dir: str | Path) -> DatabaseUrl:
        if self._database_url is not None:
            return self._database_url
        return DatabaseUrl.for_file(state_db_path(project_dir, data_dir=self._data_dir))

    def global_url(self) -> DatabaseUrl:
        if self._database_url is not None:
            return self._database_url
        return DatabaseUrl.for_file(global_db_path(self._data_dir))

    def scope(self, project_dir: str | Path | None = None) -> StorageScope:
        """Whose rows: nobody's in particular on the desktop, the
        signed-in producer's (in ``project_dir``) where they are shared.

        Where they are shared, the layer seals their content first
        (:class:`ContentSealing`): a layer that must and cannot raises
        here, before anything is read or written."""
        scope = tenancy.scope(shared=self.shared).for_project(project_dir)
        if self.shared:
            ContentSealing.ensure()
        return scope

    def project_database(self, project_dir: str | Path | None = None) -> Database:
        """The database a project's state is in, scoped to the project."""
        project = project_dir if project_dir is not None else Path.cwd()
        scope = self.scope(project)
        return Database(self._served(self.project_url(project)), scope=scope)

    def global_database(self) -> Database:
        """The database for what belongs to no one project."""
        scope = self.scope().without_project()
        return Database(self._served(self.global_url()), scope=scope)

    @staticmethod
    def _served(url: DatabaseUrl) -> DatabaseUrl:
        """``url``, once an installed package is known to store igni's state there.

        Opening a PostgreSQL database without igni-cloud reached the
        engine first, which died on the missing driver with a bare
        ``ModuleNotFoundError: psycopg``; the refusal that says what to
        install (:class:`StorageUnavailable`) is raised here instead.
        """
        if url.dialect is not Dialect.SQLITE:
            SharedStorages.for_url(url)
        return url

    @classmethod
    def database_for(
        cls,
        db_path: str | Path | None,
        project_dir: str | Path | None,
    ) -> Database:
        """For a store's ``(db_path, project_dir)`` constructor pair.

        An explicit ``db_path`` is a file a caller (a test, usually)
        chose, and is the desktop's; otherwise the project's database
        from the current settings.
        """
        if db_path is not None:
            return Database(db_path)
        return cls.current().project_database(project_dir)


__all__ = ["StorageLocator"]
