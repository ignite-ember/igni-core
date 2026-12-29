"""The approvals policy igni server signs into a VM's pack, and a workflow run's own."""

from __future__ import annotations

import logging
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    ValidationError,
    field_validator,
    model_serializer,
)

from igni_core.core.config.permission_eval.schemas import PermissionRule
from igni_core.core.sandbox_approvals.enums import ApprovalsMode

logger = logging.getLogger(__name__)

#: How long a call the guard stops waits for a client under a policy, by default.
DEFAULT_GUARD_WAIT_SECONDS = 300.0

#: The tiers an ask can be labelled with. An ask is never tier 0: a rule
#: that says 0 labels its asks 1 (``ApprovalTiers``).
TIER_MIN, TIER_MAX = 0, 3

#: How long an ask waits for a person when its tier rule gives no
#: ``ttl_seconds`` and the pack sends asks to DocChain: what an ask published
#: there always had (``backend/docchain_approvals.py``). Without a DocChain
#: project such an ask waits until it is answered, as it always did.
DEFAULT_ASK_TTL_SECONDS = 24 * 60 * 60


class TierRule(BaseModel):
    """One entry of the pack's ``approvals.tiers``: the asks it matches get its tier.

    ``match`` is a permission category (``shell_execute``,
    ``git_destructive``, … — the keys of
    ``PermissionsConfig.CATEGORY_FUNCTIONS``) or a ``Tool`` /
    ``Tool(pattern)`` rule written as the permission rules are.

    ``ttl_seconds`` is how long an ask the rule matches waits for a person
    before it is declined (CORE-7); none takes the default
    (:data:`DEFAULT_ASK_TTL_SECONDS` in a pack that names a DocChain project,
    otherwise no expiry).
    """

    model_config = ConfigDict(frozen=True)

    match: str
    tier: int = Field(ge=TIER_MIN, le=TIER_MAX, strict=True)
    ttl_seconds: int | None = None

    @field_validator("match")
    @classmethod
    def _a_rule(cls, value: str) -> str:
        value = value.strip()
        if PermissionRule.parse(value) is None:
            raise ValueError("expected a permission category, 'Tool' or 'Tool(pattern)'")
        return value

    @field_validator("ttl_seconds", mode="before")
    @classmethod
    def _a_lifetime(cls, value: object) -> int | None:
        """A whole number of seconds, at least 1, or absent; anything else is logged and read as absent.

        Absent, not a refused rule: a rule left out would take its tier with
        it, and with the tier the phone signature it may need.
        """
        if value is None:
            return None
        if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
            return value
        logger.warning(
            "group policy: approvals.tiers ttl_seconds %r is not 1 or more; ignored", value
        )
        return None

    @model_serializer(mode="wrap")
    def _without_an_absent_lifetime(self, handler: SerializerFunctionWrapHandler) -> Any:
        """The rule as the pack wrote it: an absent ``ttl_seconds`` is left out.

        So a pack without one hashes as it did before the field existed, and
        keeps naming its asks alike (``ApprovalsInEffect.policy_etag``).
        """
        dumped = handler(self)
        if isinstance(dumped, dict) and dumped.get("ttl_seconds") is None:
            dumped.pop("ttl_seconds", None)
        return dumped

    @classmethod
    def read_many(cls, value: object) -> tuple[TierRule, ...]:
        """The rules of ``value`` that read, in order; each one that does not is logged and left out.

        Leniently, rule by rule: a tier only labels an ask, so a rule igni
        cannot read must not take the approvals policy down with it — that
        would put the VM back in ``ask`` because of a label.
        """
        if value is None:
            return ()
        if not isinstance(value, list):
            logger.warning("group policy: approvals.tiers is not a list (%r); no tiers", value)
            return ()
        rules: list[TierRule] = []
        for raw in value:
            try:
                rules.append(cls.model_validate(raw))
            except ValidationError as exc:
                logger.warning("group policy: approvals.tiers entry %r ignored: %s", raw, exc)
        return tuple(rules)


class ApprovalsPolicy(BaseModel):
    """The pack's ``approvals`` claim: the policy of the app's or the space's VM."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    mode: ApprovalsMode = ApprovalsMode.ASK
    #: Who set it, for the audit: ``app <id>`` or ``space <id> of app <id>``.
    set_on: str = ""
    #: Seconds a call the guard stops waits for a client; ``None`` waits for ever.
    guard_wait_seconds: float | None = Field(default=DEFAULT_GUARD_WAIT_SECONDS, ge=0)
    #: The ordered rules an ask's risk tier is read from; the first that
    #: matches wins. A label only: it never changes whether a call is asked,
    #: allowed or refused.
    tiers: tuple[TierRule, ...] = ()
    #: From which tier an approval is to be signed on the person's phone.
    #: Each ask keeps it as it was raised, and a published ask tells
    #: DocChain, which refuses an unsigned decision on it from that tier up.
    #: igni's own windows do not enforce it yet (CORE-6).
    require_signed_from_tier: int | None = None
    #: The DocChain project asks are published to, to be decided from
    #: anywhere (``backend/docchain_approvals.py``); none publishes nothing.
    docchain_project: str | None = None
    #: Who decides an ask published to DocChain: igni user ids. None: the
    #: person whose run asked.
    approvers: tuple[str, ...] = ()
    #: An ask nobody here can answer — a scheduled or headless run's, with
    #: no window open — waits for a phone instead of being refused, when
    #: one of those who decide it has one: ``approvers``, else the person
    #: (CORE-8; ``core/approvals/remote.py``).
    #: Needs ``docchain_project``: the phone decides it there.
    remote: bool = False

    @field_validator("tiers", mode="before")
    @classmethod
    def _readable_tiers(cls, value: object) -> tuple[TierRule, ...]:
        if isinstance(value, tuple) and all(isinstance(rule, TierRule) for rule in value):
            return value
        return TierRule.read_many(value)

    @field_validator("require_signed_from_tier", mode="before")
    @classmethod
    def _a_signing_tier(cls, value: object) -> int | None:
        """1 to 3, or absent; anything else is logged and read as absent.

        Absent, not a refused policy: until something enforces it, the value
        must not move the VM's mode.
        """
        if value is None:
            return None
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= TIER_MAX:
            return value
        logger.warning(
            "group policy: approvals.require_signed_from_tier %r is not 1 to 3; ignored", value
        )
        return None

    @field_validator("remote", mode="before")
    @classmethod
    def _on_or_off(cls, value: object) -> bool:
        """``true`` or ``false``; anything else is logged and read as off: such asks are refused, as before."""
        if value is None or isinstance(value, bool):
            return bool(value)
        logger.warning("group policy: approvals.remote %r is not true or false; off", value)
        return False

    @model_serializer(mode="wrap")
    def _without_remote_off(self, handler: SerializerFunctionWrapHandler) -> Any:
        """The section as the pack wrote it: ``remote`` off is left out.

        So a pack without it hashes as it did before the key existed, and
        keeps naming its asks alike (``ApprovalsInEffect.policy_etag``).
        """
        dumped = handler(self)
        if isinstance(dumped, dict) and dumped.get("remote") is False:
            dumped.pop("remote", None)
        return dumped

    @property
    def label(self) -> str:
        """The policy as the audit names it."""
        return f"{self.mode.value}, {self.set_on}" if self.set_on else self.mode.value

    def unlabelled(self) -> ApprovalsPolicy:
        """This policy without what only labels asks or says where they go: what decides a session's mode."""
        return self.model_copy(
            update={
                "tiers": (),
                "require_signed_from_tier": None,
                "docchain_project": None,
                "approvers": (),
                "remote": False,
            }
        )

    @classmethod
    def read(cls, value: object) -> ApprovalsPolicy | None:
        """``value`` as a policy; ``None`` when absent or not one this igni reads."""
        if value is None:
            return None
        try:
            return cls.model_validate(value)
        except ValueError:
            # A newer server's policy: asking, as an igni without it would, is the safe side.
            logger.warning("group policy: approvals %r not understood; asking instead", value)
            return None


class RunApprovals(BaseModel):
    """A workflow run's own policy, held to its VM's."""

    model_config = ConfigDict(frozen=True)

    mode: ApprovalsMode
    run_id: str
    guard_wait_seconds: float | None = DEFAULT_GUARD_WAIT_SECONDS

    @property
    def label(self) -> str:
        """The run's policy as the audit names it."""
        return f"{self.mode.value}, workflow run {self.run_id}"


__all__ = [
    "DEFAULT_ASK_TTL_SECONDS",
    "DEFAULT_GUARD_WAIT_SECONDS",
    "TIER_MAX",
    "TIER_MIN",
    "ApprovalsPolicy",
    "RunApprovals",
    "TierRule",
]
