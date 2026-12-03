"""Prove the CI test shards ran the whole suite exactly once, and merge their file durations.

    python tools/check_shards.py REPORT... [--durations-out PATH]

Each REPORT is a ``--shard-report`` file. Exits non-zero unless every shard
collected the same selection, and every test in it was kept by exactly one
shard.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path


def main() -> int:
    """Compare the union of the shards with the selection they all collected."""
    parser = argparse.ArgumentParser()
    parser.add_argument("reports", nargs="+")
    parser.add_argument("--durations-out")
    args = parser.parse_args()

    collected: set[tuple[str, ...]] = set()
    seen: Counter[str] = Counter()
    durations: dict[str, float] = {}
    for path in args.reports:
        report = json.loads(Path(path).read_text())
        collected.add(tuple(report["collected"]))
        seen.update(report["nodeids"])
        durations.update(report["durations"])
        print(f"shard {report['shard']}: {len(report['nodeids'])} tests, {report['wall_seconds']}s")

    if len(collected) != 1:
        print(f"the shards collected {len(collected)} different selections", file=sys.stderr)
        return 1
    full = set(next(iter(collected)))
    twice = sorted(n for n, c in seen.items() if c > 1)
    missing = sorted(full - seen.keys())
    extra = sorted(seen.keys() - full)
    print(f"collected: {len(full)} tests; the shards together kept {sum(seen.values())}")
    for label, ids in (
        ("in more than one shard", twice),
        ("in no shard", missing),
        ("not in the collection", extra),
    ):
        if ids:
            print(f"{len(ids)} tests {label}, e.g. {ids[:5]}", file=sys.stderr)
    if args.durations_out:
        Path(args.durations_out).write_text(
            json.dumps(dict(sorted(durations.items())), indent=1) + "\n"
        )
    return 1 if twice or missing or extra or not full else 0


if __name__ == "__main__":
    sys.exit(main())
