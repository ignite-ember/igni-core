"""The digest that names the exact call an approval approves (``core/approvals/action_digest.py``).

Lowercase hex SHA-256 over the RFC 8785 (JCS) canonical JSON of
``{"tool": name, "input": args}``: anyone holding the same call computes
the same digest. The vectors below are RFC 8785's own (section 3.2.2's
example and Appendix B's numbers), hashed inside the preimage by hand.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date

import pytest

from igni_core.core.approvals.action_digest import ActionDigest


def _sha256(canonical: str) -> str:
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_the_digest_is_the_sha256_of_tool_and_input_in_canonical_json() -> None:
    expected = _sha256('{"input":{"command":"ls -la"},"tool":"run_shell_command"}')
    assert ActionDigest.of("run_shell_command", {"command": "ls -la"}) == expected


def test_rfc8785s_own_example_canonicalises_as_the_rfc_says() -> None:
    # RFC 8785 section 3.2.2 (input) and 3.2.3 (its canonical form).
    rfc_input = json.loads(
        r"""{
          "numbers": [333333333.33333329, 1E30, 4.50, 2e-3, 0.000000000000000000000000001],
          "string": "\u20ac$\u000F\u000aA'\u0042\u0022\u005c\\\"\/",
          "literals": [null, true, false]
        }"""
    )
    rfc_canonical = (
        r'{"literals":[null,true,false],'
        r'"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],'
        r'"string":"€$\u000f\nA'
        "'"
        r'B\"\\\\\"/"}'
    )
    expected = _sha256('{"input":' + rfc_canonical + ',"tool":"t"}')
    assert ActionDigest.of("t", rfc_input) == expected


@pytest.mark.parametrize(
    ("number", "es6"),
    [
        # RFC 8785 Appendix B: an IEEE 754 double and its ECMAScript form.
        (0.0, "0"),
        (-0.0, "0"),
        (5e-324, "5e-324"),
        (1.7976931348623157e308, "1.7976931348623157e+308"),
        (9007199254740991, "9007199254740991"),
        (-9007199254740991, "-9007199254740991"),
        (1e21, "1e+21"),
        (1e20, "100000000000000000000"),
        (0.000001, "0.000001"),
        (1e-7, "1e-7"),
        (4.5, "4.5"),
    ],
)
def test_numbers_are_written_as_ecmascript_writes_them(number: float, es6: str) -> None:
    expected = _sha256('{"input":{"n":' + es6 + '},"tool":"t"}')
    assert ActionDigest.of("t", {"n": number}) == expected


def test_key_order_and_whitespace_do_not_change_the_digest() -> None:
    one = json.loads('{"b": 1, "a": {"y": [1, 2], "x": "é"}}')
    other = json.loads('{ "a" : { "x" : "\\u00e9" , "y" : [ 1 , 2 ] } , "b" : 1 }')
    assert ActionDigest.of("edit_file", one) == ActionDigest.of("edit_file", other)


def test_any_change_to_the_tool_or_the_input_changes_the_digest() -> None:
    base = ActionDigest.of("run_shell_command", {"command": "touch a"})
    assert ActionDigest.of("run_shell_command", {"command": "touch b"}) != base
    assert ActionDigest.of("run_shell_command", {"command": "touch a", "x": None}) != base
    assert ActionDigest.of("read_file", {"command": "touch a"}) != base
    assert ActionDigest.of("run_shell_command", {"command": ["touch a"]}) != base


def test_the_digest_is_lowercase_hex_sha256() -> None:
    digest = ActionDigest.of("t", {})
    assert digest == _sha256('{"input":{},"tool":"t"}')
    assert len(digest) == 64 and digest == digest.lower()


def test_no_input_is_an_empty_object() -> None:
    assert ActionDigest.of("t", None) == ActionDigest.of("t", {})


def test_the_input_is_read_as_the_json_it_is_sent_as() -> None:
    sent = ActionDigest.of("t", {"items": [1, 2], "on": "2026-12-25", "1": "one"})
    assert ActionDigest.of("t", {"items": (1, 2), "on": date(2026, 12, 25), 1: "one"}) == sent


def test_a_number_beyond_i_json_is_written_as_text_and_named() -> None:
    big = 2**60
    expected = _sha256(
        '{"input":{"n":"1152921504606846976","ok":1},"outside_i_json":["/n"],"tool":"t"}'
    )
    assert ActionDigest.of("t", {"n": big, "ok": 1}) == expected
    # Not the digest of the same digits sent as a string.
    assert ActionDigest.of("t", {"n": str(big), "ok": 1}) != expected


def test_a_non_finite_float_is_written_as_text_and_named_where_it_sits() -> None:
    expected = _sha256(
        '{"input":{"a/b":{"x~":[1,"NaN","-Infinity"]}},'
        '"outside_i_json":["/a~1b/x~0/1","/a~1b/x~0/2"],"tool":"t"}'
    )
    got = ActionDigest.of("t", {"a/b": {"x~": [1, float("nan"), float("-inf")]}})
    assert got == expected
