"""Claude's prompt cache as Anthropic documents it, run over recorded request bodies.

A model of the cache, not the cache: it decides what each request would
read from and write to the cache from the request's own breakpoints, so a
change to where they go can be measured without spending real tokens.
The rules it follows, from Anthropic's prompt-caching guide:

* The prompt renders as ``tools``, then ``system``, then ``messages``; a
  breakpoint caches the prefix up to and including its block.
* An entry is keyed by the exact prefix: any change before a breakpoint
  is a different entry. ``cache_control`` itself is not part of the key.
* A breakpoint reads the longest prefix an earlier request wrote at a
  block at most ``lookback`` blocks back from it (twenty).
* The request reads the longest such hit; it writes everything from there
  to its last breakpoint; the rest after it is read uncached.
* A prefix shorter than the model's minimum is not cached at all.
* An entry lives for its TTL from the request that last wrote or read it.

Tokens are estimated at four characters each: the fractions, not the
counts, are what is compared. Runs of ``tool_use`` and ``tool_result``
blocks are not collapsed into one lookback position, as the Claude API
does; that only makes a long turn miss sooner here than it would there.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel, Field

#: Seconds each TTL keeps an entry.
TTL_SECONDS = {"5m": 300.0, "1h": 3600.0}


class CacheUse(BaseModel):
    """One request's prompt, split the way Anthropic's ``usage`` splits it."""

    uncached: int = 0
    read: int = 0
    write: int = 0
    write_ttl: str = "5m"

    @property
    def prompt(self) -> int:
        return self.uncached + self.read + self.write


class SessionCacheUse(BaseModel):
    """A whole session's requests, and the totals that compare one strategy with another."""

    requests: list[CacheUse] = Field(default_factory=list)

    @property
    def prompt(self) -> int:
        return sum(r.prompt for r in self.requests)

    @property
    def read(self) -> int:
        return sum(r.read for r in self.requests)

    @property
    def read_fraction(self) -> float:
        """The share of every prompt token that came from the cache."""
        return self.read / self.prompt if self.prompt else 0.0

    @property
    def relative_cost(self) -> float:
        """Input cost against sending every token uncached: writes 1.25x (1h: 2x), reads 0.1x."""
        cost = sum(
            r.uncached + r.write * (2.0 if r.write_ttl == "1h" else 1.25) + r.read * 0.1
            for r in self.requests
        )
        return cost / self.prompt if self.prompt else 0.0


class _Block(BaseModel):
    digest: str
    tokens: int
    ttl: str | None = None


class SimulatedPromptCache:
    """Serves request bodies in order against one cache, as one workspace's would be."""

    def __init__(self, *, min_tokens: int = 1024, lookback: int = 20) -> None:
        self._min_tokens = min_tokens
        self._lookback = lookback
        self._entries: dict[str, tuple[float, str]] = {}

    def serve(self, body: dict[str, Any], *, at: float) -> CacheUse:
        """What *body*, sent at second *at*, reads and writes."""
        blocks = self._rendered(body)
        totals: list[int] = []
        running = 0
        for block in blocks:
            running += block.tokens
            totals.append(running)
        marks = [i for i, block in enumerate(blocks) if block.ttl is not None]
        hit = -1
        for mark in marks:
            for back in range(mark, max(-1, mark - self._lookback - 1), -1):
                if self._alive(blocks[back].digest, at):
                    hit = max(hit, back)
                    break
        read = totals[hit] if hit >= 0 else 0
        if hit >= 0:
            self._refresh(blocks[hit].digest, at)
        stored = [m for m in marks if totals[m] >= self._min_tokens]
        for mark in stored:
            ttl = blocks[mark].ttl or "5m"
            self._entries[blocks[mark].digest] = (at + TTL_SECONDS[ttl], ttl)
        last = max(stored) if stored else -1
        write = max(totals[last] - read, 0) if last >= 0 else 0
        ttl = blocks[last].ttl if last >= 0 else "5m"
        return CacheUse(
            uncached=running - read - write, read=read, write=write, write_ttl=ttl or "5m"
        )

    def _alive(self, digest: str, at: float) -> bool:
        entry = self._entries.get(digest)
        return entry is not None and entry[0] >= at

    def _refresh(self, digest: str, at: float) -> None:
        expires, ttl = self._entries[digest]
        self._entries[digest] = (max(expires, at + TTL_SECONDS[ttl]), ttl)

    def _rendered(self, body: dict[str, Any]) -> list[_Block]:
        """Every block in render order, each with the digest of the prefix it ends."""
        parts: list[tuple[str, dict[str, Any] | str]] = [
            ("tool", tool) for tool in body.get("tools") or []
        ]
        system = body.get("system")
        if isinstance(system, str):
            parts.append(("system", system))
        else:
            parts += [("system", block) for block in system or []]
        for message in body["messages"]:
            content = message["content"]
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            parts += [(message["role"], block) for block in content]
        digest = hashlib.sha256(str(body.get("model")).encode())
        blocks: list[_Block] = []
        for where, part in parts:
            mark = part.get("cache_control") if isinstance(part, dict) else None
            bare = (
                {k: v for k, v in part.items() if k != "cache_control"}
                if isinstance(part, dict)
                else part
            )
            rendered = json.dumps([where, bare], sort_keys=True)
            digest.update(rendered.encode())
            ttl = None if mark is None else ("1h" if mark.get("ttl") == "1h" else "5m")
            blocks.append(
                _Block(digest=digest.copy().hexdigest(), tokens=max(len(rendered) // 4, 1), ttl=ttl)
            )
        return blocks
