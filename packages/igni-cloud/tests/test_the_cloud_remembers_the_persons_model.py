"""In the cloud the person's model choice outlives a restart, kept in the database."""

from __future__ import annotations

from pathlib import Path

from igni_core.core.config.model_entry import ModelRegistryEntry
from igni_core.core.config.schemas import ModelsConfig
from igni_core.core.config.settings import Settings
from igni_core.core.config.user_config_store import UserConfigStore
from igni_core.core.session.client_state import ClientStateStore
from igni_core.core.session.cloud_catalog import CloudModelCatalog
from igni_core.core.session.remembered_model import RememberedModel


def _settings() -> Settings:
    """What a VM's igni holds once igni server's models are read: served first is gpt-5.1."""
    served = {name: ModelRegistryEntry(model_id=name) for name in ("gpt-5.1", "MiniMax")}
    return Settings(models=ModelsConfig(registry=served))


def _remembered(tmp_path: Path, settings: Settings) -> RememberedModel:
    return RememberedModel(
        settings,
        UserConfigStore(tmp_path / "home" / "config.yaml"),
        ClientStateStore(tmp_path / "igni.db"),
    )


def test_a_choice_survives_a_restart_and_no_config_file_is_written(
    cloud_layer, tmp_path: Path
) -> None:
    assert _remembered(tmp_path, _settings()).remember("MiniMax")

    restarted = _settings()
    CloudModelCatalog(restarted, _remembered(tmp_path, restarted)).refresh()

    assert restarted.models.default == "MiniMax"
    assert not (tmp_path / "home" / "config.yaml").exists()
