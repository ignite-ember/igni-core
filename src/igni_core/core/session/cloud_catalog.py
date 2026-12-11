"""Cloud model-catalog refresh.

Extracted from :meth:`Session.refresh_cloud_models` — the
best-effort fetch of the igni server key pool's catalogue and
merge into ``settings.models.registry``.

Silent-failure semantics preserved: no token → 0, transport
error → 0, no models → 0. Safe to call multiple times —
same-name entries are skipped so a user-edited registry
survives, and re-fetches are idempotent.
"""

from __future__ import annotations

import logging

from igni_core.core.auth.credentials import CloudCredentials
from igni_core.core.config.cloud_models import (
    CloudModelCatalogClient,
    FetchReason,
    FetchResult,
    MergeResult,
)
from igni_core.core.config.group_policy.layout import GroupPolicyLayout
from igni_core.core.config.group_policy.main_agent import MainAgentEntry
from igni_core.core.config.settings import Settings
from igni_core.core.session.remembered_model import RememberedModel

logger = logging.getLogger(__name__)


class CloudModelCatalog:
    """Best-effort refresher of the local model registry from the
    cloud key pool.

    Constructor takes :class:`Settings`; :meth:`refresh` returns
    the number of newly-added models (``0`` on any silent-failure
    path). The single-method design matches the sole call site —
    :meth:`Session.__init__` — which just wants the side effect
    on ``settings.models.registry``.

    Session-policy concerns (credentials lookup, default-model
    auto-pick) stay here — the underlying
    :class:`CloudModelCatalogClient` deliberately doesn't know
    about the credentials file or the ``settings.models.default``
    field.
    """

    def __init__(self, settings: Settings, remembered: RememberedModel | None = None) -> None:
        self._settings = settings
        self._remembered = remembered if remembered is not None else RememberedModel(settings)
        self._picked = ""
        """The default this catalog chose itself, so a later pick may replace it."""

    def use_settings(self, settings: Settings) -> None:
        """Merge into ``settings`` from now on — the session reloaded its own."""
        self._settings = settings

    def refresh(self) -> int:
        """Fetch and merge; return the added-count.

        Silently no-ops when:

        * the user isn't logged in (no cloud token),
        * ``api_url`` is unreachable / times out / non-200,
        * the server returns a payload with unexpected shape,
        * any other transport error.

        Uses the reified :class:`FetchReason` on the fetch result to
        log the specific cause at debug — previously all failure
        modes collapsed into the same silent skip.
        """
        return self.apply(self.fetch())

    def fetch(self) -> FetchResult:
        """Ask igni server for its catalogue with the token on disk now; blocks for up to its timeout."""
        settings = self._settings
        token = CloudCredentials(settings.auth.credentials_file).access_token
        return CloudModelCatalogClient(settings.api_url, token).fetch()

    def apply(self, fetch_result: FetchResult) -> int:
        """Merge what :meth:`fetch` got into the registry and pick the default; return the added-count."""
        settings = self._settings
        if not fetch_result.ok:
            # Signed in to a named server and still nothing: that is why
            # a run will say no model is configured, so it is said aloud.
            quiet = fetch_result.reason in (FetchReason.NO_TOKEN, FetchReason.NO_SERVER)
            logger.log(
                logging.DEBUG if quiet else logging.WARNING,
                "cloud_models: refresh skipped (reason=%s, detail=%s)",
                fetch_result.reason.value,
                fetch_result.detail,
            )
            merge_result = MergeResult()
        else:
            if not fetch_result.entries:
                logger.warning(
                    "cloud_models: %s lists no models; nothing to run on until it serves one",
                    settings.api_url,
                )
            client = CloudModelCatalogClient(settings.api_url, None)
            merge_result = client.merge_into(settings.models.registry, entries=fetch_result.entries)
        added = merge_result.added
        if added:
            logger.info(
                "Merged %d cloud model(s) into the local registry (%d skipped, user-pinned)",
                added,
                merge_result.skipped_existing,
            )
        elif fetch_result.ok and fetch_result.reason == FetchReason.OK:
            logger.debug(
                "cloud_models: %d cloud entries already present, none added",
                merge_result.skipped_existing,
            )
        self.choose_default()
        return added

    def choose_default(self) -> None:
        """Pick the default when nobody chose one: theirs, the group's main agent's, the first.

        A default this catalog picked earlier is picked again, so a group's
        new main-agent model reaches a session nobody switched.
        """
        settings = self._settings
        registry = settings.models.registry
        if settings.models.default not in ("", self._picked) or not registry:
            return
        chosen = self._remembered.recall()
        main = MainAgentEntry.read(GroupPolicyLayout.for_data_dir(settings.storage.data_dir))
        if chosen in registry:
            settings.models.default = chosen
            logger.info("Default model is the person's last choice: %s", chosen)
            return
        group_model = main.model if main is not None else None
        if group_model and group_model in registry:
            settings.models.default = self._picked = group_model
            logger.info("Default model is the group's main agent's: %s", group_model)
            return
        settings.models.default = self._picked = next(iter(registry))
        logger.info("Auto-selected default model from cloud discovery: %s", self._picked)

    def forget_pick(self) -> None:
        """The person chose the default: no later pick replaces it."""
        self._picked = ""
