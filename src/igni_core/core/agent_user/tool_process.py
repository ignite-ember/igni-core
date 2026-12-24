"""A custom-tool file run in a process of the VM's unprivileged user, its tools handed to igni."""

from __future__ import annotations

import asyncio
import atexit
import base64
import logging
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

from agno.exceptions import AgentRunException, RetryAgentRun, StopAgentRun
from agno.media import Audio, File, Image, Video
from agno.tools.function import Function, ToolResult, UserInputField

from igni_core.core.agent_user.exceptions import ToolWorkerError
from igni_core.core.agent_user.tool_worker_schemas import (
    WorkerAnswer,
    WorkerCall,
    WorkerLoad,
    WorkerTool,
)

logger = logging.getLogger(__name__)

_RUN_EXCEPTIONS: dict[str, type[AgentRunException]] = {
    "AgentRunException": AgentRunException,
    "RetryAgentRun": RetryAgentRun,
    "StopAgentRun": StopAgentRun,
}
_MEDIA: dict[str, type[Any]] = {"images": Image, "videos": Video, "audios": Audio, "files": File}
_FIELD_TYPES: dict[str, type[Any]] = {
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "list": list,
    "dict": dict,
}


class ToolProcess:
    """One tool file's worker: started as the agent user, kept while the file is unchanged."""

    _running: ClassVar[dict[tuple[str, int, int], ToolProcess]] = {}
    _guard: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self, path: Path, module_name: str) -> None:
        self._path = path
        self._module_name = module_name
        self._lock = threading.Lock()
        self._child: subprocess.Popen[str] | None = None
        self.load: WorkerLoad = self._start()

    @classmethod
    def for_file(cls, path: Path, module_name: str) -> ToolProcess:
        """The worker for ``path`` as it is now: the running one, or a new one when the file changed."""
        stat = path.stat()
        key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
        with cls._guard:
            found = cls._running.get(key)
            if found is not None and found.load.error is None:
                return found
            process = cls(path, module_name)
            if process.load.error is None:
                for old_key in [k for k in cls._running if k[0] == key[0]]:
                    cls._running.pop(old_key).close()
                cls._running[key] = process
            return process

    @classmethod
    def close_all(cls) -> None:
        """Stop every worker; at exit, and in tests."""
        with cls._guard:
            for process in cls._running.values():
                process.close()
            cls._running.clear()

    def functions(self) -> list[Function]:
        """The file's tools, each as igni's own process would have registered it."""
        return [self._function(tool) for tool in self.load.tools]

    def call(self, name: str, arguments: dict[str, Any]) -> WorkerAnswer:
        """Run one call in the worker, starting it again first if it has ended."""
        with self._lock:
            if self._child is None or self._child.poll() is not None:
                load = self._start()
                if load.error is not None:
                    return WorkerAnswer(ok=False, error=load.error)
            child = self._child
            assert child is not None and child.stdin is not None and child.stdout is not None
            try:
                child.stdin.write(
                    WorkerCall(name=name, arguments=arguments).model_dump_json() + "\n"
                )
                child.stdin.flush()
                line = child.stdout.readline()
            except OSError:
                line = ""
            if not line:
                code = child.wait()
                self._child = None
                return WorkerAnswer(ok=False, error=f"the tool's process ended (exit code {code})")
            return WorkerAnswer.model_validate_json(line)

    def close(self) -> None:
        """Stop the worker; it would also stop by itself when igni ends."""
        child, self._child = self._child, None
        if child is None:
            return
        if child.stdin is not None:
            child.stdin.close()
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()

    def _start(self) -> WorkerLoad:
        self._child = subprocess.Popen(  # noqa: S603 — igni's own interpreter and module, the file as one argument
            [
                sys.executable,
                "-m",
                "igni_core.core.agent_user.tool_worker",
                str(self._path),
                self._module_name,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        assert self._child.stdout is not None
        line = self._child.stdout.readline()
        if not line:
            code = self._child.wait()
            self._child = None
            return WorkerLoad(
                error=f"the tool's process ended before loading it (exit code {code})",
                error_type="ChildProcessError",
            )
        load = WorkerLoad.model_validate_json(line)
        if load.error is not None:
            self.close()
        return load

    def _function(self, tool: WorkerTool) -> Function:
        return Function(
            name=tool.name,
            description=tool.description,
            title=tool.title,
            annotations=tool.annotations,
            parameters=tool.parameters,
            strict=tool.strict,
            instructions=tool.instructions,
            add_instructions=tool.add_instructions,
            entrypoint=self._entrypoint(tool),
            skip_entrypoint_processing=True,
            show_result=tool.show_result,
            stop_after_tool_call=tool.stop_after_tool_call,
            requires_confirmation=tool.requires_confirmation,
            requires_user_input=tool.requires_user_input,
            user_input_fields=tool.user_input_fields,
            user_input_schema=None
            if tool.user_input_schema is None
            else [
                UserInputField(
                    name=f.name,
                    description=f.description,
                    field_type=_FIELD_TYPES.get(f.field_type, str),
                )
                for f in tool.user_input_schema
            ],
            external_execution=tool.external_execution,
            approval_type=tool.approval_type,
            cache_results=tool.cache_results,
            cache_dir=tool.cache_dir,
            cache_ttl=tool.cache_ttl,
        )

    def _entrypoint(self, tool: WorkerTool) -> Callable[..., Any]:
        name = tool.name
        if tool.is_async:

            async def call_async(**arguments: Any) -> Any:
                return _result(await asyncio.to_thread(self.call, name, arguments))

            call_async.__name__ = name
            return call_async

        def call(**arguments: Any) -> Any:
            return _result(self.call(name, arguments))

        call.__name__ = name
        return call


def _result(answer: WorkerAnswer) -> Any:
    """What the tool would have returned in igni's own process, or the error it would have raised."""
    if not answer.ok:
        run_exception = _RUN_EXCEPTIONS.get(answer.run_exception or "")
        if run_exception is not None:
            raise run_exception(
                answer.error, user_message=answer.user_message, agent_message=answer.agent_message
            )
        raise ToolWorkerError(answer.error or "")
    if not answer.tool_result:
        return answer.text
    media: dict[str, list[Any]] = {}
    for item in answer.media:
        content = base64.b64decode(item.content_b64) if item.content_b64 is not None else None
        fields = dict(item.fields)
        if content is not None:
            fields["content"] = content
        media.setdefault(item.kind, []).append(_MEDIA[item.kind](**fields))
    return ToolResult(content=answer.text, metadata=answer.metadata, **media)


atexit.register(ToolProcess.close_all)
