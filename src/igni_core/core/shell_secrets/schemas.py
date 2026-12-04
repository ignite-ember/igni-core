"""What ``GET /v1/me/secrets`` answers."""

from __future__ import annotations

from pydantic import BaseModel, SecretStr


class ShellSecret(BaseModel):
    """One named secret; the value stays a ``SecretStr`` so no repr or log shows it."""

    name: str
    value: SecretStr


class ShellSecretsAnswer(BaseModel):
    """The merged set for this VM: profile, group, app, then space."""

    secrets: list[ShellSecret] = []
