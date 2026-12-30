"""Values a person must not find written in DocChain, replaced by their hash.

DocChain stores an ask's fields as written, and people other than the one
who asked read them. A value under a key that names a secret, or shaped
like a known kind of credential, goes in as ``sha256:<hex>``: the approver
sees that something was there, and the digest still binds the exact call
(:class:`~igni_core.core.approvals.action_digest.ActionDigest` hashes the
real arguments, before this).

Conservative and local by design: a false positive only hides a value
from the approver, a miss writes a secret into a shared record. Which
detector igni should use is an open question (CORE-3); this one needs no
dependency and no network.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

#: Keys whose value is a secret whatever it looks like.
SECRET_KEY = re.compile(
    r"(pass(word|phrase|wd)?|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|"
    r"credential|authorization|auth[_-]?header|cookie|session[_-]?id|client[_-]?secret)",
    re.IGNORECASE,
)

#: Shapes of credentials found in the wild.
SECRET_SHAPES: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}", re.IGNORECASE),
    re.compile(r"://[^/\s:@]+:[^/\s@]+@"),
)


def hashed(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def looks_secret(value: str) -> bool:
    return any(shape.search(value) for shape in SECRET_SHAPES)


def redacted(value: Any, key: str = "") -> Any:
    """``value`` with every secret in it replaced by its hash."""
    if isinstance(value, dict):
        return {k: redacted(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redacted(v, key) for v in value]
    if isinstance(value, str) and value and (SECRET_KEY.search(key) or looks_secret(value)):
        return hashed(value)
    return value


__all__ = ["hashed", "looks_secret", "redacted"]
