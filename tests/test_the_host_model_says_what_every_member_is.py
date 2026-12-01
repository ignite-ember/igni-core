"""Every member of the host model says what it is.

A field without a description is a name the extension author has to
guess at, and a parameter without one is a value they have to look up
in the implementation to know what to send. The schema is the one place
the model is written down, so a member that says nothing is a promise
kept halfway.

The descriptions are compulsory in the grammar itself: ``field`` and
``param`` take a description as a required argument, and the models
refuse one that is empty. This test holds the real schema to that, so
a member added without a description fails here rather than in a
reader's face.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from igni_core.extensions.host.definition import HOST_SCHEMA
from igni_core.extensions.host.spec import (
    FieldSpec,
    HostSchema,
    ObjectSpec,
    ParamSpec,
    TypeSpec,
    field,
    param,
    typedef,
)


def _types() -> list[TypeSpec]:
    return list(HOST_SCHEMA.types)


def _objects() -> list[ObjectSpec]:
    return list(HOST_SCHEMA.objects)


def test_every_field_of_every_type_says_what_it_is() -> None:
    said = {f"{spec.name}.{member.name}": member.doc for spec in _types() for member in spec.fields}

    missing = sorted(name for name, doc in said.items() if not doc.strip())

    assert not missing, f"fields without a description: {missing}"
    assert said


def test_every_parameter_of_every_method_says_what_it_is() -> None:
    said = {
        f"{spec.path}.{member.name}.{argument.name}": argument.doc
        for spec in _objects()
        for member in spec.methods
        for argument in member.params
    }

    missing = sorted(name for name, doc in said.items() if not doc.strip())

    assert not missing, f"parameters without a description: {missing}"
    assert said


def test_a_description_says_something_about_its_member() -> None:
    """A description that only names the member says nothing."""

    said = [
        f"{spec.name}.{member.name}"
        for spec in _types()
        for member in spec.fields
        if member.doc.strip().lower() == member.name.lower()
    ]

    assert not said, f"descriptions that only repeat the name: {said}"


def test_the_grammar_refuses_a_field_without_a_description() -> None:
    with pytest.raises(ValidationError):
        FieldSpec(name="a", type="str", doc="")

    with pytest.raises(TypeError):
        field("a", "str")  # type: ignore[call-arg]


def test_the_grammar_refuses_a_parameter_without_a_description() -> None:
    with pytest.raises(ValidationError):
        ParamSpec(name="a", type="str", doc="")

    with pytest.raises(TypeError):
        param("a", "str")  # type: ignore[call-arg]


def test_a_type_with_a_described_field_is_accepted() -> None:
    schema = HostSchema(
        version="1.0.0",
        permissions=(),
        types=(typedef("Note", "A note.", field("text", "str", "The text.")),),
        objects=(),
    )

    assert schema.type("Note") is not None
