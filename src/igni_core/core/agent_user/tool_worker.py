"""Imports one custom-tool file as the VM's unprivileged user and runs its tools for igni.

Started by :class:`~igni_core.core.agent_user.tool_process.ToolProcess` as
``python -m igni_core.core.agent_user.tool_worker <file> <module>``. The protocol is JSON lines on the
stdin and stdout igni hands it; the tool's own ``print`` and ``input`` get stderr and ``/dev/null``.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import inspect
import os
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import IO, Any

from agno.exceptions import AgentRunException
from agno.tools.function import Function, FunctionCall, ToolResult

from igni_core.core.agent_user.tool_worker_schemas import (
    WorkerAnswer,
    WorkerCall,
    WorkerInputField,
    WorkerLoad,
    WorkerMedia,
    WorkerTool,
)


class ToolWorker:
    """One tool file's functions, called on igni's behalf."""

    def __init__(self, path: Path, module_name: str, out: IO[str]) -> None:
        self._path = path
        self._module_name = module_name
        self._out = out
        self._functions: dict[str, Function] = {}
        self._loop = asyncio.new_event_loop()

    @classmethod
    def main(cls, argv: list[str]) -> int:
        """Take over stdin and stdout for the protocol, load the file, then answer calls until EOF."""
        channel_in = os.fdopen(os.dup(0), "r", encoding="utf-8")
        channel_out = os.fdopen(os.dup(1), "w", encoding="utf-8")
        devnull = os.open(os.devnull, os.O_RDONLY)
        os.dup2(devnull, 0)
        os.close(devnull)
        os.dup2(2, 1)
        sys.stdin = open(os.devnull, encoding="utf-8")  # noqa: SIM115
        sys.stdout = sys.stderr
        worker = cls(Path(argv[1]), argv[2], channel_out)
        if not worker.load():
            return 0
        for line in channel_in:
            if line.strip():
                worker.send(worker.call(WorkerCall.model_validate_json(line)))
        return 0

    def send(self, message: WorkerLoad | WorkerAnswer) -> None:
        """Write one line to igni."""
        self._out.write(message.model_dump_json() + "\n")
        self._out.flush()

    def load(self) -> bool:
        """Import the file the way igni would in its own process, and tell igni what it holds."""
        try:
            spec = importlib.util.spec_from_file_location(self._module_name, self._path)
            if spec is None or spec.loader is None:
                self.send(
                    WorkerLoad(
                        error="importlib returned no spec/loader for this path",
                        error_type="ImportError",
                    )
                )
                return False
            module = importlib.util.module_from_spec(spec)
            sys.modules[self._module_name] = module
            spec.loader.exec_module(module)
            for attr_name in dir(module):
                obj = getattr(module, attr_name)
                if isinstance(obj, Function):
                    self._functions[obj.name] = obj
            tools = [self._describe(function) for function in self._functions.values()]
        except (Exception, SystemExit) as e:
            self.send(WorkerLoad(error=str(e), error_type=type(e).__name__))
            return False
        self.send(WorkerLoad(tools=tools))
        return True

    def call(self, call: WorkerCall) -> WorkerAnswer:
        """Run one call through agno, as an in-process call would run, and answer what it gave."""
        function = self._functions.get(call.name)
        if function is None:
            return WorkerAnswer(ok=False, error=f"Function {call.name} not found")
        run = function._per_run_copy()
        # igni caches around the call it makes, as it would in its own process.
        run.cache_results = False
        run.process_entrypoint(strict=False)
        fc = FunctionCall(function=run, arguments=call.arguments)
        try:
            outcome = self._loop.run_until_complete(fc.aexecute())
            if outcome.status != "success":
                return WorkerAnswer(ok=False, error=outcome.error or fc.error or "")
            return self._answer(self._settle(outcome.result))
        except AgentRunException as e:
            return WorkerAnswer(
                ok=False,
                error=str(e),
                run_exception=type(e).__name__,
                user_message=e.user_message if isinstance(e.user_message, str) else None,
                agent_message=e.agent_message if isinstance(e.agent_message, str) else None,
            )
        except BaseException as e:  # noqa: BLE001
            return WorkerAnswer(ok=False, error=str(e))

    def _settle(self, result: Any) -> Any:
        """A generator's items joined as agno's streaming joins them; anything else as it is."""
        if isinstance(result, (AsyncIterator,)) or inspect.isasyncgen(result):
            return "".join(str(item) for item in self._loop.run_until_complete(_drain(result)))
        if isinstance(result, Iterator) and inspect.isgenerator(result):
            return "".join(str(item) for item in result)
        return result

    @staticmethod
    def _answer(result: Any) -> WorkerAnswer:
        if not isinstance(result, ToolResult):
            return WorkerAnswer(ok=True, text=str(result))
        media: list[WorkerMedia] = []
        for kind in ("images", "videos", "audios", "files"):
            for item in getattr(result, kind) or []:
                content = getattr(item, "content", None)
                media.append(
                    WorkerMedia(
                        kind=kind,
                        fields=item.model_dump(mode="json", exclude={"content"}, exclude_none=True),
                        content_b64=base64.b64encode(content).decode()
                        if isinstance(content, bytes)
                        else None,
                    )
                )
        return WorkerAnswer(
            ok=True, text=result.content, tool_result=True, metadata=result.metadata, media=media
        )

    @staticmethod
    def _describe(function: Function) -> WorkerTool:
        fields = function.user_input_schema
        return WorkerTool(
            name=function.name,
            description=function.description,
            title=function.title,
            annotations=function.annotations,
            parameters=function.parameters,
            strict=function.strict,
            instructions=function.instructions,
            add_instructions=function.add_instructions,
            show_result=function.show_result,
            stop_after_tool_call=function.stop_after_tool_call,
            requires_confirmation=function.requires_confirmation,
            requires_user_input=function.requires_user_input,
            user_input_fields=function.user_input_fields,
            user_input_schema=None
            if fields is None
            else [
                WorkerInputField(
                    name=f.name,
                    description=f.description,
                    field_type=getattr(f.field_type, "__name__", "str"),
                )
                for f in fields
            ],
            external_execution=function.external_execution,
            approval_type=function.approval_type,
            cache_results=function.cache_results,
            cache_dir=function.cache_dir,
            cache_ttl=function.cache_ttl,
            is_async=inspect.iscoroutinefunction(function.entrypoint),
        )


async def _drain(items: AsyncIterator[Any]) -> list[Any]:
    return [item async for item in items]


if __name__ == "__main__":
    sys.exit(ToolWorker.main(sys.argv))
