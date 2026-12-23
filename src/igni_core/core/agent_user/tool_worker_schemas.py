"""What igni and a custom-tool worker say to each other, one JSON line at a time."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class WorkerInputField(BaseModel):
    """One field a tool asks the person for, with its type by name."""

    name: str
    description: str | None = None
    #: ``str``, ``int``, ``float``, ``bool``, ``list`` or ``dict``; any other type reads as ``str``.
    field_type: str = "str"


class WorkerTool(BaseModel):
    """One ``@tool`` as the file defines it: the fields a toolkit copies when it registers one."""

    name: str
    description: str | None = None
    title: str | None = None
    annotations: dict[str, Any] | None = None
    parameters: dict[str, Any]
    strict: bool | None = None
    instructions: str | None = None
    add_instructions: bool = True
    show_result: bool = False
    stop_after_tool_call: bool = False
    requires_confirmation: bool | None = None
    requires_user_input: bool | None = None
    user_input_fields: list[str] | None = None
    user_input_schema: list[WorkerInputField] | None = None
    external_execution: bool | None = None
    approval_type: str | None = None
    cache_results: bool = False
    cache_dir: str | None = None
    cache_ttl: int = 3600
    #: Whether the tool's own function is a coroutine function.
    is_async: bool = False


class WorkerLoad(BaseModel):
    """The worker's first line: the file's tools, or why it could not be imported."""

    tools: list[WorkerTool] = Field(default_factory=list)
    error: str | None = None
    error_type: str | None = None


class WorkerCall(BaseModel):
    """One call igni asks the worker to make."""

    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class WorkerMedia(BaseModel):
    """One image, video, audio or file a tool returned, its bytes in base64."""

    kind: Literal["images", "videos", "audios", "files"]
    fields: dict[str, Any]
    content_b64: str | None = None


class WorkerAnswer(BaseModel):
    """The worker's answer to one call."""

    ok: bool
    #: What the model reads: ``str(result)``, or a ``ToolResult``'s content.
    text: str = ""
    #: Whether the tool returned a ``ToolResult``.
    tool_result: bool = False
    metadata: dict[str, Any] | None = None
    media: list[WorkerMedia] = Field(default_factory=list)
    #: The error's text, exactly as agno would have put it.
    error: str | None = None
    #: ``AgentRunException``, ``RetryAgentRun`` or ``StopAgentRun`` when the tool raised one.
    run_exception: str | None = None
    user_message: str | None = None
    agent_message: str | None = None
