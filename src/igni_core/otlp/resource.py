"""The resource every span, metric and log record of an igni process carries."""

from __future__ import annotations

import os
import socket
from typing import ClassVar

from opentelemetry.sdk.resources import OTELResourceDetector, Resource


class IgniResource:
    """``service.*``, and the deployment environment when ``OTEL_RESOURCE_ATTRIBUTES`` names one."""

    ENVIRONMENT: ClassVar[str] = "deployment.environment.name"
    #: The name before semantic conventions 1.27, still what many dashboards filter on.
    LEGACY_ENVIRONMENT: ClassVar[str] = "deployment.environment"

    @classmethod
    def build(cls, *, service_name: str, version: str) -> Resource:
        given = OTELResourceDetector().detect().attributes
        resource = Resource.create(
            {
                "service.name": service_name,
                "service.namespace": "igni",
                "service.version": version,
                "service.instance.id": os.environ.get("HOSTNAME") or socket.gethostname(),
            }
        ).merge(Resource({k: v for k, v in given.items() if k != "service.name"}))
        environment = given.get(cls.ENVIRONMENT) or given.get(cls.LEGACY_ENVIRONMENT)
        if not environment:
            return resource
        return resource.merge(
            Resource({cls.ENVIRONMENT: str(environment), cls.LEGACY_ENVIRONMENT: str(environment)})
        )


__all__ = ["IgniResource"]
