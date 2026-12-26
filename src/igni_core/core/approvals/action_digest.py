"""The digest that names the exact call an approval approves.

An ask carries it from the moment it is raised, and the call is held to it
just before it runs: a call whose arguments changed after the person said
yes digests differently and is refused (``core/approvals/approved_actions.py``).

The digest is the lowercase hex SHA-256 of the RFC 8785 (JCS) canonical JSON
of ``{"tool": <tool name>, "input": <tool input>}``. JCS fixes key order,
whitespace, string escapes and number formatting (ECMAScript's), so anyone
holding the same tool name and arguments computes the same digest, in any
language. The canonical form comes from the ``rfc8785`` package rather than
from ``json.dumps``, whose float formatting is Python's, not JCS's.

JCS takes I-JSON (RFC 7493): its numbers are IEEE 754 doubles. A tool input
can hold what I-JSON cannot — an integer beyond 2^53 - 1, or a NaN or an
infinity that Python's JSON reader accepts — and JCS refuses those. Such a
value is written as its decimal text (``"NaN"``, ``"Infinity"``,
``"-Infinity"`` for the non-finite ones) and its JSON Pointer is listed,
sorted, under ``outside_i_json`` beside ``tool`` and ``input``, so the
integer ``2**60`` and the string ``"1152921504606846976"`` still digest
differently. An input within I-JSON, which is every input a model writes in
practice, has no such key: its digest is exactly the one stated above.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from typing import Any, ClassVar

import rfc8785
from pydantic import BaseModel
from pydantic_core import to_jsonable_python


class _Preimage(BaseModel):
    """What is canonicalised and hashed."""

    tool: str
    input: dict[str, Any]
    #: The JSON Pointers of the values I-JSON could not hold, sorted; absent when none.
    outside_i_json: list[str] | None = None


class ActionDigest:
    """The SHA-256 of a call's RFC 8785 canonical JSON (see the module docstring)."""

    #: The largest integer an IEEE 754 double holds exactly, and so I-JSON.
    SAFE_INTEGER: ClassVar[int] = 2**53 - 1

    @classmethod
    def of(cls, tool_name: str, tool_input: Mapping[str, Any] | None) -> str:
        """The digest of calling ``tool_name`` with ``tool_input``.

        The input is read as the JSON it is sent as: a tuple is an array, a
        date its ISO text, a key its string. A value with no JSON form is
        read as its ``str``.
        """
        outside: list[str] = []
        jsonable = to_jsonable_python(dict(tool_input or {}), fallback=str)
        preimage = _Preimage(
            tool=tool_name,
            input=cls._within_i_json(jsonable, "", outside),
            outside_i_json=sorted(outside) or None,
        )
        canonical = rfc8785.dumps(preimage.model_dump(exclude_none=True))
        return hashlib.sha256(canonical).hexdigest()

    @classmethod
    def _within_i_json(cls, value: Any, pointer: str, outside: list[str]) -> Any:
        """``value`` with every number I-JSON cannot hold written as text, its pointer noted."""
        if isinstance(value, bool) or value is None or isinstance(value, str):
            return value
        if isinstance(value, int):
            if abs(value) <= cls.SAFE_INTEGER:
                return value
            outside.append(pointer)
            return str(value)
        if isinstance(value, float):
            if math.isfinite(value):
                return value
            outside.append(pointer)
            return json.dumps(value)
        if isinstance(value, dict):
            return {
                key: cls._within_i_json(item, f"{pointer}/{cls._escaped(key)}", outside)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [
                cls._within_i_json(item, f"{pointer}/{index}", outside)
                for index, item in enumerate(value)
            ]
        return value

    @staticmethod
    def _escaped(key: str) -> str:
        """``key`` as one JSON Pointer reference token (RFC 6901)."""
        return key.replace("~", "~0").replace("/", "~1")


__all__ = ["ActionDigest"]
