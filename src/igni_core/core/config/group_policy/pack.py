"""The group pack, and the signed ``policy`` claim it is built from."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, field_validator

from igni_core.core.config.config_io import DictMerger
from igni_core.core.config.group_policy.entry import GroupPolicyEntry
from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.core.workspace_access.schemas import WorkspaceAccess

logger = logging.getLogger(__name__)


class PackTheme(BaseModel):
    """Brand overrides for a group — accent colours, a wordmark, a logo.

    A pass-through, not a schema: nothing here interprets it. The backend
    hands it to the webview, which validates every value against its own
    allowlist before letting any of it near a stylesheet, so a typed field
    per token would be a second place to update each time the server learns
    one — and not the place doing the checking.
    """

    model_config = ConfigDict(frozen=True, extra="allow")


class GroupMode(StrEnum):
    """Where igni runs for a group's people, as the admin chose it.

    ``docs/design/local-cloud-switch.md`` §6. igni server carries it as
    the pack's top-level ``mode``:

    * ``local`` — on their own computers only;
    * ``cloud`` — in the cloud only: on the desktop the run gate closes,
      and the app connects to the cloud;
    * ``local_and_cloud`` — either, as each person switches. What a pack
      without ``mode`` means (an igni server from before it), and so
      what every group had before there was a choice.
    """

    local = "local"
    cloud = "cloud"
    local_and_cloud = "local_and_cloud"

    @classmethod
    def read(cls, value: object) -> GroupMode:
        """``value`` as a mode: absent is :attr:`local_and_cloud`, and so,
        with a warning, is a value this igni does not know."""
        if value is None or value == "":
            return cls.local_and_cloud
        try:
            return cls(value)
        except ValueError:
            # A newer server's mode. Running as before is what an igni that
            # ignored the field would do; igni server enforces ``local``
            # on its own side whatever a desktop makes of it.
            logger.warning("group policy: unknown mode %r; read as local_and_cloud", value)
            return cls.local_and_cloud


class SignedPolicy(BaseModel):
    """The verified ``policy`` claim of a pack, as igni server signed it.

    Lenient on purpose: absent or falsy names read as ``""``, numbers as
    strings, a missing time as now and ``entries: null`` as none. A stricter
    reading would refuse packs that apply today.
    """

    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True)

    group_id: str = ""
    group_name: str = ""
    fetched_at: datetime | None = None
    entries: list[GroupPolicyEntry] = []
    default_model: str | None = None
    theme: PackTheme | None = None
    mode: GroupMode = GroupMode.local_and_cloud
    #: The approvals policy of the app's or the space's VM; absent for a person.
    approvals: ApprovalsPolicy | None = None
    #: The group's admin allows ``unchecked`` mode; only a literal ``true`` does.
    allow_unchecked: bool = False
    #: The modes besides Ask the people using the app may switch to; absent for a person.
    user_modes: frozenset[PermissionMode] | None = None
    #: The VM profile's terminal and files; absent from an older server's pack.
    workspace: WorkspaceAccess | None = None

    @field_validator("group_id", "group_name", mode="before")
    @classmethod
    def _absent_is_empty(cls, value: object) -> object:
        return value or ""

    @field_validator("fetched_at", mode="before")
    @classmethod
    def _absent_is_unknown(cls, value: object) -> object:
        return value or None

    @field_validator("entries", mode="before")
    @classmethod
    def _absent_is_no_entries(cls, value: object) -> object:
        return value or []

    @field_validator("mode", mode="before")
    @classmethod
    def _known_mode(cls, value: object) -> GroupMode:
        return GroupMode.read(value)

    @field_validator("approvals", mode="before")
    @classmethod
    def _known_approvals(cls, value: object) -> ApprovalsPolicy | None:
        return ApprovalsPolicy.read(value)

    @field_validator("allow_unchecked", mode="before")
    @classmethod
    def _only_true_allows(cls, value: object) -> bool:
        return value is True

    @field_validator("user_modes", mode="before")
    @classmethod
    def _known_modes(cls, value: object) -> frozenset[PermissionMode] | None:
        return read_user_modes(value)

    @field_validator("workspace", mode="before")
    @classmethod
    def _known_workspace(cls, value: object) -> WorkspaceAccess | None:
        return WorkspaceAccess.read(value)


def read_user_modes(value: object) -> frozenset[PermissionMode] | None:
    """An app's set as signed: the modes it may open, each named; anything else opens nothing (logged)."""
    if value is None:
        return None
    switchable = {
        m.value: m
        for m in (
            PermissionMode.DONT_ASK,
            PermissionMode.PLAN,
            PermissionMode.ACCEPT_EDITS,
            PermissionMode.BYPASS_PERMISSIONS,
        )
    }
    if not isinstance(value, list):
        logger.warning("group policy: user_modes is not a list (%r); only Ask is open", value)
        return frozenset()
    unknown = [v for v in value if v not in switchable]
    if unknown:
        logger.warning("group policy: unknown user_modes %r ignored", unknown)
    return frozenset(switchable[v] for v in value if v in switchable)


class GroupPolicyPack(BaseModel):
    """Everything a group gives its people — fetched from igni server."""

    group_id: str
    group_name: str
    fetched_at: datetime
    entries: list[GroupPolicyEntry] = []

    # What this group's people get when nothing names a model. Routing
    # is resolved server-side, so this is carried for display and for
    # the frontmatter fallback rather than acted on here.
    default_model: str | None = None

    #: The server's tag for this pack's content. Sent back on the next
    #: poll so an unchanged pack costs a 304 and no payload.
    etag: str | None = None

    #: Group-level UI config for the frontend, not an entry: entries are
    #: materialised as files for agents to read. See :class:`PackTheme`.
    theme: PackTheme | None = None

    #: Where igni runs for the group's people. Signed with the rest; a pack
    #: from before igni server had it means :attr:`GroupMode.local_and_cloud`.
    mode: GroupMode = GroupMode.local_and_cloud

    #: The approvals policy of the app's or the space's VM, signed with the
    #: rest (``docs/design/sandbox-approvals.md``); ``None`` for a person's.
    approvals: ApprovalsPolicy | None = None

    #: The group's admin allows ``unchecked`` mode (no checks at all), signed
    #: with the rest; a pack without it, or with anything but ``true``, does not.
    allow_unchecked: bool = False

    #: The modes besides Ask the people using the app may switch to, signed with
    #: the rest; ``None`` for a person's pack and for a pack from an older server.
    user_modes: frozenset[PermissionMode] | None = None

    #: The VM profile's terminal and files, signed with the rest; ``None`` for
    #: a pack from an older server.
    workspace: WorkspaceAccess | None = None

    #: The same pack as igni server signed it — a compact JWS, kept exactly
    #: as received. Only a pack that arrived with one, and whose signature
    #: verified, is ever applied (``group_policy/signature.py``).
    signed_pack: str | None = None

    @classmethod
    def from_signed(
        cls,
        policy: SignedPolicy,
        *,
        etag: str | None = None,
        signed_pack: str | None = None,
    ) -> GroupPolicyPack:
        """A pack built from the *signed* content, not the plain fields.

        The response carries both; once the signature has verified, this is
        what is materialised and merged, so nothing that was not signed can
        ride along beside it.
        """
        return cls(
            group_id=policy.group_id,
            group_name=policy.group_name,
            fetched_at=policy.fetched_at or datetime.now(timezone.utc),
            entries=policy.entries,
            default_model=policy.default_model,
            theme=policy.theme,
            mode=policy.mode,
            approvals=policy.approvals,
            allow_unchecked=policy.allow_unchecked,
            user_modes=policy.user_modes,
            workspace=policy.workspace,
            etag=etag,
            signed_pack=signed_pack,
        )

    @field_validator("mode", mode="before")
    @classmethod
    def _known_mode(cls, value: object) -> GroupMode:
        return GroupMode.read(value)

    @field_validator("allow_unchecked", mode="before")
    @classmethod
    def _only_true_allows(cls, value: object) -> bool:
        return value is True

    def to_settings_dict(self) -> dict:
        """The enabled ``settings`` entries, deep-merged, for the accumulator.

        A dict on purpose: it feeds the settings merge, which takes
        arbitrary settings JSON. Every other kind is materialised to disk by
        ``GroupPolicyCache`` and picked up by its own loader.
        """
        result: dict = {}
        for entry in self.entries:
            if entry.kind != "settings" or not entry.enabled:
                continue
            try:
                parsed = json.loads(entry.content) if entry.content_type == "json" else {}
            except ValueError as exc:
                # An organisation's setting that did not apply must not go
                # unnoticed.
                logger.warning("group policy: a settings entry was not applied: %s", exc)
                continue
            if isinstance(parsed, dict):
                result = DictMerger.deep(result, parsed)
        return result
