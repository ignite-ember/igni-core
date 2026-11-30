"""Programmatic alembic upgrade — owned by a :class:`Migrator` instance.

Why programmatic vs. shell-out: callers (tests, the BE process) need a
synchronous "ensure schema is current" hook. Shelling out to ``alembic
upgrade head`` would couple us to a working CWD and the alembic CLI on
PATH; the Python API works from anywhere our package is importable.

State + behaviour live together on :class:`Migrator`:

* ``self._lock`` guards the per-database idempotency cache so concurrent
  ``Database(...)`` constructions on the same database don't race two
  ``alembic upgrade head`` runs.
* ``self._upgraded`` short-circuits repeat upgrades of the same
  database within a single process.
* ``self._package_root`` (defaulting to ``Path(__file__).resolve().parents[2]``
  → the ``igni_core`` package directory) is where ``alembic.ini`` and
  ``migrations/`` are looked up. Tests can point a fresh ``Migrator`` at
  a fixture directory to assert the botched-install error path without
  monkeypatching module globals.

Production callers use the module-level ``migrator`` singleton exposed
below (and the thin :func:`upgrade_to_head` shim that delegates to it,
so ``database.py`` needs no edit). Per-instance ``Migrator()``
construction is for TEST ISOLATION ONLY — mixing a fresh ``Migrator``
with the singleton on the same DB path would run ``alembic upgrade
head`` twice (benign, since alembic no-ops on an already-upgraded DB,
but wasted work).

Tests that construct ``Migrator(package_root=tmp_path)`` must physically
place an ``alembic.ini`` + ``migrations/`` tree under that root —
alembic's :class:`Config` reads the ini from disk, so pointing at a
directory that lacks these files trips the same :class:`FileNotFoundError`
that a botched install would raise in production.
"""

from __future__ import annotations

import threading
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.util import CommandError

from igni_core.core.db.engine_registry import DatabaseTarget, SqliteConnectionSetup
from igni_core.core.db.urls import DatabaseUrl


class SchemaTooNew(RuntimeError):
    """The database was written by a newer igni than this one."""


class Migrator:
    """Coordinator for ``alembic upgrade head`` runs against igni's databases.

    Owns the per-path idempotency cache, the lock guarding it, and the
    on-disk locations of the packaged ``alembic.ini`` + ``migrations/``
    tree. See the module docstring for the "singleton in production,
    fresh instance in tests" caveat.
    """

    def __init__(self, package_root: Path | None = None) -> None:
        # ``alembic.ini`` and ``migrations/`` live inside the
        # ``igni_core`` package (``src/igni_core/alembic.ini``,
        # ``src/igni_core/migrations/``) so non-source-tree installs
        # (Homebrew, pipx, system pip) ship them as package data.
        # ``parents[2]`` walks ``db/migrations.py → db → core → igni_core``.
        self._package_root: Path = (
            package_root if package_root is not None else Path(__file__).resolve().parents[2]
        )
        self._lock = threading.Lock()
        self._upgraded: set[str] = set()

    def _locate_alembic_ini(self) -> Path:
        """Locate ``alembic.ini`` inside the package; validate ``migrations/``.

        Both files ship as package data; the in-package layout is the
        only supported one. Raises if either is missing so a botched
        install fails loudly instead of silently re-running migrations
        against a half-set-up DB.

        Lazy (called from :meth:`upgrade_to_head`) so a botched install
        only blows up when a caller actually needs to run a migration.
        """
        alembic_ini = self._package_root / "alembic.ini"
        migrations_dir = self._package_root / "migrations"
        if alembic_ini.exists() and migrations_dir.is_dir():
            return alembic_ini
        raise FileNotFoundError(
            f"alembic.ini and migrations/ missing from package at {self._package_root}. "
            "This usually means the wheel was built without package-data — "
            "reinstall via `pip install --force-reinstall igni-core` or "
            "`brew reinstall igni-core`."
        )

    def upgrade_to_head(self, target: DatabaseTarget) -> None:
        """Run alembic ``upgrade head`` against ``target`` — a SQLite
        file or a database URL.

        Idempotent and cached per database so multiple constructions in
        the same process don't re-run migrations.
        """
        url = DatabaseUrl.of(target)
        url.prepare()
        with self._lock:
            if url.url in self._upgraded:
                return

            ini_path = self._locate_alembic_ini()
            cfg = Config(str(ini_path))
            # ``%`` is interpolation syntax to configparser; a password
            # may contain one.
            cfg.set_main_option("sqlalchemy.url", url.sync.replace("%", "%%"))
            # In-process upgrade: keep our logging. ``env.py`` reads this and
            # skips ``fileConfig``, which would otherwise replace the root
            # handlers on every single startup.
            cfg.attributes["configure_logging"] = False
            try:
                command.upgrade(cfg, "head")
                if url.is_sqlite and url.file is not None:
                    # The file alembic just made starts in the
                    # rollback-journal mode, where a writer locks every
                    # reader out. It is put in WAL mode here, while
                    # nothing else holds it.
                    SqliteConnectionSetup.in_wal_mode(url.file)
            except CommandError as failure:
                if "Can't locate revision" not in str(failure):
                    raise
                # The database's revision is not one of this igni's: a newer
                # igni migrated it. Say so rather than alembic's own wording.
                from igni_core.core.db.schema import SchemaRevision

                raise SchemaTooNew(
                    f"{url.redacted} was written by a newer igni (schema revision "
                    f"{SchemaRevision.of(url)}): upgrade igni to open it"
                ) from failure
            self._upgraded.add(url.url)


# Module-level singleton — production-wide shared cache. Tests and
# callers that need isolation should construct their own ``Migrator()``
# instead of touching this one.
migrator = Migrator()


def upgrade_to_head(target: DatabaseTarget) -> None:
    """Module-level shim delegating to the singleton :data:`migrator`.

    Kept as a ``def`` (not a bound-method assignment) so tests can
    replace ``migrator`` and the shim still routes through the current
    singleton.
    """
    migrator.upgrade_to_head(target)
