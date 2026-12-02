"""A model without vision is sent every built-in tool's text byte for byte as before; a vision model one more line.

igni ships with a fine-tuned model that has no vision, and what it was
trained on is frozen: every tool's name, description and parameter schema.
``builtin-tool-definitions.json`` is that text as origin/main (b27f0287)
produced it, before ``read_document`` learned to open images.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from igni_core.core.config.llm_call_logger import LlmCallLogger
from igni_core.core.config.model_entry import ModelRegistryEntry
from igni_core.core.config.provider_builders import AnthropicBuilder, OpenAILikeBuilder
from igni_core.core.config.vision_tool_text import VisionToolText
from igni_core.core.tools.process_supervisor import ProcessSupervisor
from igni_core.core.tools.tool_spec import ToolBuildContext, ToolSpecCatalog

FROZEN = (
    Path(__file__).resolve().parent / "fixtures" / "contracts" / "builtin-tool-definitions.json"
)


def _definitions() -> list[dict[str, Any]]:
    """Every function of every built-in toolkit, as Agno hands its definition to a model."""
    out = []
    context = ToolBuildContext(base_dir=Path("/tmp"), supervisor=ProcessSupervisor())
    for spec in ToolSpecCatalog.default().specs:
        toolkit = spec.build(context, confirm=True)
        functions = {**toolkit.get_functions(), **toolkit.get_async_functions()}
        for name in sorted(functions):
            function = functions[name]
            function.process_entrypoint()
            out.append(function.to_dict())
    return out


def _dumped(definitions: list[dict[str, Any]]) -> str:
    return json.dumps(definitions, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def _tools() -> list[dict[str, Any]]:
    """The definitions as the model class is handed them."""
    return [
        {
            "type": "function",
            "function": {k: d[k] for k in ("name", "description", "parameters")},
        }
        for d in _definitions()
    ]


def test_every_builtin_tool_definition_is_byte_for_byte_main_s():
    assert _dumped(_definitions()) == FROZEN.read_text(encoding="utf-8")


def _sent_tools(builder: Any, provider: str, *, vision: bool) -> list[dict[str, Any]]:
    """The ``tools`` a model class passes on to its provider SDK."""
    entry = ModelRegistryEntry(provider=provider, model_id="m", api_key="k", vision=vision)
    model = builder.build(entry, cloud_token=None, llm_logger=LlmCallLogger())
    return model._for_wire((), {"messages": [], "tools": _tools()})[1]["tools"]


@pytest.mark.parametrize(
    ("builder", "provider"),
    [(OpenAILikeBuilder(), "openai_like"), (AnthropicBuilder(), "anthropic")],
)
def test_a_text_only_model_is_handed_the_tools_unchanged(builder, provider):
    tools = _tools()

    sent = _sent_tools(builder, provider, vision=False)

    assert json.dumps(sent, sort_keys=True) == json.dumps(tools, sort_keys=True)


@pytest.mark.parametrize(
    ("builder", "provider"),
    [(OpenAILikeBuilder(), "openai_like"), (AnthropicBuilder(), "anthropic")],
)
def test_a_vision_model_gets_one_line_more_on_read_document_only(builder, provider):
    tools = _tools()

    sent = _sent_tools(builder, provider, vision=True)

    changed = [(a, b) for a, b in zip(tools, sent, strict=True) if a != b]
    assert len(changed) == 1
    before, after = changed[0]
    assert before["function"]["name"] == "read_document"
    assert after["function"]["parameters"] == before["function"]["parameters"]
    first, rest = before["function"]["description"].split("\n", 1)
    assert after["function"]["description"] == f"{first} {VisionToolText.LINE}\n{rest}"
