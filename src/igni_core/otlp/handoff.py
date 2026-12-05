"""A backend's collector, handed to the processes it starts, which read no settings."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import ClassVar
from urllib.parse import quote

from igni_core.otlp.endpoint import OtlpEndpoint


class CollectorHandoff:
    """The collector this process exports to, if any, for its children's environment.

    Set by :class:`~igni_core.core.observability.runtime.OtelRuntime`. A
    child gets this collector or none: never one the environment named
    that the organisation's settings overrode or the air gap refused.
    """

    _current: ClassVar[OtlpEndpoint | None] = None

    @classmethod
    def hand(cls, endpoint: OtlpEndpoint | None) -> None:
        cls._current = endpoint

    @classmethod
    def current(cls) -> OtlpEndpoint | None:
        return cls._current

    @staticmethod
    def names_a_collector(key: str) -> bool:
        """Whether ``key`` says where telemetry goes, or what goes with it."""
        return key.startswith("OTEL_EXPORTER_OTLP_") or key == OtlpEndpoint.CAPTURE_CONTENT_ENV

    @classmethod
    def extension_environment(
        cls, version: str, environ: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        """The collector variables for an extension's process; none while nothing is exported.

        ``OTEL_RESOURCE_ATTRIBUTES`` keeps what igni's own environment says
        (the deployment environment) and adds the extension's
        ``service.version``. No service name: an extension names itself.
        """
        if cls._current is None:
            return {}
        env = os.environ if environ is None else environ
        resource = {
            key: value
            for key, value in OtlpEndpoint.parse_resource(
                env.get(OtlpEndpoint.RESOURCE_ENV, "")
            ).items()
            if key not in ("service.name", "service.version")
        }
        resource["service.version"] = version
        variables = cls._current.environment()
        variables[OtlpEndpoint.RESOURCE_ENV] = ",".join(
            f"{key}={quote(value, safe='')}" for key, value in resource.items()
        )
        return variables

    @classmethod
    def child_environment(cls, environ: Mapping[str, str]) -> dict[str, str]:
        """``environ`` with its collector variables replaced by this process's collector, or removed.

        The service name is left out: a child reports as itself.
        """
        child = {
            key: value
            for key, value in environ.items()
            if not cls.names_a_collector(key) and key != OtlpEndpoint.SERVICE_NAME_ENV
        }
        if cls._current is not None:
            child.update(cls._current.environment())
        return child


__all__ = ["CollectorHandoff"]
