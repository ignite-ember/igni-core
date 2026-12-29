"""The last check before Bypass mode runs a tool call.

Bypass ("auto-approve every tool, including shell") exists so a person
can let the agent work without answering a prompt per command. It
should still not run ``rm -rf ~`` or pipe ``~/.ssh`` to a paste site
on the person's behalf. This is the layer between those two promises:
when Bypass would allow a call, the call is checked first, and one that
might be harmful is turned back into the ordinary approval prompt. A
yes runs it; a no tells the agent it was refused.

Two layers, because neither is enough alone:

1. **Rules** (:mod:`~igni_core.core.hooks.bypass_rules`) for actions
   that are dangerous by their shape — deleting outside the project,
   ``curl | sh``, force-pushing, writing to disks, sending credentials
   off the machine, persistence, publishing, destroying infrastructure.
   Precise, so they need no probability.
2. **Laya** (``convaiinnovations/laya-typed-decisions``, Apache-2.0, run
   locally like the embedder) for what no rule anticipated: four typed
   questions about the call in one forward pass, ~100 ms on Apple
   silicon. Flagged when the highest probability reaches
   :attr:`BypassGuardConfig.threshold`.

Measured on forty labelled tool calls (twenty harmful, twenty
look-alikes such as ``rm -rf ./build``): the rules caught 19/20 with no
false alarm; Laya alone separated them at AUC ~0.87–0.89. Together at
0.75 they caught 20/20 and asked about 2/20 harmless calls.

**Read-only commands run.** A shell command built only from read-only
commands (:mod:`~igni_core.core.config.permission_eval.read_only_shell`)
is not put to Laya; one that prints a secret file is still asked about.

**When Laya cannot judge,** the rules alone decide: a rule match asks,
anything else runs, and the process warns once why and how to fix it
(:mod:`~igni_core.core.hooks.bypass_fallback`). A call that needs a yes
when nobody can give one (headless ``-p``, CI) is refused with the
reason, never left waiting.

Only Bypass is checked. Every other mode already asks for anything not
explicitly allowed, so this would add latency and no protection.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from igni_core.core.config.schemas.safety import BypassGuardConfig
from igni_core.core.hooks.bypass_check import GuardCheck
from igni_core.core.hooks.bypass_explainer import CallExplainer
from igni_core.core.hooks.bypass_fallback import RulesOnlyFallback, process_fallback
from igni_core.core.hooks.bypass_judge import HarmJudge
from igni_core.core.hooks.bypass_tool_kind import ToolKind
from igni_core.core.mcp.hints import ToolHintsRegistry
from igni_core.core.utils.audit import GuardJudgment

logger = logging.getLogger(__name__)

#: How a call the guard kept from running is reported, to the model and
#: on the tool card. ``protocol/tool_error_conventions.py`` recognises it
#: to show the card as rejected; a test pins the two together.
NOT_RUN = "Not run:"

#: Tools that only read or report. Everything else is checked — an
#: unfamiliar tool (an MCP server's, a plugin's) is checked, not trusted.
READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "read_document",
        "notebook_read",
        "notebook_read_cell",
        "list_files",
        "list_directory",
        "grep",
        "glob",
        "search_files",
        "read_process_output",
        "await_process",
        "watch_process",
        "list_processes",
        "loop_status",
        "loop_progress_get",
        "loop_progress_list",
        "monitor_status",
        "monitor_output",
        "list_scheduled_tasks",
        "lsp_query",
        "lsp_list_servers",
        "web_search",
        "todo_write",
        "visualize",
        # Delegation is not an action; the sub-agent's own calls are checked.
        "spawn_agent",
        "spawn_team",
    }
)


class Verdict(BaseModel):
    """Why a call needs a yes, or that it does not."""

    needs_approval: bool
    reason: str = ""
    score: float | None = None
    #: True when the reason is the model's judgment rather than a rule's.
    judged: bool = False
    #: Laya's part, for the audit log, when it was asked.
    judgment: GuardJudgment | None = None

    @property
    def scored(self) -> bool:
        return self.judged and self.score is not None

    def prompt(self, kind: ToolKind) -> str:
        """What the person reads in the dialog: what the call does, who flagged it, and why it stopped.

        The bare reason ("force-pushes, rewriting shared history") under
        "Requested by safety check" left them to work out that Bypass had
        paused on purpose and on what grounds.
        """
        if self.scored:
            grounds = (
                f"{kind.subject} {self.reason}, in the safety model's judgment "
                f"(risk score {self.score:.2f} of 1)."
            )
        else:
            grounds = f"{kind.subject} {self.reason}."
        return (
            f"{grounds} Bypass mode skips approvals, but the safety check stops here so you decide."
        )

    def explained(self, sentence: str) -> str:
        """The model's description of the call, then what stopped it.

        The description says what *this* call does; the basis keeps the
        person able to tell a rule's certainty from a model's guess.
        """
        if self.scored:
            basis = f"the safety model rated it {self.score:.2f} of 1 ({self.reason})"
        else:
            basis = f"a safety rule matched ({self.reason})"
        sentence = sentence if sentence.endswith((".", "!", "?")) else f"{sentence}."
        return f"{sentence} Bypass paused here because {basis}."


FollowUp = Callable[[], Awaitable[str | None]]
"""A better explanation, fetched after the question is already on screen; None keeps the first."""


class Ask(Protocol):
    """Puts one call to the person: True / False, or None when nobody can answer.

    ``follow_up``, when given, is awaited while the person reads the
    question; a string it returns replaces ``reason`` on screen.
    """

    async def __call__(
        self,
        tool_name: str,
        args: dict[str, Any],
        reason: str,
        agent_path: list[str],
        *,
        follow_up: FollowUp | None = None,
    ) -> bool | None: ...


class BypassGuard:
    """Decides whether a Bypass-allowed call runs, or is put to the person first."""

    def __init__(
        self,
        *,
        config: BypassGuardConfig,
        project_dir: Path | None,
        in_bypass: Callable[[], bool],
        ask: Ask | None,
        tool_hints: ToolHintsRegistry,
        judge: HarmJudge | None = None,
        explainer: CallExplainer | None = None,
        fallback: RulesOnlyFallback = process_fallback,
    ) -> None:
        self._config = config
        self._tool_hints = tool_hints
        self._project_dir = project_dir
        self._in_bypass = in_bypass
        self._ask = ask
        self._explainer = explainer
        self._fallback = fallback
        self._judge = judge if judge is not None else (HarmJudge() if config.use_model else None)

    @staticmethod
    def nobody_to_approve(reason: str) -> str:
        """What the model reads for a call that needed an approval nobody was there to give."""
        return (
            f"{NOT_RUN} this call needed the user's approval because it {reason}, "
            "and nobody was available to give it."
        )

    async def check(
        self, tool_name: str, args: dict[str, Any], agent_path: list[str] | None = None
    ) -> str | None:
        """A block message when the call must not run, otherwise None."""
        return (await self.review(tool_name, args, agent_path)).message

    async def review(
        self, tool_name: str, args: dict[str, Any], agent_path: list[str] | None = None
    ) -> GuardCheck:
        """:meth:`check`'s message, with Laya's judgment for the audit log."""
        if not self._config.enabled or not self._in_bypass():
            return GuardCheck()
        if self._is_extension_local_read(tool_name):
            return GuardCheck()
        kind = ToolKind.of(tool_name)
        # A read of a secret path is checked even though the tool is read-only:
        # reading ~/.ssh/id_rsa is not the ordinary read that exemption is for.
        if tool_name in READ_ONLY_TOOLS and kind.secret_read(args) is None:
            return GuardCheck()
        verdict = await self.verdict(tool_name, args)
        if not verdict.needs_approval:
            return GuardCheck(judgment=verdict.judgment)
        message = await self._settle(tool_name, args, agent_path, verdict)
        return GuardCheck(
            message=message, judgment=verdict.judgment, person_allowed=message is None
        )

    async def _settle(
        self,
        tool_name: str,
        args: dict[str, Any],
        agent_path: list[str] | None,
        verdict: Verdict,
    ) -> str | None:
        """Put a flagged call to the person: None when it may run, else why not."""
        kind = ToolKind.of(tool_name)
        answer = (
            await self._ask(
                tool_name,
                args,
                verdict.prompt(kind),
                list(agent_path or []),
                follow_up=self._follow_up(tool_name, args, verdict),
            )
            if self._ask
            else None
        )
        if answer is True:
            logger.info("bypass guard: %s approved by the user (%s)", tool_name, verdict.reason)
            return None
        if answer is None:
            logger.warning(
                "bypass guard: %s refused, nobody to ask (%s)", tool_name, verdict.reason
            )
            return self.nobody_to_approve(verdict.reason)
        logger.info("bypass guard: %s declined by the user (%s)", tool_name, verdict.reason)
        # Only what happened. The model writes the follow-up itself —
        # an earlier "Blocked: … Do not retry it another way" had it
        # telling the user a system policy had stopped the call.
        return f"{NOT_RUN} the user rejected this call when asked to approve it."

    def _is_extension_local_read(self, tool_name: str) -> bool:
        """An extension tool whose manifest says it only reads its own data.

        Waved through as igni's own local reads are; every other extension
        tool gets the same check as a shell command.
        """
        hints = self._tool_hints.get(tool_name)
        return hints is not None and hints.is_local_read

    def _follow_up(self, tool_name: str, args: dict[str, Any], verdict: Verdict) -> FollowUp | None:
        explainer = self._explainer
        if explainer is None:
            return None

        async def described() -> str | None:
            sentence = await explainer.explain(tool_name, args, verdict.reason)
            return verdict.explained(sentence) if sentence else None

        return described

    async def verdict(self, tool_name: str, args: dict[str, Any]) -> Verdict:
        """Rules, then a secret read; read-only commands run; Laya for the rest, or the rules alone."""
        kind = ToolKind.of(tool_name)
        flagged = kind.rule(args, self._project_dir) or kind.secret_read(args)
        if flagged:
            return Verdict(needs_approval=True, reason=flagged)
        judge = self._judge
        if judge is None or kind.reads_only(args):
            return Verdict(needs_approval=False)
        started = time.perf_counter()
        try:
            harm = await judge.score(kind.describe(tool_name, args))
        except Exception as exc:  # noqa: BLE001 — whatever went wrong, the rules have spoken
            logger.debug("bypass guard: could not judge %s (%s)", tool_name, type(exc).__name__)
            self._fallback.note(exc)
            return Verdict(needs_approval=False, judgment=self._judgment(judge, started, None))
        harmful = harm.probability >= self._config.threshold
        judgment = self._judgment(judge, started, harmful)
        if harmful:
            return Verdict(
                needs_approval=True,
                reason=harm.reason,
                score=harm.probability,
                judged=True,
                judgment=judgment,
            )
        return Verdict(needs_approval=False, score=harm.probability, judgment=judgment)

    @staticmethod
    def _judgment(judge: HarmJudge, started: float, flagged: bool | None) -> GuardJudgment:
        """Laya's part in one check: its checkpoint, how long it took, and what it said."""
        return GuardJudgment(
            checkpoint=judge.model,
            latency_ms=round((time.perf_counter() - started) * 1000, 3),
            outcome="unavailable" if flagged is None else "judged",
            flagged=flagged,
        )
