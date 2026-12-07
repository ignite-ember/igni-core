"""A workflow ``agent()`` call's ``schema``, as the provider's own structured output.

Only native structured output is used: the schema goes to the provider as its
response format and the answer is checked against it. A model class Agno would
answer by adding JSON instructions to the prompt is refused instead, since that
is text the model was never trained on (the model contract is frozen).

A schema the provider's structured output does not take is refused before the
call, saying what to change, rather than rewritten: a rewritten schema is a
different request to the model and a different set of answers it may give.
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
    #: Keywords whose value is a subschema, or a list of them.
    _SUBSCHEMAS = frozenset(
        {
            "additionalProperties",
            "items",
            "prefixItems",
            "contains",
            "not",
            "if",
            "then",
            "else",
            "anyOf",
            "allOf",
            "oneOf",
        }
    )
    #: Keywords whose value maps names to subschemas.
    _SUBSCHEMA_MAPS = frozenset(
        {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"}
    )

    def __init__(self, schema: dict[str, Any]) -> None:
        self._schema = schema

    def schema_error(self) -> str:
        """Why the schema is not a JSON Schema, or ``""``."""
        try:
            validators.validator_for(self._schema).check_schema(self._schema)
        except jsonschema_errors.SchemaError as exc:
            return f"schema is not a valid JSON Schema: {exc.message}"
        return ""

    def provider_error(self, model: Any) -> str:
        """Why ``model``'s provider would refuse the schema, or ``""``; the schema is never changed."""
        if not isinstance(model, Claude):
            return ""
        open_objects = self._objects(self._schema, "#")
        if not open_objects:
            return ""
        return (
            "schema refused before the call: Claude's structured output needs "
            '"additionalProperties": false on every object in the schema; it is missing at '
            + ", ".join(open_objects)
        )

    @classmethod
    def _objects(cls, schema: Any, path: str) -> list[str]:
        """The paths of the object schemas in ``schema`` without ``additionalProperties: false``."""
        if isinstance(schema, list):
            return [
                found
                for index, item in enumerate(schema)
                for found in cls._objects(item, f"{path}/{index}")
            ]
        if not isinstance(schema, dict):
            return []
        found: list[str] = []
        if cls._is_object(schema) and schema.get("additionalProperties") is not False:
            found.append(path)
        for key, sub in schema.items():
            if key in cls._SUBSCHEMAS:
                found += cls._objects(sub, f"{path}/{key}")
            elif key in cls._SUBSCHEMA_MAPS and isinstance(sub, dict):
                for name, item in sub.items():
                    found += cls._objects(item, f"{path}/{key}/{cls._pointer(name)}")
        return found

    @staticmethod
    def _is_object(schema: dict[str, Any]) -> bool:
        """Whether ``schema`` describes an object."""
        kind = schema.get("type")
        if kind == "object" or (isinstance(kind, list) and "object" in kind):
            return True
        return kind is None and "properties" in schema

    @staticmethod
    def _pointer(name: str) -> str:
        """``name`` as one JSON Pointer segment."""
        return str(name).replace("~", "~0").replace("/", "~1")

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
