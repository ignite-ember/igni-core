"""Split the collected suite into N shards by test file, for CI's parallel test jobs.

``-p tools.pytest_shard --shard K/N`` keeps the tests of the files assigned
to shard K and deselects the rest. Files are packed longest-first onto the
least-loaded shard, weighed by ``tools/test_durations.json`` (seconds per
file, from CI) or, for a file it does not list, by its test count times the
mean seconds per test. The split depends only on the collected node ids and
that file, so every shard computes the same assignment.

``--shard-report PATH`` writes the whole selection every shard saw, the
shard's own node ids and the seconds each file took, so CI can prove the
shards saw the same suite and together ran it once, and refresh the
durations file.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from pathlib import Path

import pytest

DURATIONS = Path(__file__).with_name("test_durations.json")
FALLBACK_SECONDS_PER_TEST = 0.07


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register the shard options."""
    group = parser.getgroup("shard")
    group.addoption("--shard", default=None, help="run shard K of N, written K/N (1-based)")
    group.addoption(
        "--shard-report", default=None, help="write the shard's node ids and file durations here"
    )


def _parse(spec: str) -> tuple[int, int]:
    """Read ``K/N`` into (K, N)."""
    k, _, n = spec.partition("/")
    index, total = int(k), int(n)
    if not 1 <= index <= total:
        raise pytest.UsageError(f"--shard {spec}: K must be between 1 and N")
    return index, total


def _file_of(nodeid: str) -> str:
    """The test file a node id belongs to."""
    return nodeid.split("::", 1)[0]


def assign(counts: dict[str, int], total: int, durations: dict[str, float]) -> dict[str, int]:
    """Map each file to a 1-based shard, packing the heaviest files first."""
    known = [durations[f] / counts[f] for f in counts if f in durations and counts[f]]
    per_test = sum(known) / len(known) if known else FALLBACK_SECONDS_PER_TEST
    weight = {f: durations.get(f, counts[f] * per_test) for f in counts}
    loads = [0.0] * total
    shard_of: dict[str, int] = {}
    for f in sorted(counts, key=lambda f: (-weight[f], f)):
        target = min(range(total), key=lambda i: (loads[i], i))
        loads[target] += weight[f]
        shard_of[f] = target + 1
    return shard_of


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep only this shard's files, after the marker selection has run."""
    spec = config.getoption("--shard")
    if not spec:
        return
    index, total = _parse(spec)
    counts: dict[str, int] = defaultdict(int)
    for item in items:
        counts[_file_of(item.nodeid)] += 1
    durations = json.loads(DURATIONS.read_text()) if DURATIONS.exists() else {}
    shard_of = assign(dict(counts), total, durations)
    kept = [i for i in items if shard_of[_file_of(i.nodeid)] == index]
    dropped = [i for i in items if shard_of[_file_of(i.nodeid)] != index]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    _COLLECTED[:] = [i.nodeid for i in items]
    items[:] = kept
    _SELECTED[:] = [i.nodeid for i in kept]


#: This process's selected node ids and seconds per file (one session per process).
_SELECTED: list[str] = []
_COLLECTED: list[str] = []
_SECONDS: dict[str, float] = defaultdict(float)
_STARTED = time.monotonic()


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Add each phase's time to its file."""
    _SECONDS[_file_of(report.nodeid)] += report.duration


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Write the shard report, when one was asked for."""
    path = session.config.getoption("--shard-report")
    if not path:
        return
    report = {
        "shard": session.config.getoption("--shard"),
        "wall_seconds": round(time.monotonic() - _STARTED, 1),
        "collected": sorted(_COLLECTED),
        "nodeids": _SELECTED,
        "durations": {f: round(s, 2) for f, s in sorted(_SECONDS.items())},
    }
    Path(path).write_text(json.dumps(report, indent=1) + "\n")
