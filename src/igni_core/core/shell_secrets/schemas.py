"""What ``GET /v1/me/secrets`` answers."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, SecretStr, StringConstraints

#: A secret's name as a run declares it: what the shell sees it as, an environment variable name.
SecretName = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$", min_length=1, max_length=128)
]

#: The most secrets one run may declare.
MAX_DECLARED_SECRETS = 64


class ShellSecret(BaseModel):
    """One named secret; the value stays a ``SecretStr`` so no repr or log shows it."""

    name: str
    value: SecretStr


class ShellSecretsAnswer(BaseModel):
    """The merged set for this VM: profile, group, app, then space."""

    secrets: list[ShellSecret] = []
