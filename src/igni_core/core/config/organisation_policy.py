"""``OrganisationPolicy`` — reads the organisation's mode limits and the VM's approvals policy afresh."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from igni_core.core.auth.schemas import JwtClaims
from igni_core.core.config.group_policy.cache import GroupPolicyCache
from igni_core.core.config.group_policy.layout import GroupPolicyLayout
from igni_core.core.config.group_policy.trust import PackTrust
from igni_core.core.config.live_group_settings import LiveGroupSettings
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.organisation_tiers import OrganisationTiers
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.user_modes import UserModes
from igni_core.core.workspace_access.in_effect import WorkspaceAccessInEffect
from igni_core.core.workspace_access.schemas import WorkspaceAccess

if TYPE_CHECKING:
    from igni_core.core.config.group_policy.pack import GroupPolicyPack
    from igni_core.core.config.group_policy.signed_store import StoredPackRead
    from igni_core.core.config.settings import Settings

logger = logging.getLogger(__name__)


class OrganisationPolicy:
    """Puts in effect what the managed file and the stored pack say now, verified for whoever is signed in now.

    A read of disk only: no network, and nothing derived from the pack is
    rebuilt. The pack's settings (its rules, limits and safety lists) go in
    effect in every live session first, and only then the mode: a mode that
    lets calls run must not hold a moment before the rules that deny some.
    A pack that is gone or does not verify (nobody signed in yet, another
    person's, edited) is no pack, so the VM asks until one does; the rules
    read last stay until igni server signs others, or that there are none.
    A read that fails keeps the policy read last, as an unreachable server
    keeps the cached group.
    """

    @classmethod
    def refresh(cls, settings: Settings) -> None:
        """Read the organisation's tiers now and publish them; never raises."""
        try:
            read = cls._stored_read(settings)
            if read.status in ("applied", "absent"):
                LiveGroupSettings.put_in_effect(read.pack, settings)
            organisation = OrganisationTiers(
                managed_path_provider=ManagedPolicySource.platform_path,
                group_policy_fetcher=lambda: cls._verified_pack(settings),
            )
            expects_pack = PackTrust.from_settings(settings).expects_pack
            ApprovalsInEffect.publish(
                organisation.approvals_policy(),
                organisation.mode_policy(expects_pack=expects_pack),
                etag=organisation.pack_etag(),
            )
            LiveGroupSettings.settle_modes()
            UserModes.set(organisation.user_modes())
            WorkspaceAccessInEffect.grant(cls._workspace_access(settings))
        except Exception as exc:  # noqa: BLE001 — a read that failed keeps what was read last
            logger.warning(
                "the organisation's policy could not be read (%s); keeping the policy read last",
                exc,
            )
            limits = ApprovalsInEffect.limits()
            if limits is not None:
                # What cannot be read allows nothing new: unchecked closes.
                limits = limits.model_copy(update={"allow_unchecked": False})
            ApprovalsInEffect.publish(
                ApprovalsInEffect.vm(), limits, etag=ApprovalsInEffect.pack_etag()
            )

    @classmethod
    def _workspace_access(cls, settings: Settings) -> WorkspaceAccess | None:
        """The VM profile's terminal and files; ``None`` on a person's computer and before the server answered.

        An igni server older than the two values signs neither. A person
        then keeps both, as before them; an app's people keep the files.
        """
        if not WorkspaceAccessInEffect.governed():
            return None
        read = cls._stored_read(settings)
        if read.status not in ("applied", "absent"):
            return None
        return read.workspace or WorkspaceAccess(
            terminal=cls._a_person_is_signed_in(settings), files=True
        )

    @staticmethod
    def _a_person_is_signed_in(settings: Settings) -> bool:
        """The stored token is a person's, expired or not; one that names no kind is from before apps had any."""
        token = PackTrust.from_settings(settings).session.token
        claims = JwtClaims.decode(token) if token else None
        return claims is not None and claims.kind in (None, "person")

    @classmethod
    def _verified_pack(cls, settings: Settings) -> GroupPolicyPack | None:
        """The stored pack, if it verifies for whoever is signed in now; raises when it is there but unreadable."""
        read = cls._stored_read(settings)
        return read.pack if read.status == "applied" else None

    @staticmethod
    def _stored_read(settings: Settings) -> StoredPackRead:
        """What the stored pack says, verified; raises when it is there but unreadable."""
        cache = GroupPolicyCache.for_data_dir(settings.storage.data_dir)
        read = cache.verified_pack(PackTrust.from_settings(settings))
        if read.status == "missing":
            stored = GroupPolicyLayout.for_data_dir(settings.storage.data_dir).file(
                GroupPolicyLayout.SIGNED_PACK_FILE
            )
            if stored.exists():
                raise OSError(f"the stored pack {stored} could not be read")
        return read


__all__ = ["OrganisationPolicy"]
