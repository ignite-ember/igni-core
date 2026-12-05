"""An Anthropic client whose Messages calls carry the conversation's cache breakpoints.

Agno formats the conversation inside its own ``invoke`` methods and hands
it straight to ``client.messages`` (or ``client.beta.messages``), so the
messages are reachable only there. This wraps the client the model hands
Agno: ``create`` and ``stream`` place the breakpoints
(:class:`~igni_core.core.config.prompt_cache.PromptCacheBreakpoints`);
everything else, ``count_tokens`` included, is the client's own.
"""

from __future__ import annotations

from typing import Any

from igni_core.core.config.prompt_cache import PromptCacheBreakpoints


class PromptCacheClient:
    """Wraps an ``Anthropic`` or ``AsyncAnthropic`` client; reads and calls go to it unchanged."""

    def __init__(self, client: Any, breakpoints: PromptCacheBreakpoints) -> None:
        self.wrapped = client
        self._breakpoints = breakpoints

    @property
    def messages(self) -> _MarkedMessages:
        return _MarkedMessages(self.wrapped.messages, self._breakpoints)

    @property
    def beta(self) -> _MarkedBeta:
        return _MarkedBeta(self.wrapped.beta, self._breakpoints)

    def __getattr__(self, name: str) -> Any:
        if name == "wrapped":
            raise AttributeError(name)
        return getattr(self.wrapped, name)


class _MarkedBeta:
    """``client.beta``, its ``messages`` marked."""

    def __init__(self, beta: Any, breakpoints: PromptCacheBreakpoints) -> None:
        self._beta = beta
        self._breakpoints = breakpoints

    @property
    def messages(self) -> _MarkedMessages:
        return _MarkedMessages(self._beta.messages, self._breakpoints)

    def __getattr__(self, name: str) -> Any:
        if name == "_beta":
            raise AttributeError(name)
        return getattr(self._beta, name)


class _MarkedMessages:
    """A ``messages`` resource whose ``create`` and ``stream`` place the breakpoints first."""

    def __init__(self, resource: Any, breakpoints: PromptCacheBreakpoints) -> None:
        self._resource = resource
        self._breakpoints = breakpoints

    def create(self, **kwargs: Any) -> Any:
        return self._resource.create(**self._marked(kwargs))

    def stream(self, **kwargs: Any) -> Any:
        return self._resource.stream(**self._marked(kwargs))

    def __getattr__(self, name: str) -> Any:
        if name == "_resource":
            raise AttributeError(name)
        return getattr(self._resource, name)

    def _marked(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        messages = kwargs.get("messages")
        if not isinstance(messages, list):
            return kwargs
        placed = self._breakpoints.place(
            messages, system=kwargs.get("system"), tools=kwargs.get("tools")
        )
        return {**kwargs, "messages": placed}
