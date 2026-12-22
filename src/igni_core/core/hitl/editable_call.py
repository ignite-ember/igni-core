"""Whether a paused tool call may be edited before it is approved, and whether an edit holds."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from typing import Any, ClassVar

from agno.run.requirement import RunRequirement
from agno.tools.function import Function
from agno.tools.toolkit import Toolkit
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from igni_core.core.config.permission_eval.schemas import PermissionDecision

logger = logging.getLogger(__name__)


class EditableCall:
    """The rules for a person editing a paused call's arguments before approving it.

    A call is editable when it is an agent's own paused tool call (Agno's
    ``RunRequirement``, which runs with the arguments its ``tool_execution``
    holds) and its tool is not one whose arguments are the question itself.
    A single-call question asked from inside a tool hook is not: its call
    runs with the arguments the hook holds, whatever the answer says. An edit holds when it fits the tool's argument schema and
    the permission rules do not refuse the edited call; the call's other
    checks (protected paths, blocked commands, the Bypass guard) run on it as
    it runs.
    """

    #: Tools whose arguments are what the person is asked about, not a request to edit.
    NOT_EDITABLE: ClassVar[frozenset[str]] = frozenset(
        {"exit_plan_mode", "ask_user", "get_user_input"}
    )

    @classmethod
    def editable(cls, requirement: Any) -> bool:
        """Whether the person may edit ``requirement``'s arguments."""
        if not isinstance(requirement, RunRequirement):
            return False
        execution = requirement.tool_execution
        if execution is None:
            return False
        return str(getattr(execution, "tool_name", "") or "") not in cls.NOT_EDITABLE

    @classmethod
    def refusal(
        cls,
        requirement: Any,
        edited_args: Mapping[str, Any],
        team: Any,
        evaluator: Any,
    ) -> str:
        """Why ``edited_args`` may not replace ``requirement``'s arguments, or ``""``."""
        if not cls.editable(requirement):
            return "this request's arguments cannot be edited"
        name = str(requirement.tool_execution.tool_name or "")
        schema = cls.schema_of(team, name)
        if schema is None:
            return f"igni cannot check edited arguments for {name}"
        try:
            error = next(Draft202012Validator(schema).iter_errors(dict(edited_args)), None)
        except SchemaError:
            return f"igni cannot check edited arguments for {name}"
        if error is not None:
            where = "/".join(str(part) for part in error.absolute_path) or "the arguments"
            return f"the edited arguments do not fit {name}: {where}: {error.message}"
        if evaluator is not None:
            outcome = evaluator.evaluate_outcome(name, dict(edited_args))
            if outcome.decision is PermissionDecision.DENY:
                return f"the edited call is refused: {outcome.reason}"
        return ""

    @classmethod
    def schema_of(cls, team: Any, name: str) -> dict[str, Any] | None:
        """The JSON Schema of tool ``name``'s arguments, from the team or its members."""
        for function in cls._functions(team, set()):
            if function.name != name:
                continue
            parameters = function.parameters or {}
            if parameters.get("properties") or function.entrypoint is None:
                return dict(parameters)
            try:
                return dict(Function.from_callable(function.entrypoint).parameters)
            except Exception:  # noqa: BLE001 — a tool igni cannot describe is not editable
                logger.debug("no argument schema for %s", name, exc_info=True)
                return None
        return None

    @classmethod
    def _functions(cls, holder: Any, seen: set[int]) -> Iterator[Function]:
        """Every tool function ``holder`` and its members carry."""
        if holder is None or id(holder) in seen:
            return
        seen.add(id(holder))
        for item in getattr(holder, "tools", None) or []:
            if isinstance(item, Function):
                yield item
            elif isinstance(item, Toolkit):
                yield from {**item.functions, **item.async_functions}.values()
        for member in getattr(holder, "members", None) or []:
            yield from cls._functions(member, seen)


__all__ = ["EditableCall"]
