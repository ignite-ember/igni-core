"""Session mode-state mutators.

Small helpers extracted from :mod:`igni_core.core.session.core`
that flip runtime state without rebuilding the agent:

* :meth:`RuntimeModeCoordinator.set_output_style` — hot-patches
  the main team's ``instructions`` list to swap the ``# Output
  style: ...`` block. The next ``arun`` sees the new tone; no
  team rebuild needed.
* :meth:`RuntimeModeCoordinator.set_permission_mode` — flips the
  live ``PermissionEvaluator`` mode. The evaluator instance is
  shared with the tool-event hook, so the change takes effect
  on the very next tool call.

Both broadcast the corresponding change event to attached
clients (``output_style_changed`` / ``permission_mode_changed``)
so the FE's status chip updates without polling. The
broadcasts are the typed :class:`OutputStyleChangedEvent` /
:class:`PermissionModeChangedEvent` from
:mod:`~igni_core.core.session.schemas`.

The ``# Output style:`` block encoding — the marker prefix and
the empty-body-prune rule — is owned by
:class:`OutputStyleInstructionsPatcher` in this same module.
Callers cross the class boundary; the coordinator composes the
patcher rather than reaching into the team's ``instructions``
list itself.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from igni_core.core.agents.trained_layout import MARKDOWN_LINE
from igni_core.core.config.permission_eval import PermissionEvaluator, PermissionMode
from igni_core.core.config.permission_eval.mode_policy import ModeFloor, ModePolicy
from igni_core.core.config.schemas.permissions import PermissionsConfig
from igni_core.core.output_styles import OutputStyle
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.user_modes import UserModes
from igni_core.core.session.broadcast import BroadcastBus
from igni_core.core.session.output_style_selection import OutputStyleSelection
from igni_core.core.session.schemas import (
    OutputStyleChangedEvent,
    OutputStyleSwitch,
    PermissionModeChangedEvent,
    PermissionModeSwitch,
)

if TYPE_CHECKING:
    from agno.agent import Agent

    from igni_core.core.sandbox_approvals.live_session import LiveSessionPolicy

logger = logging.getLogger(__name__)


class OutputStyleInstructionsPatcher:
    """Owns the ``# Output style: <name>`` block encoding inside a
    team's ``instructions`` list.

    Stateless — one instance per :class:`RuntimeModeCoordinator`
    (composed in ``__init__``). Concentrates the marker prefix
    (``_MARKER_PREFIX``) and the empty-body-prune rule so there
    is exactly one place in the codebase that knows how the
    block is spelled. A future reader (e.g. a status pane that
    shows the active-style body) imports from here.
    """

    _MARKER_PREFIX: ClassVar[str] = "# Output style:"

    def apply(
        self,
        team: Agent | None,
        style_name: str,
        body: str,
        previous: OutputStyle | None = None,
    ) -> None:
        """Replace any existing style block on ``team.instructions``
        with the new one.

        Behaviour:

        * ``team is None`` is a no-op — the style change takes
          effect on the next team build.
        * The existing block (zero or one — only one active style
          at a time) is pruned.
        * If ``body`` is empty, no new block is appended (the
          "silent" style should remove the header rather than
          leave a bare marker line).
        * Otherwise a fresh ``# Output style: <name>\\n\\n<body>``
          block is appended.

        The main agent's list reaches Agno already rendered into one
        string (:class:`TrainedLayout`), where the starting block is a
        ``- `` line among the others rather than an entry of its own.
        There ``previous`` — the style the session had — names the
        block, which is swapped in place, so the prompt reads as a
        fresh build with the new style would.
        """
        if team is None:
            return
        insts = team.instructions
        if not isinstance(insts, list):
            return
        pruned = [
            s for s in insts if not (isinstance(s, str) and s.startswith(self._MARKER_PREFIX))
        ]
        if pruned and self._is_rendered(pruned[0]):
            pruned[0] = self._swap_rendered(pruned[0], style_name, body, previous)
            team.instructions = pruned
            return
        if body:
            pruned.append(self._block(style_name, body))
        team.instructions = pruned

    def _block(self, style_name: str, body: str) -> str:
        return f"{self._MARKER_PREFIX} {style_name}\n\n{body}"

    @staticmethod
    def _is_rendered(first: Any) -> bool:
        return isinstance(first, str) and first.endswith(_RENDERED_TAIL)

    def _swap_rendered(
        self, rendered: str, style_name: str, body: str, previous: OutputStyle | None
    ) -> str:
        new_line = f"- {self._block(style_name, body)}\n" if body else ""
        if previous is not None and previous.body:
            old_line = f"- {self._block(previous.name, previous.body)}\n"
            if old_line in rendered:
                return rendered.replace(old_line, new_line, 1)
        if not new_line:
            return rendered
        cut = rendered.rindex(_RENDERED_TAIL)
        return rendered[:cut] + new_line + rendered[cut:]


#: How :class:`TrainedLayout` closes the instructions it renders.
_RENDERED_TAIL = f"<additional_information>\n- {MARKDOWN_LINE}\n</additional_information>"


@dataclass(frozen=True)
class RuntimeModeDeps:
    """What the mode coordinator reads and writes.

    * ``evaluator_ref`` — the live evaluator; a plugin reload replaces it.
    * ``output_style`` — the session's style selection (never replaced).
    * ``team_ref`` — the main team; compaction, plugin reload and
      MCP rebuild all replace it.
    * ``bus`` — where the change events go.
    * ``permissions`` — the settings the session started with: its
      starting mode and the organisation's mode policy. ``None`` resolves
      the starting mode from the evaluator and applies no policy.
    * ``release_waiting`` — lets the waiting approvals the new mode allows
      go, and returns their ids.
    """

    evaluator_ref: Callable[[], PermissionEvaluator]
    output_style: OutputStyleSelection
    team_ref: Callable[[], Agent | None]
    bus: BroadcastBus
    permissions: PermissionsConfig | None = None
    release_waiting: Callable[[], list[str]] | None = None


class RuntimeModeCoordinator:
    """Owns runtime-state mutations that don't require an agent rebuild."""

    def __init__(self, deps: RuntimeModeDeps) -> None:
        self._deps = deps
        self._patcher = OutputStyleInstructionsPatcher()
        # Recorded once, at session start: the mode the session began in
        # (where ``off`` returns to) and the organisation's mode policy
        # (the floor and ``allow_bypass``).
        perms = deps.permissions
        self._starting_mode = self._resolve_starting_mode(perms)
        policy = perms.mode_policy if perms is not None else None
        self._policy: ModePolicy = policy if isinstance(policy, ModePolicy) else ModePolicy()
        self._release_listeners: list[Callable[[list[str]], None]] = []
        self._change_listeners: list[Callable[[], None]] = []
        #: The mode someone chose for this session; ``None`` while nobody has.
        self._chosen: PermissionMode | None = None
        #: Whether plan mode was entered by a choice here, and the choice it left.
        self._in_plan = False
        self._before_plan: PermissionMode | None = None
        #: Plan mode was entered by the agent, not by a person.
        self._plan_by_agent = False
        #: The agent is moving the session itself (into plan), which no app's set of modes refuses.
        self._agent_moving = False
        self._live: LiveSessionPolicy | None = None

    def on_released(self, listener: Callable[[list[str]], None]) -> None:
        """Tell ``listener`` the ids of approvals a mode change released."""
        self._release_listeners.append(listener)

    def on_changed(self, listener: Callable[[], None]) -> None:
        """Call ``listener`` after every permission mode change."""
        self._change_listeners.append(listener)

    def _resolve_starting_mode(self, perms: PermissionsConfig | None) -> PermissionMode:
        """The mode the session started in — where ``/accept off`` and
        friends return to.

        Resolved once, here, so the answer cannot drift as the mode
        changes: reading :attr:`starting_mode` is a read, not a
        decision that writes what it read.

        A configured mode that is not a mode is named in a warning: a
        setting the user wrote and that never applies is one they
        believe is protecting them. The session starts in the default
        mode instead.
        """
        if perms is None:
            return PermissionMode.DEFAULT
        try:
            return PermissionMode(perms.mode)
        except ValueError:
            logger.warning(
                "configured permission mode %r is not a known mode; starting in %s",
                perms.mode,
                PermissionMode.DEFAULT.value,
            )
            return PermissionMode.DEFAULT

    @property
    def policy(self) -> ModePolicy:
        """The organisation's mode policy in effect now; the one recorded at session start before any was read."""
        limits = ApprovalsInEffect.limits()
        return limits if limits is not None else self._policy

    @property
    def chosen(self) -> PermissionMode | None:
        """The mode someone chose for this session; ``None`` while it follows the policy alone."""
        return self._chosen

    def follow(self, live: LiveSessionPolicy) -> None:
        """Hold this session's choices to ``live``, the VM's policy as it applies to the session."""
        self._live = live

    @property
    def starting_mode(self) -> PermissionMode:
        """The mode this session started in — where ``/accept off`` and
        friends return to.

        Fixed at session start: the mode a session begins in is a fact
        about that session, not a reading of wherever the mode is now.
        """
        return self._starting_mode

    def set_output_style(self, name: str) -> OutputStyleSwitch:
        """Switch the active output style at runtime.

        Returns an :class:`OutputStyleSwitch`: whether the switch was
        refused or changed anything, and the status line for the
        caller (the slash command) to surface. An unknown style name
        is refused, and the refusal lists the names that do exist.
        """
        selection = self._deps.output_style
        clean = (name or "").strip()
        if clean not in selection.styles:
            available = sorted(selection.styles)
            return OutputStyleSwitch(
                refused=True,
                text=(
                    f"Error: unknown output style {clean!r}. "
                    f"Available: {', '.join(available) if available else '(none configured)'}"
                ),
            )
        prev = selection.active
        selection.select(clean)
        self._patcher.apply(
            self._deps.team_ref(),
            clean,
            selection.styles[clean].body,
            previous=selection.styles.get(prev) if prev else None,
        )
        # Broadcast so the FE can show the active style in a status
        # chip (parallel to permission_mode_changed).
        self._deps.bus.emit(OutputStyleChangedEvent(style=clean, previous=prev))
        if prev == clean:
            return OutputStyleSwitch(text=f"Output style already {clean}.")
        return OutputStyleSwitch(changed=True, text=f"Output style: {prev or '(none)'} → {clean}.")

    def set_permission_mode(self, mode: str) -> PermissionModeSwitch:
        """Flip the live ``PermissionEvaluator`` mode (e.g. into or
        out of plan mode) without rebuilding the agent.

        Broadcasts a ``permission_mode_changed`` push so the FE's
        mode badge updates without polling. Returns a
        :class:`PermissionModeSwitch`: whether it was refused or changed
        anything, and the status line for the caller (slash command,
        ``exit_plan_mode`` tool) to surface.
        """
        try:
            new_mode = PermissionMode(mode)
        except ValueError:
            valid = ", ".join(m.value for m in PermissionMode)
            return PermissionModeSwitch(
                refused=True, text=f"Error: unknown permission mode {mode!r}. Valid: {valid}"
            )
        # Every runtime switch — the slash commands, the HITL "accept all
        # edits" flip, ``enter_plan_mode`` and plan approval — arrives here,
        # so this is the one place the organisation's floor and
        # ``allow_bypass: false`` are enforced.
        # The app's set limits what a person picks; the agent's own move into plan is not a pick.
        refusal = self.policy.refusal(new_mode) or (
            None if self._agent_moving else UserModes.refusal(new_mode)
        )
        if refusal is not None:
            return PermissionModeSwitch(refused=True, text=refusal)
        self._choose(new_mode)
        held = self._live.held(new_mode) if self._live is not None else new_mode
        if held is new_mode:
            return self.move(new_mode)
        # Looser than the VM's policy: remembered, and held to the policy while it lasts.
        self.move(held)
        floor = ModePolicy(
            floors=(ModeFloor(mode=held, source=ModePolicy.GROUP),), allow_unchecked=True
        )
        return PermissionModeSwitch(refused=True, text=floor.refusal(new_mode) or "")

    def allowed(self) -> list[PermissionMode]:
        """The modes this session may switch to now: the policy's and the VM's, in enum order."""
        return [mode for mode in PermissionMode if self._permits(mode)]

    def _permits(self, mode: PermissionMode) -> bool:
        if self.policy.refusal(mode) is not None or UserModes.refusal(mode) is not None:
            return False
        return self._live is None or self._live.held(mode) is mode

    def locked_by(self) -> Literal["organisation", "group"] | None:
        """Who limits the modes: ``organisation`` (managed settings), ``group``, or ``None``."""
        policy = self.policy
        sources = [floor.source for floor in policy.floors]
        if not policy.allow_bypass and policy.bypass_source:
            sources.append(policy.bypass_source)
        if any(ModePolicy.MANAGED in source for source in sources):
            return "organisation"
        if sources or UserModes.limits():
            return "group"
        looser = (PermissionMode.BYPASS_PERMISSIONS, PermissionMode.ACCEPT_EDITS)
        if self._live is not None and any(self._live.held(m) is not m for m in looser):
            return "group"
        return None

    def enter_plan(self) -> PermissionModeSwitch:
        """The agent's ``enter_plan_mode``: plan mode, its approval left to the mode it returns to."""
        self._agent_moving = True
        try:
            switch = self.set_permission_mode(PermissionMode.PLAN.value)
        finally:
            self._agent_moving = False
        if switch.changed:
            self._plan_by_agent = True
        return switch

    def leave_plan(self) -> PermissionModeSwitch:
        """Leave plan mode for the mode in effect before it, held to the VM's policy now."""
        back = self._plan_return()
        refusal = self.policy.refusal(back) if back is not None else None
        if refusal is not None:
            return PermissionModeSwitch(refused=True, text=refusal)
        self._chosen = back
        self._in_plan = False
        self._before_plan = None
        self._plan_by_agent = False
        if self._live is None:
            start = self._starting_mode
            fallback = PermissionMode.DEFAULT if start is PermissionMode.PLAN else start
            return self.move(back if back is not None else fallback)
        prev = self._deps.evaluator_ref().session_mode
        new_mode = self._live.settle()
        if prev == new_mode:
            return PermissionModeSwitch(text=f"Permission mode already {new_mode.value}.")
        return PermissionModeSwitch(
            changed=True, text=f"Permission mode: {prev.value} → {new_mode.value}."
        )

    def plan_approved_by_mode(self) -> bool:
        """Whether a plan the agent submitted is approved by the mode it returns to, not a person."""
        if not (self._in_plan and self._plan_by_agent) or self._live is None:
            return False
        returns_to = self._live.held(self._plan_return())
        return returns_to in (PermissionMode.BYPASS_PERMISSIONS, PermissionMode.UNCHECKED)

    def release_allowed(self) -> None:
        """Release the waiting approvals the mode in effect allows, as a mode change would."""
        self._release_waiting()
        self._tell_changed()

    def _choose(self, mode: PermissionMode) -> None:
        """Record ``mode`` as chosen; entering plan remembers the choice it leaves."""
        if mode is PermissionMode.PLAN:
            if not self._in_plan:
                self._before_plan = self._chosen
                self._in_plan = True
                self._plan_by_agent = False
        else:
            self._in_plan = False
            self._before_plan = None
            self._plan_by_agent = False
        self._chosen = mode

    def _plan_return(self) -> PermissionMode | None:
        """The choice leaving plan mode returns to; ``None`` follows the VM's policy alone."""
        evaluator = self._deps.evaluator_ref()
        if self._in_plan:
            back = self._before_plan
        elif evaluator is not None and evaluator.session_mode is PermissionMode.PLAN:
            # In plan mode nobody chose here: the session started in it.
            back = PermissionMode.DEFAULT
        else:
            back = self._chosen
        perms = self._deps.permissions
        configured = perms.configured_mode if perms is not None else None
        if back is PermissionMode.PLAN or (back is None and configured is PermissionMode.PLAN):
            return PermissionMode.DEFAULT
        return back

    def move(self, new_mode: PermissionMode) -> PermissionModeSwitch:
        """Move the live evaluator to ``new_mode`` and tell the windows; records no choice."""
        evaluator = self._deps.evaluator_ref()
        prev = evaluator.session_mode
        evaluator.set_mode(new_mode)
        if prev == new_mode:
            return PermissionModeSwitch(text=f"Permission mode already {new_mode.value}.")
        self._deps.bus.emit(PermissionModeChangedEvent(mode=new_mode, previous=prev))
        self._release_waiting()
        self._tell_changed()
        return PermissionModeSwitch(
            changed=True, text=f"Permission mode: {prev.value} → {new_mode.value}."
        )

    def _tell_changed(self) -> None:
        for listener in self._change_listeners:
            try:
                listener()
            except Exception:  # noqa: BLE001 — the mode changed; a listener's failure is logged
                logger.warning("mode change listener failed", exc_info=True)

    def _release_waiting(self) -> None:
        """Let go of the waiting approvals the new mode allows, and say which."""
        release = self._deps.release_waiting
        released = release() if release is not None else []
        if not released:
            return
        for listener in self._release_listeners:
            try:
                listener(released)
            except Exception:  # noqa: BLE001 — the mode changed; a listener's failure is logged
                logger.warning("release listener failed", exc_info=True)


__all__ = [
    "OutputStyleInstructionsPatcher",
    "RuntimeModeCoordinator",
    "RuntimeModeDeps",
]
