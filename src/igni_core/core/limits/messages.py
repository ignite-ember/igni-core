"""The lines a limit says to the model.

The owner approved these verbatim, one per limit so the model is never
told something untrue. They are the only model-facing text this work
adds. The line for the limit that tripped is delivered as the result of
the tool call that crossed it, followed by :data:`ANSWER_NOW`.
"""

from __future__ import annotations

#: ``{limit}`` is ``limits.max_tool_calls``.
STOPPED_AT_TOOL_CALLS = "Stopped: this turn reached its limit of {limit} tool calls."
#: ``{limit}`` is the effective ``limits.max_turn_seconds``.
STOPPED_AT_TIME = "Stopped: this turn reached its time limit of {limit} seconds."
#: ``{limit}`` is ``limits.max_turn_tokens`` with thousands separators.
STOPPED_AT_TOKENS = "Stopped: this turn reached its limit of {limit} tokens."
#: ``{tool}`` is the repeated tool's name as the model called it.
STOPPED_AT_LOOP = "Stopped: this turn repeated the same call to {tool}."
#: The second line of every stop.
ANSWER_NOW = "Answer now, in this message only."
