"""The host schema's version says what happened to its members.

``definition.py``: a minor version for an added member, a major one for
a changed or removed one (EXTENSIBILITY §8). ``ui.workspace`` and its
``workspace_changed`` shipped in 1.0.10 under 1.13.1, a patch version,
because nothing held the version to the members. The members of the
current version are recorded in ``docs/host-schema.shape.json``; these
tests hold the schema to that record and the record to the rule.
"""

from __future__ import annotations

from igni_core.extensions.host.definition import HOST_SCHEMA
from igni_core.extensions.host.shape import SHAPE, SchemaShape
from igni_core.extensions.host.spec import (
    FieldSpec,
    HostSchema,
    MethodSpec,
    ObjectSpec,
    param,
    prop,
    signal,
)

LOCKED = SchemaShape.of(HOST_SCHEMA)
MAJOR, MINOR, PATCH = (int(part) for part in HOST_SCHEMA.version.split("."))


def _versioned(schema: HostSchema, version: str) -> SchemaShape:
    return SchemaShape.of(schema.model_copy(update={"version": version}))


def _with_object(spec: ObjectSpec) -> HostSchema:
    objects = tuple(spec if o.path == spec.path else o for o in HOST_SCHEMA.objects)
    return HOST_SCHEMA.model_copy(update={"objects": objects})


def _with_method(path: str, method: MethodSpec) -> HostSchema:
    owner = HOST_SCHEMA.object(path)
    assert owner is not None
    methods = tuple(method if m.name == method.name else m for m in owner.methods)
    return _with_object(owner.model_copy(update={"methods": methods}))


def _with_field(type_name: str, added: FieldSpec) -> HostSchema:
    types = tuple(
        t.model_copy(update={"fields": (*t.fields, added)}) if t.name == type_name else t
        for t in HOST_SCHEMA.types
    )
    return HOST_SCHEMA.model_copy(update={"types": types})


def _search() -> MethodSpec:
    _owner, member = HOST_SCHEMA.resolve("chat.search")
    assert isinstance(member, MethodSpec)
    return member


def _grown() -> HostSchema:
    root = HOST_SCHEMA.objects[0]
    pinged = signal("pinged", "str", "A ping.")
    return _with_object(root.model_copy(update={"signals": (*root.signals, pinged)}))


def _shrunk() -> HostSchema:
    root = HOST_SCHEMA.objects[0]
    return _with_object(root.model_copy(update={"methods": root.methods[1:]}))


MINOR_UP = f"{MAJOR}.{MINOR + 1}.0"
MAJOR_UP = f"{MAJOR + 1}.0.0"
PATCH_UP = f"{MAJOR}.{MINOR}.{PATCH + 1}"


def test_the_recorded_shape_is_the_schemas() -> None:
    assert SHAPE.read_text() == LOCKED.render(), (
        "docs/host-schema.shape.json is not the host schema's members. Bump "
        "SCHEMA_VERSION as the change asks, then run `make contracts`."
    )


def test_the_version_follows_from_the_recorded_members() -> None:
    assert LOCKED.problem_since(SchemaShape.locked()) is None


def test_the_shape_is_published_beside_the_schema() -> None:
    assert SHAPE.parts[-2:] == ("docs", "host-schema.shape.json")


def test_a_member_added_under_the_same_version_is_refused() -> None:
    problem = _versioned(_grown(), HOST_SCHEMA.version).problem_since(LOCKED)

    assert problem == (
        f"the host schema added members since {HOST_SCHEMA.version} (member:pinged) "
        f"and is still {HOST_SCHEMA.version}: that is a minor version"
    )


def test_a_member_added_under_a_patch_version_is_refused() -> None:
    assert _versioned(_grown(), PATCH_UP).problem_since(LOCKED) is not None


def test_a_member_added_under_a_minor_version_is_accepted() -> None:
    assert _versioned(_grown(), MINOR_UP).problem_since(LOCKED) is None


def test_a_removed_member_needs_a_major_version() -> None:
    removed = HOST_SCHEMA.objects[0].methods[0].name

    problem = _versioned(_shrunk(), MINOR_UP).problem_since(LOCKED)

    assert problem is not None
    assert f"member:{removed}" in problem and problem.endswith("that is a major version")
    assert _versioned(_shrunk(), MAJOR_UP).problem_since(LOCKED) is None


def test_a_changed_member_needs_a_major_version() -> None:
    changed = _with_method("chat", _search().model_copy(update={"result": "json"}))

    assert _versioned(changed, MINOR_UP).problem_since(LOCKED) is not None
    assert _versioned(changed, MAJOR_UP).problem_since(LOCKED) is None


def test_an_optional_parameter_added_to_a_method_is_a_minor() -> None:
    search = _search()
    added = param("offset", "int", "Where to start.", optional=True)
    grown = _with_method("chat", search.model_copy(update={"params": (*search.params, added)}))

    assert _versioned(grown, HOST_SCHEMA.version).problem_since(LOCKED) is not None
    assert _versioned(grown, MINOR_UP).problem_since(LOCKED) is None


def test_a_required_parameter_added_to_a_method_is_a_major() -> None:
    search = _search()
    added = param("scope", "str", "Where to look.")
    grown = _with_method("chat", search.model_copy(update={"params": (*search.params, added)}))

    problem = _versioned(grown, MINOR_UP).problem_since(LOCKED)

    assert problem is not None and "param:chat.search(scope)" in problem
    assert _versioned(grown, MAJOR_UP).problem_since(LOCKED) is None


def test_a_required_field_a_caller_must_now_send_is_a_major() -> None:
    grown = _with_field("Composer", FieldSpec(name="tone", type="str", doc="The tone."))

    problem = _versioned(grown, MINOR_UP).problem_since(LOCKED)

    assert problem is not None and "field:Composer.tone" in problem


def test_a_required_field_the_host_now_reports_is_a_minor() -> None:
    grown = _with_field("Account", FieldSpec(name="team", type="str", doc="The team."))

    assert _versioned(grown, HOST_SCHEMA.version).problem_since(LOCKED) is not None
    assert _versioned(grown, MINOR_UP).problem_since(LOCKED) is None


def test_a_new_method_with_new_input_types_is_a_minor() -> None:
    root = HOST_SCHEMA.objects[0]
    added = MethodSpec(
        name="greet",
        params=(param("whom", "Account", "Who to greet."),),
        doc="Greet someone.",
    )
    grown = _with_object(root.model_copy(update={"methods": (*root.methods, added)}))

    assert _versioned(grown, MINOR_UP).problem_since(LOCKED) is None


def test_rewording_a_member_changes_no_member() -> None:
    reworded = _with_method("chat", _search().model_copy(update={"doc": "Find messages."}))

    assert SchemaShape.of(reworded) == LOCKED


def test_a_stage_two_member_is_not_a_promise_until_it_is_built() -> None:
    root = HOST_SCHEMA.objects[0]
    planned = prop("plan", "str", "A plan.", stage=2)
    defined = _with_object(root.model_copy(update={"properties": (*root.properties, planned)}))
    built = _with_object(
        root.model_copy(
            update={"properties": (*root.properties, planned.model_copy(update={"stage": 1}))}
        )
    )

    assert SchemaShape.of(defined) == LOCKED
    assert _versioned(built, HOST_SCHEMA.version).problem_since(LOCKED) is not None
    assert _versioned(built, MINOR_UP).problem_since(LOCKED) is None


def test_the_version_never_goes_back() -> None:
    back = f"{MAJOR}.{MINOR - 1}.0" if MINOR else f"{MAJOR - 1}.0.0"

    problem = _versioned(HOST_SCHEMA, back).problem_since(LOCKED)

    assert problem == f"the host schema went back from {HOST_SCHEMA.version} to {back}"


def test_a_wording_release_may_take_a_patch_version() -> None:
    assert _versioned(HOST_SCHEMA, PATCH_UP).problem_since(LOCKED) is None
