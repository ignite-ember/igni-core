"""Measure how much of a coding session's prompt a real Claude endpoint serves from its prompt cache.

Replays one realistic coding session twice against the endpoint you name —
once caching only the system prompt and the tools (what igni did before),
once with igni's rolling conversation breakpoints — and prints, for every
request, the usage the endpoint reported, then each mode's cache-read share
and its input cost against sending everything uncached.

Setup, in a fresh virtualenv::

    python -m venv .venv && . .venv/bin/activate
    pip install "igni-core[anthropic] @ git+https://github.com/ignite-ember/igni-core@feat/prompt-caching"
    curl -fsSLO https://raw.githubusercontent.com/ignite-ember/igni-core/feat/prompt-caching/tools/measure_prompt_cache.py

Run (the key is read from the environment variable you name, never from the
command line, and never printed)::

    export CLAUDE_KEY=...                       # however you hold it
    python measure_prompt_cache.py --base-url https://api.anthropic.com \\
        --api-key-env CLAUDE_KEY --model claude-opus-5-5

    # Claude in Microsoft Foundry: the resource's Anthropic endpoint and the deployment name
    python measure_prompt_cache.py --base-url https://<resource>.services.ai.azure.com/anthropic \\
        --api-key-env FOUNDRY_KEY --model <deployment> --foundry-key-header

Options: ``--ttl 1h`` caches for an hour instead of five minutes; ``--turns N``
(default 5) is how many of the session's turns to replay; ``--yes`` skips the
confirmation; ``--max-output`` (default 256) caps each reply.

What it sends: the same messages in both modes, built the way igni's agent
loop builds them — a system prompt, twenty tool definitions, and for each turn
a question, then the model's tool calls and their results — where each result
is a file from a throwaway project this script writes to a temporary
directory (removed at the end). The session's tool calls are scripted, so both
modes send exactly the same prompts and the comparison is like for like; each
request's reply is capped and not used. Each mode's system prompt starts with
its own random id, so one mode never reads what the other wrote. Every request
goes through igni's own Claude model class (``LoggingClaude``), the code that
places the breakpoints; nothing else is contacted.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: Each turn: its question, then its steps — each the files one model reply reads, several at once in parallel.
SESSION: list[tuple[str, list[list[tuple[str, int]]]]] = [
    ("Why does the login test fail?", [[("auth/login.py", 9000)], [("tests/test_login.py", 6000)],
     [("auth/session.py", 7000), ("auth/tokens.py", 5000)], [("logs/pytest_login.txt", 3000)]]),
    ("Fix it.", [[("auth/login.py", 1200)], [("logs/pytest_login_after.txt", 2500)], [("logs/git_diff.txt", 2000)]]),
    ("Also handle expired tokens.", [[("auth/tokens.py", 5000)], [("auth/tokens.py", 900)],
     [("tests/test_tokens.py", 8000)], [("tests/test_tokens.py", 1000)], [("logs/pytest_all.txt", 12000)]]),
    ("Update the docs.", [[("docs/auth.md", 6000)], [("docs/auth.md", 1500)]]),
    ("Run everything once more and summarise.", [[("logs/pytest_all.txt", 12000)],
     [("logs/git_diff.txt", 4000), ("logs/git_log.txt", 3000)], [("logs/ruff.txt", 1500)]]),
]  # fmt: skip

TOOL_NAMES = [
    "read_file", "write_file", "edit_file", "list_dir", "glob", "grep", "run_shell",
    "run_tests", "git_status", "git_diff", "git_log", "web_fetch", "web_search",
    "todo_write", "ask_user", "spawn_agent", "read_document", "lsp_definition",
    "lsp_references", "notebook_edit",
]  # fmt: skip

SYSTEM_PROMPT = "You are igni, a coding assistant working in the user's project.\n" + "\n".join(
    f"Rule {n}: read the code before you change it, keep each change small, run the tests after it, "
    "and say what you changed and why."
    for n in range(120)
)

#: Published price multipliers on the base input price.
WRITE_MULTIPLIER = {"5m": 1.25, "1h": 2.0}
READ_MULTIPLIER = 0.1


@dataclass
class Usage:
    """One request's usage, as the endpoint reported it."""

    uncached: int
    read: int
    write: int
    output: int

    @property
    def prompt(self) -> int:
        return self.uncached + self.read + self.write


@dataclass
class ModeResult:
    """Every request of one mode."""

    name: str
    ttl: str
    requests: list[Usage] = field(default_factory=list)

    @property
    def prompt(self) -> int:
        return sum(r.prompt for r in self.requests)

    @property
    def read(self) -> int:
        return sum(r.read for r in self.requests)

    @property
    def read_share(self) -> float:
        return self.read / self.prompt if self.prompt else 0.0

    @property
    def relative_cost(self) -> float:
        """Input cost against every prompt token at the base price."""
        cost = sum(
            r.uncached + r.write * WRITE_MULTIPLIER[self.ttl] + r.read * READ_MULTIPLIER
            for r in self.requests
        )
        return cost / self.prompt if self.prompt else 0.0


def write_project(root: Path) -> None:
    """The throwaway project the session's tool calls read."""
    for _question, steps in SESSION:
        for step in steps:
            for target, size in step:
                path = root / target
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.exists() and path.stat().st_size >= size:
                    continue
                line = f"# {target}: line {{n}} of the code or output the tool would return\n"
                text = "".join(line.format(n=n) for n in range(size // len(line) + 1))
                path.write_text(text[:size])


def tool_definitions() -> list[dict[str, Any]]:
    """Twenty tools in Agno's function form, described at the length igni's are."""
    description = (
        "Use it when the task needs it; say what you expect to find before you call it. " * 12
    )
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": f"{name.replace('_', ' ').capitalize()}. {description}",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "description": "The file, command or query it acts on.",
                        }
                    },
                    "required": ["target"],
                },
            },
        }
        for name in TOOL_NAMES
    ]


def requests_of(root: Path, turns: int) -> list[list[Any]]:
    """Every request's messages, in order, as Agno ``Message`` lists."""
    from agno.models.message import Message

    out: list[list[Any]] = []
    history: list[Any] = []
    call = 0
    for n in range(turns):
        question, steps = SESSION[n % len(SESSION)]
        stamp = f"<system-context>Current datetime: 2026-12-05 10:{n:02d}</system-context>\n"
        history.append(Message(role="user", content=stamp + question))
        out.append(list(history))
        for step in steps:
            calls = []
            for target, size in step:
                call += 1
                calls.append((f"toolu_{call:04d}", TOOL_NAMES[call % 7], target, size))
            history.append(
                Message(
                    role="assistant",
                    content="Let me look.",
                    tool_calls=[
                        {
                            "id": cid,
                            "type": "function",
                            "function": {"name": name, "arguments": f'{{"target": "{target}"}}'},
                        }
                        for cid, name, target, _size in calls
                    ],
                )
            )
            for cid, _name, target, size in calls:
                content = (root / target).read_text()[:size]
                history.append(Message(role="tool", tool_call_id=cid, content=content))
            out.append(list(history))
        history.append(Message(role="assistant", content="Here is what I found and changed."))
    return out


def build_model(args: argparse.Namespace, key_env: str, *, conversation: bool) -> Any:
    """igni's Claude model for the endpoint, caching the conversation or not."""
    from igni_core.core.config.llm_call_logger import LlmCallLogger
    from igni_core.core.config.model_entry import ModelRegistryEntry
    from igni_core.core.config.provider_builders import AnthropicBuilder

    entry = ModelRegistryEntry.model_validate(
        {
            "provider": "anthropic",
            "model_id": args.model,
            "url": args.base_url,
            "api_key_env": key_env,
            "max_tokens": args.max_output,
            "timeout": 300,
            "prompt_caching": True,
            "prompt_cache_ttl": args.ttl,
            "effort": "low" if args.low_effort else None,
        }
    )
    model = AnthropicBuilder().build(entry, cloud_token=None, llm_logger=LlmCallLogger())
    model.cache_messages = conversation
    if args.foundry_key_header:
        model.client_params = {
            **(model.client_params or {}),
            "default_headers": {"api-key": os.environ[key_env]},
        }
    return model


async def send(model: Any, system: str, tools: list[dict[str, Any]], messages: list[Any]) -> Usage:
    """One request, built exactly as Agno's ``Claude.ainvoke`` builds it, through igni's client."""
    from agno.utils.models.claude import format_messages

    chat_messages, _system = format_messages(
        messages, append_trailing_user_message=model.append_trailing_user_message
    )
    kwargs = model._prepare_request_kwargs(system, tools=tools, messages=messages)
    reply = await model.get_async_client().messages.create(
        model=model.id, messages=chat_messages, **kwargs
    )
    usage = reply.usage
    return Usage(
        uncached=usage.input_tokens or 0,
        read=getattr(usage, "cache_read_input_tokens", 0) or 0,
        write=getattr(usage, "cache_creation_input_tokens", 0) or 0,
        output=usage.output_tokens or 0,
    )


async def run_mode(
    args: argparse.Namespace, root: Path, *, conversation: bool, name: str
) -> ModeResult:
    model = build_model(args, args.variable_name, conversation=conversation)
    system = f"Session {uuid.uuid4().hex}.\n{SYSTEM_PROMPT}"
    tools = tool_definitions()
    result = ModeResult(name=name, ttl=args.ttl)
    print(f"\n{name}")
    print(f"{'#':>3} {'input':>8} {'cache read':>11} {'cache write':>12} {'output':>7}")
    for n, messages in enumerate(requests_of(root, args.turns), start=1):
        usage = await send(model, system, tools, messages)
        result.requests.append(usage)
        print(
            f"{n:>3} {usage.uncached:>8,} {usage.read:>11,} {usage.write:>12,} {usage.output:>7,}"
        )
    print(
        f"    read from cache: {result.read_share:.1%} of {result.prompt:,} prompt tokens; "
        f"input cost {result.relative_cost:.1%} of uncached"
    )
    return result


def estimate(root: Path, turns: int) -> tuple[int, int]:
    """Requests and prompt tokens (at four characters a token) for one mode."""
    from agno.utils.models.claude import format_messages

    requests = requests_of(root, turns)
    fixed = len(SYSTEM_PROMPT) + len(str(tool_definitions()))
    chars = sum(fixed + len(str(format_messages(messages)[0])) for messages in requests)
    return len(requests), chars // 4


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--base-url",
        required=True,
        help="e.g. https://api.anthropic.com, or a Foundry .../anthropic",
    )
    parser.add_argument(
        "--api-key-env",
        dest="variable_name",
        required=True,
        help="the environment variable that holds the key",
    )
    parser.add_argument(
        "--model", required=True, help="the model id, or the Foundry deployment name"
    )
    parser.add_argument("--ttl", choices=["5m", "1h"], default="5m")
    parser.add_argument("--turns", type=int, default=5)
    parser.add_argument("--max-output", type=int, default=256, help="each reply's max_tokens")
    parser.add_argument(
        "--foundry-key-header", action="store_true", help="also send the key as api-key"
    )
    parser.add_argument(
        "--low-effort", action="store_true", help="ask for low effort, for shorter thinking"
    )
    parser.add_argument("--yes", action="store_true", help="skip the confirmation")
    args = parser.parse_args(argv)
    if args.turns < 1:
        parser.error("--turns must be at least 1")
    return args


async def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    if not os.environ.get(args.variable_name):
        print(f"{args.variable_name} is not set: export the key there first.", file=sys.stderr)
        return 2
    root = Path(tempfile.mkdtemp(prefix="igni-cache-"))
    try:
        write_project(root)
        count, tokens = estimate(root, args.turns)
        print(
            f"{args.model} at {args.base_url}, TTL {args.ttl}: two modes of {count} requests, about "
            f"{tokens:,} prompt tokens each ({2 * tokens:,} in all, most of the second mode's read from "
            f"the cache), and at most {args.max_output} output tokens a request."
        )
        if not args.yes and input("Go ahead? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing sent.")
            return 1
        before = await run_mode(args, root, conversation=False, name="system + tools only (before)")
        after = await run_mode(
            args, root, conversation=True, name="+ rolling conversation breakpoints (after)"
        )
        print(
            f"\nSUMMARY model={args.model} ttl={args.ttl} turns={args.turns} requests={count} "
            f"before: read {before.read_share:.1%} cost {before.relative_cost:.1%} | "
            f"after: read {after.read_share:.1%} cost {after.relative_cost:.1%}"
        )
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
