"""The core's fixtures, and the cloud layer for the tests that want it."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from igni_cloud.layer import CloudLayer

from igni_core.core.layer import layers
from tests.conftest import (  # noqa: F401 - fixtures, registered by being here
    _a_fresh_activity_registry,
    _desktop_storage,
    _fresh_scheduler_signals,
    _isolate_user_settings,
    _no_extension_hooks_left_behind,
    _no_organisation_policy_in_effect,
    _sqlite_databases_closed,
    database_url,
    postgres_url,
    pytest_asyncio_loop_factories,
)


@pytest.fixture
def cloud_layer() -> Iterator[CloudLayer]:
    """The cloud layer installed, as ``IGNI_PROFILE=cloud`` would install it."""
    layer = CloudLayer()
    layers.install(layer)
    yield layer
    layers.reset()
    layer.logs.reset()
