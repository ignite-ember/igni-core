"""Errors of the processes igni runs as a cloud VM's unprivileged user."""

from __future__ import annotations


class ToolWorkerError(Exception):
    """A custom tool failed in its own process; the text is what agno would have reported."""
