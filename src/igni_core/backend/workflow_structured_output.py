"""A workflow ``agent()`` call's ``schema``, as the provider's own structured output.

Only native structured output is used: the schema goes to the provider as its
response format and the answer is checked against it. A model class Agno would
answer by adding JSON instructions to the prompt is refused instead, since that
is text the model was never trained on (the model contract is frozen).
"""

from __future__ import annotations

import json
from typing import Any

from agno.models.anthropic import Claude
from agno.models.openai import OpenAIChat
from jsonschema import exceptions as jsonschema_errors
from jsonschema import validators
from pydantic import BaseModel

from igni_core.backend.schemas_workflows import StructuredAnswer


class StructuredOutput:
    """One call's JSON Schema: its provider format, and the check of the answer."""

    #: The name OpenAI-style providers ask the response format to carry.
    FORMAT_NAME = "workflow_result"

    def __init__(self, schema: dict[str, Any]) -> None:
        self._schema = schema

    def schema_error(self) -> str:
        """Why the schema is not a JSON Schema, or ``""``."""
        try:
            validators.validator_for(self._schema).check_schema(self._schema)
        except jsonschema_errors.SchemaError as exc:
            return f"schema is not a valid JSON Schema: {exc.message}"
        return ""

    def response_format(self, model: Any) -> dict[str, Any] | None:
        """The format ``model``'s provider enforces, or ``None`` when it has no native one."""
        if not getattr(model, "supports_native_structured_outputs", False):
            return None
        if isinstance(model, Claude):
            return {"type": "json_schema", "schema": self._schema}
        if isinstance(model, OpenAIChat):
            return {
                "type": "json_schema",
                "json_schema": {"name": self.FORMAT_NAME, "schema": self._schema},
            }
        return None

    @staticmethod
    def unsupported(model: Any) -> str:
        """The refusal for a model with no native structured output."""
        model_id = getattr(model, "id", "") or type(model).__name__
        return (
            f"the model connection for this agent ({model_id}) does not support "
            "structured output; call agent() without schema"
        )

    def checked(self, content: Any) -> StructuredAnswer:
        """``content`` parsed and matched against the schema."""
        value = content
        if isinstance(content, BaseModel):
            value = content.model_dump(mode="json")
        elif isinstance(content, str):
            try:
                value = json.loads(content)
            except json.JSONDecodeError as exc:
                return StructuredAnswer(error=f"the answer is not JSON: {exc.msg}")
        validator = validators.validator_for(self._schema)(self._schema)
        problem = jsonschema_errors.best_match(validator.iter_errors(value))
        if problem is not None:
            where = "/".join(str(part) for part in problem.absolute_path) or "the answer"
            return StructuredAnswer(
                error=f"the answer does not match the schema at {where}: {problem.message}"
            )
        return StructuredAnswer(value=value)


__all__ = ["StructuredOutput"]
