"""Where a collector is and how to reach it, as the ``OTEL_*`` variables write it."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar, Literal
from urllib.parse import quote, unquote, urlsplit

from pydantic import BaseModel, Field

#: What the capture-content variable accepts as "on".
_TRUTHY = frozenset({"1", "true", "yes", "on"})


class OtlpEndpoint(BaseModel):
    """One collector: its URL, protocol, headers, and what this process reports itself as."""

    ENDPOINT_ENV: ClassVar[str] = "OTEL_EXPORTER_OTLP_ENDPOINT"
    PROTOCOL_ENV: ClassVar[str] = "OTEL_EXPORTER_OTLP_PROTOCOL"
    HEADERS_ENV: ClassVar[str] = "OTEL_EXPORTER_OTLP_HEADERS"
    SERVICE_NAME_ENV: ClassVar[str] = "OTEL_SERVICE_NAME"
    CAPTURE_CONTENT_ENV: ClassVar[str] = "IGNI_OTEL_CAPTURE_CONTENT"
    RESOURCE_ENV: ClassVar[str] = "OTEL_RESOURCE_ATTRIBUTES"
    #: How the exporters reach the collector beyond its address: TLS, compression, timeout.
    TRANSPORT_ENV: ClassVar[tuple[str, ...]] = (
        "OTEL_EXPORTER_OTLP_CERTIFICATE",
        "OTEL_EXPORTER_OTLP_CLIENT_KEY",
        "OTEL_EXPORTER_OTLP_CLIENT_CERTIFICATE",
        "OTEL_EXPORTER_OTLP_COMPRESSION",
        "OTEL_EXPORTER_OTLP_TIMEOUT",
    )

    endpoint: str = ""
    protocol: Literal["grpc", "http/protobuf"] = "http/protobuf"
    headers: dict[str, str] = Field(default_factory=dict)
    service_name: str = "igni"
    capture_content: bool = False
    #: The :attr:`TRANSPORT_ENV` variables this process's exporters read.
    transport: dict[str, str] = Field(default_factory=dict)

    @classmethod
    def from_environ(cls, environ: Mapping[str, str], *, service_name: str) -> OtlpEndpoint:
        """The collector the variables name; ``service_name`` unless ``OTEL_SERVICE_NAME`` gives one."""
        protocol = environ.get(cls.PROTOCOL_ENV, "").strip()
        return cls(
            endpoint=environ.get(cls.ENDPOINT_ENV, "").strip(),
            protocol=protocol if protocol in ("grpc", "http/protobuf") else "http/protobuf",
            headers=cls.parse_headers(environ.get(cls.HEADERS_ENV, "")),
            service_name=environ.get(cls.SERVICE_NAME_ENV, "").strip() or service_name,
            capture_content=environ.get(cls.CAPTURE_CONTENT_ENV, "").strip().lower() in _TRUTHY,
            transport=cls.transport_of(environ),
        )

    @classmethod
    def transport_of(cls, environ: Mapping[str, str]) -> dict[str, str]:
        """The :attr:`TRANSPORT_ENV` variables ``environ`` sets."""
        return {key: environ[key] for key in cls.TRANSPORT_ENV if environ.get(key, "").strip()}

    @property
    def enabled(self) -> bool:
        return bool(self.endpoint.strip())

    @property
    def is_url(self) -> bool:
        """Whether the endpoint is an ``http://`` or ``https://`` URL with a host."""
        try:
            parts = urlsplit(self.endpoint.strip())
            return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)
        except ValueError:  # e.g. an unclosed IPv6 bracket
            return False

    def environment(self) -> dict[str, str]:
        """The variables that name this collector to a process that reads no settings."""
        variables = {self.ENDPOINT_ENV: self.endpoint, self.PROTOCOL_ENV: self.protocol}
        if self.headers:
            variables[self.HEADERS_ENV] = ",".join(
                f"{key}={quote(value, safe='')}" for key, value in self.headers.items()
            )
        if self.capture_content:
            variables[self.CAPTURE_CONTENT_ENV] = "true"
        variables.update(self.transport)
        return variables

    @staticmethod
    def parse_resource(raw: str) -> dict[str, str]:
        """``OTEL_RESOURCE_ATTRIBUTES``: ``key=value`` pairs, values URL-decoded, keys as written."""
        found: dict[str, str] = {}
        for pair in raw.split(","):
            key, sep, value = pair.partition("=")
            if sep and key.strip():
                found[key.strip()] = unquote(value.strip())
        return found

    @staticmethod
    def parse_headers(raw: str) -> dict[str, str]:
        """``key=value,key2=value2``, values URL-decoded, as the OTLP spec writes them."""
        headers: dict[str, str] = {}
        for pair in raw.split(","):
            key, sep, value = pair.partition("=")
            if sep and key.strip():
                headers[key.strip().lower()] = unquote(value.strip())
        return headers


__all__ = ["OtlpEndpoint"]
