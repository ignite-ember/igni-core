"""``LiveGroupSettings`` — a running session's settings, kept in step with its group's pack."""

from __future__ import annotations

import logging
import weakref
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, ClassVar

from pydantic import BaseModel

from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.config.settings_source import SettingsSource

if TYPE_CHECKING:
    from igni_core.core.config.group_policy.pack import GroupPolicyPack
    from igni_core.core.config.schemas.permissions import PermissionsConfig
    from igni_core.core.config.settings import Settings

logger = logging.getLogger(__name__)


class LiveGroupSettings:
    """One live session's share of the group's ``settings``: what its agents may do and spend.

    A session's settings are merged once, when it starts, and a cloud VM's
    first session starts before the VM has its token: the pack, with its
    allow, ask and deny rules, came after. Every read of the stored pack
    (:class:`~igni_core.core.config.organisation_policy.OrganisationPolicy`)
    now puts its settings in effect in every session of the process.

    The merge is the one a start runs, over the same files and command-line
    flags, so a rule the pack dropped is gone and the person's own stands.
    Only the blocks in :attr:`BLOCKS` are taken, in place, because what
    decides a call holds them by reference; where igni stores things, whom it
    talks to and the models are read at the next start.
    """

    #: The blocks that decide what an agent may do and what a turn may spend.
    BLOCKS: ClassVar[tuple[str, ...]] = (
        "permissions",
        "safety",
        "limits",
        "guardrails",
        "orchestration",
        "network",
    )
    _live: ClassVar[weakref.WeakSet[LiveGroupSettings]] = weakref.WeakSet()

    def __init__(
        self,
        settings: Callable[[], Settings],
        on_change: Callable[[], None],
        on_mode: Callable[[], object],
    ) -> None:
        """
        Args:
            settings: The session's settings now; a trust change replaces them.
            on_change: Told after the settings took a changed pack.
            on_mode: Told when the mode they ask for changed, once the
                organisation's limits that came with it are in effect.
        """
        self._settings = settings
        self._on_change = on_change
        self._on_mode = on_mode
        self._mode_owed = False

    @classmethod
    def watch(cls, live: LiveGroupSettings) -> None:
        """Keep ``live`` in step with the pack from now on."""
        cls._live.add(live)

    @classmethod
    def unwatch(cls, live: LiveGroupSettings) -> None:
        """Stop changing ``live``: its session was shut down."""
        cls._live.discard(live)

    @classmethod
    def put_in_effect(cls, pack: GroupPolicyPack | None, settings: Settings) -> None:
        """Merge ``pack``'s settings into every live session's, and into ``settings``.

        Every session is tried; the first failure is raised after, so the
        caller does not loosen a mode whose rules did not load.
        """
        failure: Exception | None = None
        for live in list(cls._live):
            try:
                live._follow(pack)
            except Exception as exc:  # noqa: BLE001 — raised below, once every session was tried
                logger.error("a session could not take its group's settings: %s", exc)
                failure = failure or exc
        if failure is not None:
            raise failure
        # The process's own, which sessions made later are copied from.
        cls._merge(pack, settings)

    @classmethod
    def settle_modes(cls) -> None:
        """Move the sessions whose settings now ask for another mode, within the limits in effect."""
        for live in list(cls._live):
            if live._mode_owed:
                live._mode_owed = False
                live._on_mode()

    def _follow(self, pack: GroupPolicyPack | None) -> None:
        settings = self._settings()
        source = getattr(settings, "source", None)
        configured = settings.permissions.configured_mode if source is not None else None
        if not self._merge(pack, settings):
            return
        try:
            self._on_change()
        except Exception:
            # Not in effect, so the next read of the pack tries again.
            settings.set_source(source)
            raise
        if settings.permissions.configured_mode is not configured:
            self._mode_owed = True
        logger.info("the group's settings changed; they hold in this session from now on")

    @classmethod
    def _merge(cls, pack: GroupPolicyPack | None, settings: Settings) -> bool:
        """Merge ``pack`` into ``settings`` in place; ``False`` when it already was."""
        source = getattr(settings, "source", None)
        if not isinstance(source, SettingsSource) or source.group == SettingsSource.group_of(pack):
            # Settings no load made have nothing to be merged from again.
            return False
        fresh = SettingsLoader.load(
            cli_overrides=source.cli_overrides,
            project_dir=source.project_dir,
            group_policy_fetcher=lambda: pack,
            publish=False,
        )
        settings.air_gapped = fresh.air_gapped
        for name in cls.BLOCKS:
            # The mode is the session's own: what the settings ask for goes through its limits.
            keep = ("mode",) if name == "permissions" else ()
            cls._take(getattr(settings, name), getattr(fresh, name), keep)
        cls._take_recorded(settings.permissions, fresh.permissions)
        settings.set_source(fresh.source)
        return True

    @classmethod
    def _take(cls, live: BaseModel, fresh: BaseModel, keep: Iterable[str] = ()) -> None:
        for name in type(fresh).model_fields:
            if name in keep:
                continue
            old, new = getattr(live, name), getattr(fresh, name)
            if isinstance(old, BaseModel) and type(old) is type(new):
                cls._take(old, new)
            elif isinstance(old, list) and isinstance(new, list):
                old[:] = new
            else:
                setattr(live, name, new)

    @staticmethod
    def _take_recorded(live: PermissionsConfig, fresh: PermissionsConfig) -> None:
        """What the load recorded beside the fields: who set them, and the mode asked for."""
        live.set_final_fields(fresh.final_fields)
        live.set_mode_policy(fresh.mode_policy)
        live.set_configured_mode(fresh.configured_mode)


__all__ = ["LiveGroupSettings"]
