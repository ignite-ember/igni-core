"""What a VM was used for since its last exchange, as igni server's ``use`` reads it."""

from __future__ import annotations

from enum import StrEnum


class CredentialUse(StrEnum):
    """Only a client or a successful scheduled run keeps a person's credential from idling out."""

    #: A client was connected since the last exchange.
    CLIENT = "client"
    #: A scheduled run finished successfully since the last exchange.
    SCHEDULED_RUN = "scheduled_run"
    #: Only a renewal.
    NONE = "none"


__all__ = ["CredentialUse"]
