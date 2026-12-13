"""Model switching for the window's model picker.

:class:`ModelSwitcher` owns the ``switch_model`` request: it swaps the
session's default model through :meth:`Session.set_default_model` and
persists the choice at both the user level and the session level,
telling the user when either save didn't land.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from igni_core.backend.model_list_not_loaded import ModelListNotLoadedError
from igni_core.backend.model_list_wait import ModelListWait
from igni_core.protocol import messages as msg

if TYPE_CHECKING:
    from igni_core.core.session import Session
    from igni_core.core.session.remembered_model import RememberedModel
    from igni_core.core.session.session_preferences import SessionPreferencesStore


class ModelSwitcher:
    """Switch the active model + persist both user-level and
    per-session preferences."""

    def __init__(
        self,
        session: Session,
        session_prefs: SessionPreferencesStore,
        remembered: RememberedModel,
    ) -> None:
        self._session = session
        self._session_prefs = session_prefs
        self._remembered = remembered
        self._models = ModelListWait(
            lambda: session.settings, fetch=getattr(session, "fetch_server_models", None)
        )

    async def switch_once_listed(self, model_name: str) -> msg.Info | msg.Error:
        """:meth:`switch`, once igni server's model list has loaded (bounded).

        Raises :class:`ModelListNotLoadedError` when the list still has not
        come at the end of the wait: the model is not unknown, the list is
        not there yet, and the switch is refused without being tried.
        """
        if not await self._models.until_loaded():
            raise ModelListNotLoadedError
        return self.switch(model_name)

    def switch(self, model_name: str) -> msg.Info | msg.Error:
        """Switch the active model and persist the choice.

        Two layers of persistence so the choice survives both an
        app restart AND a session resume:

        * **User-level default** — :class:`RememberedModel`: the user's
          config, or the database where no config file is read (the
          cloud), so the next launch opens on it.
        * **Per-session preference** — the session-preferences
          table of ``state.db``, which ``--continue``
          consults on startup.

        A model the registry doesn't know is refused, as ``/model``
        refuses it. A failed save doesn't undo the switch (the
        in-memory state is already updated); the reply says which
        save didn't land.
        """
        models = self._session.settings.models
        old_vision = models.has_vision(models.default)

        result = self._session.set_default_model(model_name)
        if not result.ok:
            return msg.Error(text=result.failure_text)

        lines = [f"Switched to {model_name}"]
        if not self._remembered.remember(model_name):
            lines.append("Note: couldn't save it as the default for new sessions.")
        if not self._session_prefs.set_model(self._session.session_id, model_name):
            lines.append("Note: couldn't save it for this session; --continue won't restore it.")
        # Warn if switching from vision to non-vision with media in
        # history.
        if old_vision and not models.has_vision(model_name):
            lines.append(
                "Note: previous messages may contain images/files. "
                "Use /clear to reset if you get errors."
            )
        return msg.Info(text="\n".join(lines))
