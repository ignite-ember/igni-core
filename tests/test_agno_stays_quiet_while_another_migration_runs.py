"""Agno stays quiet until the last upgrade in flight has finished.

:class:`igni_core.core.db.agno_schema.AgnoSchema` silences Agno while it
migrates, because Agno narrates each step at INFO on stdout — the stream the
backend's ready line and its protocol travel on. The silence used to belong to
whichever upgrade was running: each saved the level it found and put it back in
its own ``finally``, so an upgrade that finished first gave Agno its voice again
while another was still migrating.

The tests here drive :meth:`AgnoSchema._upgrade` — the function that holds the
silence — on a thread of its own each, with its own database file, and stop
each one inside Agno's own ``MigrationManager.up`` until the test lets it
through. Nothing sleeps: a thread that is not where the test wants it fails the
test rather than waiting on a clock.
"""

from __future__ import annotations

import asyncio
import io
import logging
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from agno.db.migrations.manager import MigrationManager

from igni_core.core.db.agno_schema import AgnoSchema

SESSIONS = "igni_sessions"
MEMORIES = "igni_memories"

#: Long enough that a slow machine is not a failure, short enough that an
#: upgrade stuck where it should not be fails the test instead of hanging it.
PATIENCE = 60.0


class _Doors:
    """A door inside Agno's own ``up``: an upgrade stops there until it is let through.

    Each upgrade has a door of its own, and only the first ``up`` of an upgrade
    stops at it, so the test decides which upgrade finishes while the others are
    still inside their migration.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._arrived: dict[str, threading.Event] = {}
        self._opened: dict[str, threading.Event] = {}
        self._stopped: set[str] = set()

    def _events(self, name: str) -> tuple[threading.Event, threading.Event]:
        with self._lock:
            return (
                self._arrived.setdefault(name, threading.Event()),
                self._opened.setdefault(name, threading.Event()),
            )

    def stop_once(self, name: str) -> None:
        """Hold this upgrade at its door, the first time it reaches one."""
        arrived, opened = self._events(name)
        with self._lock:
            first = name not in self._stopped
            self._stopped.add(name)
        if first:
            arrived.set()
            assert opened.wait(PATIENCE), f"the upgrade on {name} was never let through"

    def wait_until_inside(self, name: str) -> None:
        """Block until the upgrade on ``name`` has reached its door."""
        arrived, _ = self._events(name)
        assert arrived.wait(PATIENCE), f"the upgrade on {name} never reached the migration"

    def open(self, name: str) -> None:
        """Let the upgrade on ``name`` go; a door already open stays open."""
        _, opened = self._events(name)
        opened.set()

    def open_all(self) -> None:
        """Let every upgrade go, so a failing test does not leave a thread waiting."""
        with self._lock:
            names = list(self._opened)
        for name in names:
            self.open(name)


class _Upgrades:
    """Upgrades running on threads of their own, each against its own database file."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._threads: dict[str, threading.Thread] = {}
        self.failures: dict[str, BaseException] = {}

    def start(self, name: str, doors: _Doors, *, path: Path | None = None) -> None:
        """Start an upgrade on a thread of its own, and wait until it is inside the migration."""
        database = path if path is not None else self._directory / f"{name}.db"

        def run() -> None:
            try:
                asyncio.run(AgnoSchema._upgrade(database, SESSIONS, MEMORIES))
            except BaseException as exc:  # noqa: BLE001 — handed to the test
                self.failures[name] = exc

        thread = threading.Thread(target=run, name=name)
        self._threads[name] = thread
        thread.start()
        doors.wait_until_inside(name)

    def finish(self, name: str, doors: _Doors) -> None:
        """Let the upgrade on ``name`` go and wait until it has ended."""
        doors.open(name)
        self._threads[name].join(PATIENCE)
        assert not self._threads[name].is_alive(), f"the upgrade on {name} never ended"

    def finish_all(self, doors: _Doors) -> None:
        """Let every upgrade go and wait until all of them have ended."""
        doors.open_all()
        for name, thread in self._threads.items():
            thread.join(PATIENCE)
            assert not thread.is_alive(), f"the upgrade on {name} never ended"


@pytest.fixture
def doors(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Doors]:
    """Agno's own ``up``, with a door in it for every upgrade."""
    doors = _Doors()
    real_up = MigrationManager.up

    async def stopping_up(self, *args, **kwargs):
        doors.stop_once(threading.current_thread().name)
        return await real_up(self, *args, **kwargs)

    monkeypatch.setattr(MigrationManager, "up", stopping_up)
    try:
        yield doors
    finally:
        doors.open_all()


@pytest.fixture
def agno_stdout() -> Iterator[tuple[logging.Logger, io.StringIO]]:
    """The ``agno`` logger as Agno leaves it: a handler of its own on stdout, no propagation."""
    log = logging.getLogger("agno")
    saved_level, saved_handlers, saved_propagate = log.level, list(log.handlers), log.propagate
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    log.handlers = [handler]
    log.propagate = False
    log.setLevel(logging.INFO)
    try:
        yield log, stream
    finally:
        log.handlers = saved_handlers
        log.propagate = saved_propagate
        log.setLevel(saved_level)


def test_one_upgrade_silences_agno_and_puts_its_level_back(
    tmp_path: Path, doors: _Doors, agno_stdout: tuple[logging.Logger, io.StringIO]
) -> None:
    log, stream = agno_stdout
    upgrades = _Upgrades(tmp_path)
    try:
        upgrades.start("only", doors)
        assert log.level == logging.WARNING
        upgrades.finish("only", doors)
    finally:
        upgrades.finish_all(doors)
    assert upgrades.failures == {}
    assert log.level == logging.INFO
    log.info("afterwards")
    assert "afterwards" in stream.getvalue()


def test_an_upgrade_that_raises_still_puts_agnos_level_back(
    tmp_path: Path, agno_stdout: tuple[logging.Logger, io.StringIO]
) -> None:
    log, _ = agno_stdout
    path = tmp_path / "state.db"
    path.write_bytes(b"this is not a database, and never was one" * 20)
    with pytest.raises(Exception):  # noqa: B017, PT011 — whatever the file makes SQLite say
        asyncio.run(AgnoSchema._upgrade(path, SESSIONS, MEMORIES))
    assert log.level == logging.INFO


@pytest.mark.parametrize("enters_first", ["a", "b"])
def test_the_upgrade_that_entered_first_cannot_give_agno_its_voice_back_while_the_other_runs(
    tmp_path: Path,
    doors: _Doors,
    agno_stdout: tuple[logging.Logger, io.StringIO],
    enters_first: str,
) -> None:
    """The order that leaks, under both namings: the upgrade that saved the level ends first.

    ``enters_first`` is the upgrade that finds ``agno`` at INFO and raises it;
    the other finds it already at WARNING, and restoring that would silence
    nothing. So it is the first one in that must not put INFO back while the
    second is still migrating. (The other order — the second one in ending
    first — cannot leak on its own, and ``test_three_overlapping_upgrades…``
    covers a later upgrade ending while an earlier one is still in.)
    """
    log, stream = agno_stdout
    still_running = "b" if enters_first == "a" else "a"
    upgrades = _Upgrades(tmp_path)
    try:
        upgrades.start(enters_first, doors)
        upgrades.start(still_running, doors)
        upgrades.finish(enters_first, doors)

        # One upgrade has ended and put the level back; the other is still migrating.
        log.info("a step Agno would narrate")
        assert "a step Agno would narrate" not in stream.getvalue()
        assert log.level == logging.WARNING
        log.warning("a warning Agno raises")
        assert "a warning Agno raises" in stream.getvalue()

        upgrades.finish(still_running, doors)
    finally:
        upgrades.finish_all(doors)
    assert upgrades.failures == {}
    assert log.level == logging.INFO


def test_an_upgrade_that_raises_leaves_agno_quiet_for_the_one_still_running(
    tmp_path: Path, doors: _Doors, agno_stdout: tuple[logging.Logger, io.StringIO]
) -> None:
    log, stream = agno_stdout
    broken = tmp_path / "broken.db"
    broken.write_bytes(b"this is not a database, and never was one" * 20)
    upgrades = _Upgrades(tmp_path)
    try:
        upgrades.start("broken", doors, path=broken)
        upgrades.start("fine", doors)
        upgrades.finish("broken", doors)

        # The broken upgrade ended in its ``finally``; the other is still migrating.
        assert isinstance(upgrades.failures.get("broken"), Exception)
        log.info("a step Agno would narrate")
        assert "a step Agno would narrate" not in stream.getvalue()
        assert log.level == logging.WARNING

        upgrades.finish("fine", doors)
    finally:
        upgrades.finish_all(doors)
    assert set(upgrades.failures) == {"broken"}
    assert log.level == logging.INFO


def test_three_overlapping_upgrades_stay_quiet_until_the_last_one_ends(
    tmp_path: Path, doors: _Doors, agno_stdout: tuple[logging.Logger, io.StringIO]
) -> None:
    log, stream = agno_stdout
    upgrades = _Upgrades(tmp_path)
    try:
        for name in ("a", "b", "c"):
            upgrades.start(name, doors)
        for name in ("b", "a"):
            upgrades.finish(name, doors)
            log.info(f"a step Agno would narrate while {name} has ended")
            assert f"while {name} has ended" not in stream.getvalue()
            assert log.level == logging.WARNING
        upgrades.finish("c", doors)
    finally:
        upgrades.finish_all(doors)
    assert upgrades.failures == {}
    assert log.level == logging.INFO
