"""Which ``node`` runs a workflow: the one ``IGNI_NODE`` names (the desktop app's), else PATH's."""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Mapping
from pathlib import Path

logger = logging.getLogger(__name__)

#: The variable naming the node binary workflows run with.
IGNI_NODE_ENV = "IGNI_NODE"

#: Where a person gets Node.js when igni has none to use.
NODE_DOWNLOAD_URL = "https://nodejs.org"


class WorkflowNode:
    """The node binary a workflow run starts with, looked up when it starts."""

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        self._environ = environ

    @property
    def configured(self) -> str:
        """The path ``IGNI_NODE`` names, or an empty string."""
        environ = os.environ if self._environ is None else self._environ
        return environ.get(IGNI_NODE_ENV, "").strip()

    def command(self) -> str | None:
        """``IGNI_NODE`` when it is a file, else ``node`` when PATH has one, else None."""
        configured = self.configured
        if configured:
            if Path(configured).is_file():
                return configured
            logger.warning("%s=%s is not a file; using node from PATH", IGNI_NODE_ENV, configured)
        if shutil.which("node") is not None:
            return "node"
        return None

    @property
    def missing_message(self) -> str:
        """What the person is told when no node can run their workflow."""
        configured = self.configured
        if configured:
            return (
                f"Workflows need Node.js. igni's own copy ({configured}) is not there, "
                "and there is no node on PATH. The desktop app downloads it once from "
                "nodejs.org; if this computer cannot reach nodejs.org, install Node.js "
                f"from {NODE_DOWNLOAD_URL} and restart igni."
            )
        return (
            "Workflows need Node.js, and there is no node on PATH. Install Node.js from "
            f"{NODE_DOWNLOAD_URL} and restart igni, or set {IGNI_NODE_ENV} to a node binary."
        )
