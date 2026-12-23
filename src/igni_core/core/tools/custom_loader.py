"""Custom tool loader — discovers @tool-decorated functions from .igni/tools/.

Security model
--------------
This module executes arbitrary Python code found in the user's
``~/.igni/tools/*.py`` and ``<project>/.igni/tools/*.py`` files
via ``importlib.util.spec_from_file_location`` + ``exec_module``.
On a person's own computer there is intentionally NO sandboxing:
the tool files come from directories the person themselves put code
in, on the machine they run igni on.

In a cloud VM igni is root and the person's commands run as the
image's unprivileged user (``core/agent_user``). There a project's
tools and its plugins' (and a plugin the person installed) are
imported by a worker of that user instead
(:class:`~igni_core.core.agent_user.tool_process.ToolProcess`), so
they keep working, with the same names, descriptions and schemas,
but cannot reach igni's own process. The organisation's tools (the
group policy's and a managed plugin's) and ``~/.igni/tools`` (root's
own) still load in igni's process.

What we *do* guard against:

* Only ``*.py`` files whose name does not start with ``_`` are
  loaded — matches the CC / plugin-loader convention.
* Files that raise on import are logged + skipped, not fatal.
* Plugin-contributed tool dirs get a namespaced toolkit name
  (``custom_<plugin>_<file>``) so a rogue plugin can't shadow the
  user's own tools.

A project's ``.igni/tools/`` is imported only when the folder is
trusted (``core/workspace_trust``); an untrusted folder's tools are
never imported.
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any

from agno.tools import Toolkit

# Runtime import (NOT ``TYPE_CHECKING``): ``Function`` is used in
# the ``isinstance`` sniff below, not just in annotations.
from agno.tools.function import Function

from igni_core.core.agent_user.spawn_policy import AgentSpawnPolicy
from igni_core.core.agent_user.tool_process import ToolProcess
from igni_core.core.paths import CONFIG_DIR
from igni_core.core.tools.custom_loader_schemas import (
    DiscoveryResult,
    FailedFile,
    LoadedFile,
    PluginToolDir,
    SkippedFile,
    ToolSource,
)
from igni_core.core.workspace_trust import WorkspaceTrust

# Re-export the schemas so external callers with
# ``from igni_core.core.tools.custom_loader import DiscoveryResult``
# work without needing to know the sibling schemas module exists.
__all__ = [
    "CustomToolLoader",
    "CustomToolkit",
    "DiscoveryResult",
    "FailedFile",
    "LoadedFile",
    "PluginToolDir",
    "SkippedFile",
    "ToolSource",
]

logger = logging.getLogger(__name__)


class CustomToolkit(Toolkit):
    """Wraps user-defined @tool functions into a single Agno Toolkit.

    Keeps ``**kwargs`` forwarding to :class:`agno.tools.Toolkit`
    (accepted Rule 4 deviation) — a typed ``CustomToolkitConfig``
    here would duplicate agno's kwargs list and violate the
    framework boundary. Positional order ``(name, functions)`` is
    preserved for back-compat with tests and callers that
    construct the toolkit directly.
    """

    def __init__(self, name: str, functions: list[Function], **kwargs: Any):
        super().__init__(name=name, **kwargs)
        for func in functions:
            self.register(func)


class CustomToolLoader:
    """Coordinator for a custom-tool discovery run.

    Owns the ``sys.modules`` bookkeeping (:attr:`_loaded_module_names`
    + :meth:`unload`) so a caller — typically a plugin-reload path —
    can drop the imported modules explicitly. Iterates a uniform
    list of :class:`ToolSource` entries (user dirs + plugin dirs)
    and returns a :class:`DiscoveryResult` with the built toolkits
    alongside diagnostic lists of loaded / skipped / failed files.

    The trust service is a collaborator, not something the loader
    reaches for: it is handed in at construction, so whoever builds
    the loader decides which process-wide trust service answers (or
    which instance a test hands it).

    See the module docstring for the security model — this class
    executes arbitrary Python from the user's
    ``.igni/tools/`` dirs without sandboxing. The trust boundary
    is the file-system permissions on those directories, not this
    loader.

    Instances are single-use in the sense that :attr:`_loaded_module_names`
    accumulates across successive :meth:`discover` calls — this is
    intentional (so :meth:`unload` can drop *everything* this
    loader put on ``sys.modules``), not a bug. Callers wanting a
    fresh view construct a new :class:`CustomToolLoader`.
    """

    def __init__(self, trust: WorkspaceTrust) -> None:
        #: The trust service that decides whether a folder's own tools
        #: may run. Injected, so the loader never reaches for a
        #: process-wide instance on its own.
        self._trust = trust
        # Track every module name we installed on ``sys.modules`` so
        # a future plugin-reload flow can call :meth:`unload` to
        # drop them. NOT auto-invoked at the end of :meth:`discover`
        # — loaded :class:`Function` objects hold references to
        # module-level state (closures, imports) and dropping the
        # module would break ``@tool`` handlers at call time.
        # ``unload()`` is opt-in only.
        self._loaded_module_names: list[str] = []

    # ── public API ───────────────────────────────────────────────

    def discover(
        self,
        project_dir: Path | None = None,
        *,
        plugin_tool_dirs: list[PluginToolDir] | None = None,
        group_tools_dir: Path | None = None,
    ) -> DiscoveryResult:
        """Discover custom tools from ``.igni/tools/`` directories.

        Scans directories in priority order (higher priority wins
        on conflicts — priority is enforced by the *caller* over
        the returned toolkits; this loader emits them in the same
        priority order):

        1. ``~/.igni/tools/`` (global user tools)
        2. ``<project>/.igni/tools/`` (project tools)
        3. Plugin-contributed tool dirs (namespaced
           ``custom_<plugin>_<file>``)

        Within each directory, files are scanned in ``sorted()``
        order so the returned toolkit list is deterministic
        run-to-run.
        """
        if project_dir is None:
            project_dir = Path.cwd()
        # In a cloud VM a source the person could have written runs as the person's own user.
        isolate = AgentSpawnPolicy.identity() is not None

        # Preserve the exact iteration order documented in the
        # module docstring: home dir -> project dir -> plugin dirs.
        # Any agent tool-resolution priority downstream depends on
        # this order — an accidental reshuffle would silently
        # rewire which tool wins on name conflicts.
        sources: list[ToolSource] = [
            ToolSource(name_prefix="custom", tools_dir=Path.home() / CONFIG_DIR / "tools"),
        ]
        # A folder's own tools are imported — run — only once the person
        # trusts the folder (``core/workspace_trust``). Opening a repository
        # must not be enough to execute its ``.igni/tools/*.py``.
        if self._trust.is_trusted(project_dir, what="tools (.igni/tools)"):
            sources.append(
                ToolSource(
                    name_prefix="custom",
                    tools_dir=project_dir / CONFIG_DIR / "tools",
                    isolated=isolate,
                )
            )
        # The org's, from the group policy cache. Last of the non-plugin
        # sources, so a tool the group ships wins its name.
        if group_tools_dir is not None:
            sources.append(ToolSource(name_prefix="custom", tools_dir=group_tools_dir))
        for plugin in plugin_tool_dirs or []:
            sources.append(
                ToolSource(
                    name_prefix=f"custom_{plugin.plugin_name}",
                    tools_dir=plugin.tools_dir,
                    isolated=isolate and not plugin.from_organisation,
                )
            )

        result = DiscoveryResult()
        for source in sources:
            self._scan_source(source, result)
        return result

    def unload(self) -> None:
        """Drop every module this loader installed on ``sys.modules``.

        Opt-in only — see the ``_loaded_module_names`` comment in
        :meth:`__init__`. Intended for a future plugin-reload flow
        that wants a clean slate before re-running :meth:`discover`.
        Never call this while any of the loaded ``@tool`` handlers
        might still be invoked: their closures hold references
        into the module, and dropping it breaks them.
        """
        for module_name in self._loaded_module_names:
            sys.modules.pop(module_name, None)
        self._loaded_module_names.clear()

    # ── internals ────────────────────────────────────────────────

    def _scan_source(self, source: ToolSource, result: DiscoveryResult) -> None:
        """Scan a single :class:`ToolSource` into ``result``.

        Records a ``not_a_directory`` :class:`SkippedFile` for a
        missing / non-dir path so the caller can distinguish
        "you asked us to scan a dir that doesn't exist" from
        "the dir exists but has no tool files".
        """
        if not source.tools_dir.is_dir():
            result.skipped.append(SkippedFile(path=source.tools_dir, reason="not_a_directory"))
            return

        for py_file in sorted(source.tools_dir.glob("*.py")):
            if py_file.name.startswith("_"):
                result.skipped.append(SkippedFile(path=py_file, reason="underscore_prefix"))
                continue

            if source.isolated:
                functions = self._load_isolated(py_file, result)
            else:
                functions = self._load_file(py_file, result)
            if functions is None:
                # Load failed — :meth:`_load_file` already recorded
                # the :class:`FailedFile` on ``result``.
                continue

            if not functions:
                result.skipped.append(SkippedFile(path=py_file, reason="no_functions"))
                continue

            toolkit_name = f"{source.name_prefix}_{py_file.stem}"
            toolkit = CustomToolkit(name=toolkit_name, functions=functions)
            result.toolkits.append(toolkit)
            result.loaded.append(
                LoadedFile(
                    path=py_file,
                    toolkit_name=toolkit_name,
                    function_count=len(functions),
                )
            )
            # Preserve the pre-refactor log lines verbatim — user
            # debugging habits (``grep 'custom tool' ~/.igni/logs``)
            # depend on the exact message shape. The plugin variant
            # is emitted when the source's name_prefix carries a
            # plugin namespace.
            if source.name_prefix == "custom":
                logger.info(
                    "Loaded %d custom tool(s) from %s",
                    len(functions),
                    py_file,
                )
            else:
                # ``source.name_prefix`` == ``f"custom_{plugin_name}"``
                plugin_name = source.name_prefix.removeprefix("custom_")
                logger.info(
                    "Loaded %d custom tool(s) from plugin '%s' file %s",
                    len(functions),
                    plugin_name,
                    py_file,
                )

    def _load_isolated(self, file_path: Path, result: DiscoveryResult) -> list[Function] | None:
        """Have the agent user's worker import the file; its tools come back as igni's proxies."""
        try:
            process = ToolProcess.for_file(file_path, f"igni_custom_tools.{file_path.stem}")
        except OSError as e:
            logger.warning("Failed to load custom tool file %s: %s", file_path, e)
            result.failed.append(
                FailedFile(path=file_path, error=str(e), error_type=type(e).__name__)
            )
            return None
        if process.load.error is not None:
            logger.warning("Failed to load custom tool file %s: %s", file_path, process.load.error)
            result.failed.append(
                FailedFile(
                    path=file_path,
                    error=process.load.error,
                    error_type=process.load.error_type or "Exception",
                )
            )
            return None
        return process.functions()

    def _load_file(
        self,
        file_path: Path,
        result: DiscoveryResult,
    ) -> list[Function] | None:
        """Import a Python file and extract all @tool-decorated functions.

        Agno's ``@tool`` decorator converts functions into
        :class:`Function` instances. We detect those to find
        user-defined tools.

        On failure records a :class:`FailedFile` on ``result`` so
        the caller (registry / UI) can surface the error to the
        user instead of requiring them to tail the log, and
        returns ``None``. On success returns the list of
        discovered :class:`Function` instances (possibly empty).
        """
        module_name = f"igni_custom_tools.{file_path.stem}"

        spec = importlib.util.spec_from_file_location(module_name, file_path)
        if spec is None or spec.loader is None:
            logger.warning("Could not load module spec for %s", file_path)
            result.failed.append(
                FailedFile(
                    path=file_path,
                    error="importlib returned no spec/loader for this path",
                    error_type="ImportError",
                )
            )
            return None

        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        self._loaded_module_names.append(module_name)

        try:
            spec.loader.exec_module(module)
        except (Exception, SystemExit) as e:
            # ``SystemExit`` too: a tool file that calls ``sys.exit()`` at import
            # is a file that failed to load, not a request to end igni.
            logger.warning("Failed to load custom tool file %s: %s", file_path, e)
            # Clean up partial module and forget we ever installed
            # it so :meth:`unload` doesn't try to double-remove.
            sys.modules.pop(module_name, None)
            if self._loaded_module_names and self._loaded_module_names[-1] == module_name:
                self._loaded_module_names.pop()
            result.failed.append(
                FailedFile(
                    path=file_path,
                    error=str(e),
                    error_type=type(e).__name__,
                )
            )
            return None

        functions: list[Function] = []
        for attr_name in dir(module):
            obj = getattr(module, attr_name)
            if isinstance(obj, Function):
                functions.append(obj)

        return functions
