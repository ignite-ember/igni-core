"""File index — cached project file listing with fuzzy matching."""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path
from typing import NamedTuple

# Directories to skip when git is not available
_IGNORE_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".env",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".eggs",
    "*.egg-info",
}

#: How many folders inside one empty folder git reported are listed.
_EMPTY_TREE_LIMIT = 200

#: A folder changed this close to the listing is looked at again next time.
_COARSE_CLOCK_NS = 1_000_000_000

#: The stamp of a folder that is gone.
_GONE = -1


class _Listing(NamedTuple):
    """The project's files and the folders nothing listed lives in."""

    files: list[str]
    empty_dirs: list[str]


def _ignored(name: str) -> bool:
    return name in _IGNORE_DIRS or name.endswith(".egg-info")


def _run_git(project_dir: Path, *args: str) -> str | None:
    """``git``'s output, or ``None`` when it cannot run or fails."""
    try:
        result = subprocess.run(  # noqa: S603 — git with an argv list, no shell
            ["git", *args],  # noqa: S607 — git from PATH, as the user runs it
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    return result.stdout if result.returncode == 0 else None


def _git_ls_files(project_dir: Path) -> list[str]:
    """Run git ls-files and return relative paths."""
    out = _run_git(project_dir, "ls-files", "--cached", "--others", "--exclude-standard")
    if out and out.strip():
        return sorted(out.strip().splitlines())
    return []


def _git_deleted(project_dir: Path) -> set[str]:
    """Tracked files that are gone from disk."""
    out = _run_git(project_dir, "ls-files", "--deleted")
    return set(out.splitlines()) if out else set()


def _ancestors(files: list[str]) -> set[str]:
    """Every folder on the way to the listed files, the project root as ``""``."""
    dirs = {""}
    for path in files:
        cut = path.rfind("/")
        while cut > 0:
            parent = path[:cut]
            if parent in dirs:
                break
            dirs.add(parent)
            cut = path.rfind("/", 0, cut)
    return dirs


def _subfolders(project_dir: Path, top: str) -> list[str]:
    """``top`` and the folders inside it, up to :data:`_EMPTY_TREE_LIMIT`."""
    found = [top]
    for root, dirnames, _ in os.walk(project_dir / top):
        dirnames[:] = sorted(d for d in dirnames if not _ignored(d))
        rel = Path(root).relative_to(project_dir).as_posix()
        for name in dirnames:
            if len(found) >= _EMPTY_TREE_LIMIT:
                return found
            found.append(f"{rel}/{name}")
    return found


def _git_empty_dirs(project_dir: Path, files: list[str]) -> list[str]:
    """Folders git does not ignore that hold no listed file."""
    out = _run_git(project_dir, "ls-files", "--others", "--exclude-standard", "--directory")
    if not out:
        return []
    shown = _ancestors(files)
    empty: list[str] = []
    for entry in out.splitlines():
        if not entry.endswith("/"):
            continue
        top = entry.rstrip("/")
        if top in shown or _ignored(top.rsplit("/", 1)[-1]):
            continue
        empty.extend(_subfolders(project_dir, top))
    return sorted(empty)


def _walk(project_dir: Path) -> _Listing:
    """Walk the tree, skipping common non-project dirs."""
    files: list[str] = []
    dirs: list[str] = []
    for root, dirnames, filenames in os.walk(project_dir):
        dirnames[:] = [d for d in dirnames if not _ignored(d)]
        rel = Path(root).relative_to(project_dir).as_posix()
        prefix = "" if rel == "." else f"{rel}/"
        if prefix:
            dirs.append(rel)
        for name in filenames:
            if not _ignored(name) and os.path.isfile(os.path.join(root, name)):
                files.append(prefix + name)
    shown = _ancestors(files)
    return _Listing(sorted(files), sorted(d for d in dirs if d not in shown))


def _fallback_list(project_dir: Path) -> list[str]:
    """Walk the directory tree, skipping common non-project dirs."""
    return _walk(project_dir).files


def _list(project_dir: Path) -> _Listing:
    """The project as git sees it, or as a walk does when git lists nothing."""
    files = _git_ls_files(project_dir)
    if not files:
        return _walk(project_dir)
    deleted = _git_deleted(project_dir)
    if not deleted:
        return _Listing(files, _git_empty_dirs(project_dir, files))
    files = [path for path in files if path not in deleted]
    shown = _ancestors(files)
    emptied = {d for d in _ancestors(sorted(deleted)) - shown if (project_dir / d).is_dir()}
    return _Listing(files, sorted(emptied.union(_git_empty_dirs(project_dir, files))))


def _stamp(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return _GONE


def _score_match(query: str, path: str) -> int | None:
    """Score a fuzzy subsequence match. Returns None if no match.

    Higher score = better match. Rewards:
    - Contiguous character runs
    - Matches at path-segment boundaries (after / or .)
    - Matches at the start of the filename
    """
    query_lower = query.lower()
    path_lower = path.lower()

    # Quick check: all query chars must exist in path
    qi = 0
    for ch in path_lower:
        if qi < len(query_lower) and ch == query_lower[qi]:
            qi += 1
    if qi < len(query_lower):
        return None

    # Score the match
    score = 0
    qi = 0
    prev_matched = False
    for pi, ch in enumerate(path_lower):
        if qi >= len(query_lower):
            break
        if ch == query_lower[qi]:
            qi += 1
            # Contiguous bonus
            if prev_matched:
                score += 5
            else:
                score += 1
            # Boundary bonus: start of path, after / or ., after _/-
            if pi == 0 or path_lower[pi - 1] in "/._-":
                score += 3
            prev_matched = True
        else:
            prev_matched = False

    # Bonus for shorter paths (less noise)
    score -= len(path) // 10

    # Bonus for matching the filename portion
    filename = path.rsplit("/", 1)[-1].lower()
    if query_lower in filename:
        score += 10

    return score


class FileIndex:
    """Cached project file listing with fuzzy matching.

    Every folder the listing shows is stamped with its mtime, which moves
    when an entry in it is added, removed or renamed: :meth:`stale_sync`
    compares the stamps, so noticing a change costs a ``stat`` per folder.
    """

    def __init__(self, project_dir: Path | None = None) -> None:
        self._project_dir = project_dir or Path.cwd()
        self._files: list[str] = []
        self._empty_dirs: list[str] = []
        self._stamps: dict[str, int] = {}
        self._recheck = False
        self._loaded = False

    async def ensure_loaded(self) -> None:
        """Load the file list (in a thread)."""
        if self._loaded:
            return
        await asyncio.to_thread(self.refresh_sync)

    def refresh_sync(self) -> bool:
        """List the project again; whether the listing changed."""
        started = time.time_ns()
        listing = _list(self._project_dir)
        stamps = {
            rel: _stamp(self._project_dir / rel)
            for rel in _ancestors(listing.files) | set(listing.empty_dirs)
        }
        # A folder that moved during the listing may have moved after git read it.
        self._recheck = any(
            stamp >= started - _COARSE_CLOCK_NS and self._stamps.get(rel) != stamp
            for rel, stamp in stamps.items()
        )
        changed = listing.files != self._files or listing.empty_dirs != self._empty_dirs
        self._files = listing.files
        self._empty_dirs = listing.empty_dirs
        self._stamps = stamps
        self._loaded = True
        return changed

    def stale_sync(self) -> bool:
        """Whether a folder the listing shows has changed since it was made."""
        return self._recheck or any(
            _stamp(self._project_dir / rel) != stamp for rel, stamp in self._stamps.items()
        )

    def refresh_if_stale_sync(self) -> bool:
        """List the project again if a folder changed; whether the listing did."""
        if not self._loaded or not self.stale_sync():
            return False
        return self.refresh_sync()

    async def refresh_if_stale(self) -> bool:
        """:meth:`refresh_if_stale_sync`, in a thread."""
        return await asyncio.to_thread(self.refresh_if_stale_sync)

    @property
    def empty_dirs(self) -> list[str]:
        """Folders with no listed file in them, project-relative."""
        return self._empty_dirs

    def match(self, query: str, limit: int = 100) -> list[str]:
        """Return files matching query via fuzzy subsequence match."""
        matches, _ = self.match_with_total(query, limit=limit)
        return matches

    def match_with_total(self, query: str, limit: int = 100) -> tuple[list[str], int]:
        """Same as :meth:`match`, but also returns how many matches
        existed before truncation. The FE uses ``total`` to tell the
        user when the visible list is a slice of a larger result and
        they should type more to narrow it down.
        """
        limit = max(limit, 0)
        if not self._files:
            return [], 0
        if not query:
            return self._files[:limit], len(self._files)
        scored: list[tuple[int, str]] = []
        for path in self._files:
            s = _score_match(query, path)
            if s is not None:
                scored.append((s, path))
        scored.sort(key=lambda x: -x[0])
        return [p for _, p in scored[:limit]], len(scored)

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def file_count(self) -> int:
        return len(self._files)
