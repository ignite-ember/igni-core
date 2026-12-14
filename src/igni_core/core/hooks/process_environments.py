"""Commands that read another process's environment: where a running program keeps the secrets it was started with.

An extension, a server, a build: each is started with its keys and tokens in its environment, and ``ps`` prints it
for anyone who asks the right way. Reading it is reading those secrets, whatever the command looks like otherwise.
"""

from __future__ import annotations

import re
import shlex
from typing import ClassVar


class ProcessEnvironments:
    """Whether a shell command reads a process's environment."""

    PROC_ENVIRON: ClassVar[re.Pattern[str]] = re.compile(
        r"/proc/[^/\s'\"]+/(task/[^/\s'\"]+/)?environ\b"
    )
    """Linux's file of a process's environment: ``/proc/<pid>/environ``, ``/proc/self/environ``, a thread's."""

    PS_VALUE_LETTERS: ClassVar[frozenset[str]] = frozenset("CGgJMNOopqstUu")
    """``ps`` options whose value follows them: a format list (``-o pid,etime``) is not an option."""

    PS_VALUE_LONG: ClassVar[frozenset[str]] = frozenset(
        {
            "--format",
            "--sort",
            "--pid",
            "--ppid",
            "--user",
            "--group",
            "--tty",
            "--sid",
            "--cols",
            "--columns",
        }
    )
    """Long ``ps`` options whose value is the next word."""

    WRAPPERS: ClassVar[frozenset[str]] = frozenset(
        {"sudo", "doas", "nice", "nohup", "time", "command", "exec", "env"}
    )
    """Commands that run the one after them."""

    _SEGMENTS: ClassVar[re.Pattern[str]] = re.compile(r"&&|\|\||[;|&\n]")
    """Where one command of a chain ends."""

    @classmethod
    def read_in(cls, command: str) -> bool:
        """True when ``command`` reads a process's environment: ``ps`` asked to show it, or ``/proc/…/environ``."""
        if not command:
            return False
        if cls.PROC_ENVIRON.search(command):
            return True
        return any(cls._ps_shows_environment(segment) for segment in cls._SEGMENTS.split(command))

    @classmethod
    def _ps_shows_environment(cls, segment: str) -> bool:
        try:
            words = shlex.split(segment)
        except ValueError:
            words = segment.split()
        while words and (
            cls._tool(words[0]) in cls.WRAPPERS or words[0].startswith("-") or "=" in words[0]
        ):
            words = words[1:]
        if not words or cls._tool(words[0]) != "ps":
            return False
        return cls._shows_environment(words[1:])

    @classmethod
    def _shows_environment(cls, args: list[str]) -> bool:
        """``-E`` in any cluster, or ``e`` in a BSD-style word (``eww``, ``auxe``); ``-e`` is every process."""
        skip = False
        for word in args:
            if skip:
                skip = False
                continue
            if word.startswith("--"):
                skip = word in cls.PS_VALUE_LONG
                continue
            if word.startswith("-"):
                for at, letter in enumerate(word[1:], start=1):
                    if letter == "E":
                        return True
                    if letter in cls.PS_VALUE_LETTERS:
                        skip = at == len(word) - 1
                        break
                continue
            if word.isalpha() and "e" in word:
                return True
        return False

    @staticmethod
    def _tool(word: str) -> str:
        return word.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()


__all__ = ["ProcessEnvironments"]
