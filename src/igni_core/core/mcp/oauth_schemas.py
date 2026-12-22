"""An MCP server's OAuth client-credentials settings, and the token endpoint's answer."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class MCPClientCredentials(BaseModel):
    """How igni gets an access token for a server: the OAuth 2.0 client-credentials grant.

    ``client_id`` and ``client_secret`` may name a held secret as
    ``${secret:NAME}`` or a variable as ``${env:NAME}``, as headers may.
    """

    model_config = ConfigDict(extra="forbid")

    token_url: str = Field(min_length=1)
    """The authorization server's token endpoint."""
    client_id: str = Field(min_length=1)
    client_secret: str = Field(min_length=1, repr=False)
    scopes: list[str] = Field(default_factory=list)
    """Asked for as one space-separated ``scope``; none asked when empty."""
    audience: str = ""
    """The ``audience`` some servers ask for (Auth0, Okta); left out when empty."""


class TokenAnswer(BaseModel):
    """What the token endpoint answers; only the fields igni reads."""

    model_config = ConfigDict(extra="ignore")

    access_token: str = Field(min_length=1, repr=False)
    token_type: str = "Bearer"  # noqa: S105 — a scheme name, not a credential
    expires_in: float | None = None
    """Seconds the token lasts; an hour is assumed when the server does not say."""


__all__ = ["MCPClientCredentials", "TokenAnswer"]
