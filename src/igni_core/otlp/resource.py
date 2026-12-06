"""The resource every span, metric and log record of an igni process carries."""

from __future__ import annotations

import uuid
from typing import ClassVar

from opentelemetry.sdk.resources import OTELResourceDetector, Resource


class IgniResource:
    """``service.*``, and the deployment environment when ``OTEL_RESOURCE_ATTRIBUTES`` names one."""

    ENVIRONMENT: ClassVar[str] = "deployment.environment.name"
    #: The name before semantic conventions 1.27, still what many dashboards filter on.
    LEGACY_ENVIRONMENT: ClassVar[str] = "deployment.environment"
    #: This process's own id, never the host's name: every cloud VM's guest is named ``igni``, and a laptop's name may name its person.
    INSTANCE_ID: ClassVar[str] = str(uuid.uuid4())

    @classmethod
    def build(cls, *, service_name: str, version: str) -> Resource:
        given = OTELResourceDetector().detect().attributes
        resource = Resource.create(
            {
                "service.name": service_name,
                "service.namespace": "igni",
                "service.version": version,
                "service.instance.id": cls.INSTANCE_ID,
            }
        ).merge(Resource({k: v for k, v in given.items() if k != "service.name"}))
        environment = given.get(cls.ENVIRONMENT) or given.get(cls.LEGACY_ENVIRONMENT)
        if not environment:
            return resource
        return resource.merge(
            Resource({cls.ENVIRONMENT: str(environment), cls.LEGACY_ENVIRONMENT: str(environment)})
        )


__all__ = ["IgniResource"]
