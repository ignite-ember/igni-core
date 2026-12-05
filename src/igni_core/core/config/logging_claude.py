"""Logging-wrapped Claude model: the ``anthropic`` provider's class.

:class:`LoggingModel` is this for OpenAI-compatible endpoints; this is
the same wrapper around Agno's native :class:`~agno.models.anthropic.Claude`,
which speaks the Messages API (``POST /v1/messages``) instead of a
chat-completions shim. It logs every call to the LLM call log and
flattens multimodal content for a model that is not ``vision``.

Importing this module imports the ``anthropic`` SDK, so only
:class:`~igni_core.core.config.provider_builders.AnthropicBuilder`
imports it, and only when asked to build one — an install without the
SDK still starts.

What it does not do is :class:`LoggingModel`'s progressive tool-argument
events. Agno's ``Claude`` reports a ``tool_use`` block once, whole, when
the block closes; it never surfaces the ``input_json_delta`` fragments in
between, so there is nothing to interleave.

Like :class:`LoggingModel`, it reads how each reply ended
(``reply_ending.py``): a ``stop_reason`` of ``max_tokens``, a ``refusal``,
or none at all is a :class:`ModelReplyCut`, not a finished empty answer.

With ``cache_messages`` the client it hands Agno puts rolling prompt-cache
breakpoints on the conversation (``prompt_cache.py``), beside Agno's own on
the system prompt and the tools, all at one TTL: an hour with
``extended_cache_time``, else five minutes.
"""

from __future__ import annotations

from typing import Any

import httpx2
from agno.models.anthropic import Claude
from anthropic import Anthropic, AsyncAnthropic

from igni_core.core.config.llm_call_logger import LlmCallLogger
from igni_core.core.config.message_sanitizer import MessageSanitizer
from igni_core.core.config.prompt_cache import PromptCacheBreakpoints
from igni_core.core.config.prompt_cache_client import PromptCacheClient
from igni_core.core.config.provider_wait import ProviderWaitRetries
from igni_core.core.config.reply_ending import ANTHROPIC, ReplyCutRetries, ReplyEnding
from igni_core.core.config.tool_names import ToolNameBoundary
from igni_core.core.config.tool_result_images import ToolResultImages
from igni_core.core.config.vision_tool_text import VisionToolText


class LoggingClaude(ToolNameBoundary, ProviderWaitRetries, ReplyCutRetries, Claude):
    """Agno's ``Claude``, logging each call and honouring ``vision``."""

    def __init__(
        self,
        *,
        logger: LlmCallLogger,
        sanitizer: MessageSanitizer | None = None,
        vision: bool = False,
        cache_messages: bool = False,
        **claude_kwargs: Any,
    ) -> None:
        super().__init__(**claude_kwargs)
        self.vision = vision
        self.cache_messages = cache_messages
        self._llm_logger = logger
        self._sanitizer = sanitizer or MessageSanitizer()

    # ── Invoke methods ────────────────────────────────────────────

    def invoke(self, *args, **kwargs):
        self._log_call("invoke", args, kwargs, stream=False)
        args, kwargs = self._for_wire(args, kwargs)
        return super().invoke(*args, **kwargs)

    async def ainvoke(self, *args, **kwargs):
        self._log_call("ainvoke", args, kwargs, stream=False)
        args, kwargs = self._for_wire(args, kwargs)
        return await super().ainvoke(*args, **kwargs)

    def invoke_stream(self, *args, **kwargs):
        self._log_call("invoke_stream", args, kwargs, stream=True)
        args, kwargs = self._for_wire(args, kwargs)
        ending = self._reply_ending()
        with ending.watching():
            yield from super().invoke_stream(*args, **kwargs)
        ending.check()

    async def ainvoke_stream(self, *args, **kwargs):
        self._log_call("ainvoke_stream", args, kwargs, stream=True)
        args, kwargs = self._for_wire(args, kwargs)
        ending = self._reply_ending()
        with ending.watching():
            async for chunk in super().ainvoke_stream(*args, **kwargs):
                yield chunk
        ending.check()

    def _for_wire(self, args: tuple, kwargs: dict) -> tuple[tuple, dict]:
        """The call as this model is sent it: sanitized, and with a vision model's images and tool line."""
        args, kwargs = self._sanitizer.sanitize_call(args, kwargs, vision=self.vision)
        args, kwargs = ToolResultImages.anthropic_call(args, kwargs, vision=self.vision)
        return VisionToolText.call(args, kwargs, vision=self.vision)

    # ── A tool's images ───────────────────────────────────────────

    def _handle_function_call_media(
        self, messages, function_call_results, send_media_to_model=True
    ):
        """Agno's, but a vision model's tool images stay on the tool message, to go inside its result."""
        if not (self.vision and send_media_to_model):
            return super()._handle_function_call_media(
                messages, function_call_results, send_media_to_model
            )
        kept = [result.images for result in function_call_results]
        for result in function_call_results:
            result.images = None
        super()._handle_function_call_media(messages, function_call_results, send_media_to_model)
        for result, images in zip(function_call_results, kept, strict=True):
            result.images = images
        return None

    # ── How a reply ended ─────────────────────────────────────────

    def _parse_provider_response_delta(self, response, *args, **kwargs):
        ReplyEnding.note_chunk(response)
        return super()._parse_provider_response_delta(response, *args, **kwargs)

    def _parse_provider_response(self, response, *args, **kwargs):
        ReplyEnding.check_completion(response, self.id, self.max_tokens, ANTHROPIC)
        return super()._parse_provider_response(response, *args, **kwargs)

    def _reply_ending(self) -> ReplyEnding:
        return ReplyEnding(self.id, self.max_tokens, ANTHROPIC)

    # ── The client ────────────────────────────────────────────────

    def get_async_client(self) -> AsyncAnthropic:
        """Agno's, but handing the SDK the builder's ``httpx2`` client, and marking the conversation.

        Agno 2.6 passes ``http_client`` on only when it is an
        ``httpx.AsyncClient``, and otherwise logs a warning and lets the
        SDK make its own — one without the busy lease, the ``X-Api-Key``
        auth or igni server's token. SDK 2 takes only an ``httpx2``
        client, so that check would drop every client igni builds.
        """
        if not (self.async_client and not self.async_client.is_closed()):
            params = self._get_client_params()
            if isinstance(self.http_client, httpx2.AsyncClient):
                params["http_client"] = self.http_client
            self.async_client = AsyncAnthropic(**params)
        return self._cached(self.async_client)

    def get_client(self) -> Anthropic:
        """Agno's, marking the conversation."""
        return self._cached(super().get_client())

    # ── The prompt cache ──────────────────────────────────────────

    def _apply_cache_tools(self, request_kwargs: dict[str, Any]) -> None:
        """Agno's, at the system prompt's TTL: a 5m tool breakpoint ahead of a 1h system one is a 400."""
        tools = request_kwargs.get("tools")
        if self.cache_tools and tools:
            tools[-1]["cache_control"] = self._breakpoints().control()

    def _breakpoints(self) -> PromptCacheBreakpoints:
        return PromptCacheBreakpoints("1h" if self.extended_cache_time else "5m")

    def _cached(self, client: Any) -> Any:
        """*client*, wrapped to mark the conversation when this model caches it."""
        if not self.cache_messages:
            return client
        return PromptCacheClient(client, self._breakpoints())

    # ── Private helpers ───────────────────────────────────────────

    @property
    def base_url(self) -> str:
        """Where requests go: the builder always names it."""
        return str((self.client_params or {}).get("base_url") or "default")

    def _log_call(
        self,
        method: str,
        args: tuple,
        kwargs: dict | None,
        *,
        stream: bool,
    ) -> None:
        n_messages = len(args[0]) if args else len((kwargs or {}).get("messages", []))
        self._llm_logger.log_call(
            method,
            model_id=self.id,
            n_messages=n_messages,
            stream=stream,
            url=self.base_url,
        )
