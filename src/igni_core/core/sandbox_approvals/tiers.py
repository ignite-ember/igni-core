"""The risk tier an ask is labelled with, read from the group pack's ``approvals.tiers``.

A tier is a label on an ask, never a decision: whether a call is asked,
allowed or refused is the permission pipeline's alone, decided before any
tier is read. The tier says how much the ask matters to whoever answers it
(and, later, whether the answer must be signed on a phone).

The rules are tried in order and the first that matches wins. A rule
matches as the permission rules do — :meth:`PermissionRule.matches`,
friendly names included, so ``Bash(rm *)`` matches ``run_shell_command`` —
or names a permission category, which matches whatever that category
governs (``PermissionsConfig.CATEGORY_FUNCTIONS``). An ask no rule
matches is tier 1, and so is an ask whose rule says 0: an ask is never
tier 0.

The rule that gives an ask its tier may also give it a lifetime,
``ttl_seconds``: how long the ask waits for a person before it is declined
(CORE-7, :class:`~igni_core.core.approvals.ask_stamp.AskStamp`).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

from igni_core.core.config.permission_eval.schemas import PermissionRule
from igni_core.core.config.schemas.permissions import PermissionsConfig
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy, TierRule

logger = logging.getLogger(__name__)


class ApprovalTiers:
    """The pack's tier rules, each read into the permission rules it stands for."""

    #: The tier of an ask no rule matches, and the lowest an ask can have.
    DEFAULT: ClassVar[int] = 1

    def __init__(self, rules: Sequence[TierRule]) -> None:
        self._rules = [(rule, self._permission_rules(rule.match)) for rule in rules]

    @classmethod
    def of(cls, policy: ApprovalsPolicy | None) -> ApprovalTiers:
        """The tiers ``policy`` sets; none without one."""
        return cls(policy.tiers if policy is not None else ())

    def rule_for(self, tool_name: str, tool_args: Mapping[str, Any]) -> TierRule | None:
        """The first rule that matches an ask about calling ``tool_name`` with ``tool_args``; none when none does."""
        args = dict(tool_args)
        for rule, matchers in self._rules:
            if any(matcher.matches(tool_name, args) for matcher in matchers):
                return rule
        return None

    def tier_of(self, tool_name: str, tool_args: Mapping[str, Any]) -> int:
        """The tier of an ask about calling ``tool_name`` with ``tool_args``."""
        rule = self.rule_for(tool_name, tool_args)
        if rule is None:
            return self.DEFAULT
        if rule.tier < self.DEFAULT:
            logger.debug(
                "approvals tier rule %r says %d for %s; an ask is tier %d at least",
                rule.match,
                rule.tier,
                tool_name,
                self.DEFAULT,
            )
            return self.DEFAULT
        return rule.tier

    def ttl_of(self, tool_name: str, tool_args: Mapping[str, Any]) -> int | None:
        """How long the ask waits for a person, as the rule that gives its tier says; none when it says nothing."""
        rule = self.rule_for(tool_name, tool_args)
        return rule.ttl_seconds if rule is not None else None

    @staticmethod
    def _permission_rules(match: str) -> list[PermissionRule]:
        """What ``match`` stands for: its category's rules, or itself as a rule."""
        category = PermissionsConfig.CATEGORY_FUNCTIONS.get(match)
        return PermissionRule.parse_many(list(category) if category is not None else [match])


__all__ = ["ApprovalTiers"]
