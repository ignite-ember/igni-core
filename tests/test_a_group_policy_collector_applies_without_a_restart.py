"""The collector a group policy names is exported to when the pack lands, not only at start.

A cloud VM's igni starts before its person's token exists, so its group pack
always lands after the backend started; the policy's ``telemetry.otlp`` must
take effect then (found on the KVM proof of 2026-12-06: the window was told
``telemetry.enabled: false`` while the group named a collector).
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from igni_core.backend.group_pack_hydrator import GroupPackHydrator
from igni_core.backend.group_policy_sync import GroupPolicySync
from igni_core.core.config.group_policy.policy_settings import PolicySettingsLoader
from igni_core.core.config.schemas.telemetry import OtlpConfig, TelemetryConfig
from igni_core.core.config.settings import Settings
from igni_core.core.observability import OtelRuntime
from igni_core.otlp.sinks import OtelSinks

COLLECTOR = "http://10.0.7.20:4318"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_SERVICE_NAME", "OTEL_EXPORTER_OTLP_HEADERS"):
        monkeypatch.delenv(name, raising=False)
    OtelRuntime.stop()
    yield
    OtelRuntime.stop()


def in_memory() -> OtelSinks:
    return OtelSinks(
        span_exporter=InMemorySpanExporter(),
        metric_reader=InMemoryMetricReader(),
        log_exporter=InMemoryLogRecordExporter(),
    )


def collecting(endpoint: str | None) -> Settings:
    otlp = OtlpConfig(endpoint=endpoint) if endpoint else OtlpConfig()
    return Settings(telemetry=TelemetryConfig(otlp=otlp))


class TestFollow:
    def test_a_collector_named_after_start_is_exported_to(self) -> None:
        assert OtelRuntime.current() is None
        started = OtelRuntime.follow(collecting(COLLECTOR), sinks=in_memory())
        assert started is not None and started.ok
        assert OtelRuntime.current() is not None
        assert OtelRuntime.current().config.endpoint == COLLECTOR

    def test_the_same_collector_again_changes_nothing(self) -> None:
        OtelRuntime.follow(collecting(COLLECTOR), sinks=in_memory())
        pipeline = OtelRuntime.current()
        assert OtelRuntime.follow(collecting(COLLECTOR), sinks=in_memory()) is None
        assert OtelRuntime.current() is pipeline

    def test_another_collector_replaces_the_first(self) -> None:
        OtelRuntime.follow(collecting(COLLECTOR), sinks=in_memory())
        OtelRuntime.follow(collecting("http://10.0.7.21:4318"), sinks=in_memory())
        assert OtelRuntime.current().config.endpoint == "http://10.0.7.21:4318"

    def test_a_policy_that_names_none_now_stops_the_export(self) -> None:
        OtelRuntime.follow(collecting(COLLECTOR), sinks=in_memory())
        stopped = OtelRuntime.follow(collecting(None))
        assert stopped is not None and not stopped.ok
        assert OtelRuntime.current() is None

    def test_nothing_named_and_nothing_running_stays_off(self) -> None:
        assert OtelRuntime.follow(collecting(None)) is None
        assert OtelRuntime.current() is None


class TestALandedPack:
    def sync(self, monkeypatch: pytest.MonkeyPatch, *, landed: bool) -> GroupPolicySync:
        monkeypatch.setattr(GroupPackHydrator, "hydrate", AsyncMock(return_value=landed))
        monkeypatch.setattr(OtelSinks, "otlp", staticmethod(lambda _config: in_memory()))
        monkeypatch.setattr(
            PolicySettingsLoader, "load", lambda self, local=None: collecting(COLLECTOR)
        )
        settings = SimpleNamespace(
            api_url="https://igni.example.com",
            storage=SimpleNamespace(data_dir="/tmp/igni-test"),
            group_policy=SimpleNamespace(trusted_keys=[], required=False, poll_seconds=0),
        )
        session = MagicMock()
        session.reload_group_agents.return_value = True
        return GroupPolicySync(session=session, settings=settings, portal=MagicMock())

    @pytest.mark.asyncio
    async def test_starts_the_export_its_settings_name(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sync = self.sync(monkeypatch, landed=True)
        monkeypatch.setattr(sync, "_refresh_shell_secrets", AsyncMock())
        await sync.hydrate("token", force=True)
        assert OtelRuntime.current() is not None
        assert OtelRuntime.current().config.endpoint == COLLECTOR

    @pytest.mark.asyncio
    async def test_an_unchanged_pack_reloads_no_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sync = self.sync(monkeypatch, landed=False)
        monkeypatch.setattr(sync, "_refresh_shell_secrets", AsyncMock())
        await sync.hydrate("token")
        assert OtelRuntime.current() is None
