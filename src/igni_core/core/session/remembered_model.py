"""The model the person last chose for new sessions, kept where this deployment keeps it."""

from __future__ import annotations

from functools import cached_property
from typing import TYPE_CHECKING

from igni_core.core.config.user_config_store import UserConfigStore
from igni_core.core.db.locator import StorageLocator
from igni_core.core.layer import layers
from igni_core.core.session.client_state import ClientStateStore, ClientStateStoreProtocol

if TYPE_CHECKING:
    from igni_core.core.config.settings import Settings


class RememberedModel:
    """The person's model choice: ``~/.igni/config.yaml`` where it is read, else the database."""

    #: The client-state row the choice is kept under; no window's id looks like it.
    CLIENT_ID = "~person"
    KEY = "models.default"

    def __init__(
        self,
        settings: Settings,
        user_config: UserConfigStore | None = None,
        client_state: ClientStateStoreProtocol | None = None,
    ) -> None:
        self._settings = settings
        self._user_config = user_config if user_config is not None else UserConfigStore()
        self._given_state = client_state

    @cached_property
    def _client_state(self) -> ClientStateStoreProtocol:
        if self._given_state is not None:
            return self._given_state
        return ClientStateStore.from_locator(StorageLocator.from_settings(self._settings))

    def remember(self, model_name: str) -> bool:
        """Keep ``model_name`` for the sessions started from now on; ``False`` when not kept."""
        if layers.current().reads_local_settings():
            return self._user_config.set_default_model(model_name)
        return self._client_state.set_value(self.CLIENT_ID, self.KEY, model_name).ok

    def recall(self) -> str:
        """The kept choice the settings do not already hold; ``""`` when there is none."""
        if layers.current().reads_local_settings():
            # The settings tiers read ``config.yaml`` themselves.
            return ""
        read = self._client_state.get_for_client(self.CLIENT_ID)
        return read.values.get(self.KEY, "") if read.ok else ""


__all__ = ["RememberedModel"]
