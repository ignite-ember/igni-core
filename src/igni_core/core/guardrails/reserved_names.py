"""Names set aside for documentation and tests, which are nobody's personal data."""

from __future__ import annotations

import re


class ReservedNames:
    """Email domains (RFC 2606, RFC 6761) and phone numbers (NANP 555-0100 to 555-0199) reserved for examples."""

    _TOP_LEVEL = frozenset({"example", "test", "invalid", "localhost"})
    _SECOND_LEVEL = frozenset({"example.com", "example.net", "example.org"})
    _FICTIONAL_PHONE = re.compile(r"555[\s.-]?01\d\d$")

    @classmethod
    def email(cls, address: str) -> bool:
        """True when ``address`` is at a reserved domain or one of its subdomains."""
        domain = address.rpartition("@")[2].lower().rstrip(".")
        labels = domain.split(".")
        if labels[-1] in cls._TOP_LEVEL:
            return True
        return ".".join(labels[-2:]) in cls._SECOND_LEVEL

    @classmethod
    def phone(cls, number: str) -> bool:
        """True when ``number`` ends in the fictional 555-01XX block."""
        return cls._FICTIONAL_PHONE.search(number.strip()) is not None
