"""The line a limit says to the model.

The owner approved this text verbatim; it is the only model-facing text
this work adds. It is delivered as the result of the tool call that
crossed the line, so the model reads it as what happened to that call
and answers in the same turn.
"""

from __future__ import annotations

#: What the model is shown when a turn reaches one of its limits.
#: ``{limit}`` is the configured ``limits.max_tool_calls``.
STOPPED_AT_LIMIT = (
    "Stopped: this turn reached its limit of {limit} tool calls.\nAnswer now, in this message only."
)
