"""The members a host schema version stands for: ``docs/host-schema.shape.json``.

An added member is a minor version, a changed or removed one a major
(EXTENSIBILITY §8); so is a required parameter or input field added to
something that existed. A stage-2 member is not a promise until built.
``make contracts`` refuses to record members under an unchanged version.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict

from igni_core.extensions.host.spec import HostSchema, MethodSpec, PropertySpec, type_words

__all__ = ["SHAPE", "SchemaShape"]

#: Where the shape of the last version is kept, beside the published schema.
SHAPE = Path(__file__).resolve().parents[4] / "docs" / "host-schema.shape.json"

_REQUIRED = '"optional":false'


def _semver(version: str) -> tuple[int, int, int]:
    major, minor, patch = (int(part) for part in version.split("."))
    return major, minor, patch


def _line(key: str, signature: str) -> str:
    return f"{key} {signature}"


def _key(line: str) -> str:
    return line.split(" ", 1)[0]


def _named(keys: list[str]) -> str:
    shown = ", ".join(keys[:10])
    return f"{shown} and {len(keys) - 10} more" if len(keys) > 10 else shown


def _owner(key: str) -> str:
    """``param:chat.post(text)`` → ``member:chat.post``; ``field:T.f`` → ``type:T``."""
    kind, _, rest = key.partition(":")
    if kind == "param":
        return f"member:{rest.split('(', 1)[0]}"
    if kind == "field":
        return f"type:{rest.rsplit('.', 1)[0]}"
    return ""


class SchemaShape(BaseModel):
    """A schema's version and its members, one line each, without their docs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    members: tuple[str, ...]
    inputs: tuple[str, ...]

    @classmethod
    def of(cls, schema: HostSchema) -> SchemaShape:
        """The shape of ``schema``."""
        lines = [_line(f"permission:{p.name}", "{}") for p in schema.permissions]
        roots: list[str] = []
        inputs: list[str] = []
        for spec in schema.objects:
            lines.append(
                _line(
                    f"object:{spec.path}",
                    spec.model_dump_json(include={"permission", "per_window", "per_session"}),
                )
            )
            prefix = f"{spec.path}." if spec.path else ""
            for member in (*spec.properties, *spec.signals, *spec.methods):
                if member.stage == 2:
                    continue
                name = f"{prefix}{member.name}"
                kind = type(member).__name__.removesuffix("Spec").lower()
                body = member.model_dump_json(exclude={"name", "doc", "params", "stage"})
                lines.append(_line(f"member:{name}", f"{kind} {body}"))
                if isinstance(member, MethodSpec):
                    for p in member.params:
                        key = f"param:{name}({p.name})"
                        lines.append(_line(key, p.model_dump_json(exclude={"name", "doc"})))
                        inputs.append(key)
                        roots.extend(type_words(p.type))
                if isinstance(member, PropertySpec) and member.writable:
                    roots.extend(type_words(member.type))
        for named in schema.types:
            lines.append(_line(f"type:{named.name}", "{}"))
            lines.extend(
                _line(f"field:{named.name}.{f.name}", f.model_dump_json(exclude={"name", "doc"}))
                for f in named.fields
            )
        inputs.extend(cls._input_fields(schema, roots))
        return cls(
            version=schema.version, members=tuple(sorted(lines)), inputs=tuple(sorted(inputs))
        )

    @staticmethod
    def _input_fields(schema: HostSchema, roots: list[str]) -> list[str]:
        """The fields of every type a caller hands the host, followed through its fields."""
        seen: set[str] = set()
        pending = list(roots)
        keys: list[str] = []
        while pending:
            name = pending.pop()
            spec = schema.type(name)
            if name in seen or spec is None:
                continue
            seen.add(name)
            for f in spec.fields:
                keys.append(f"field:{name}.{f.name}")
                pending.extend(type_words(f.type))
        return keys

    @classmethod
    def locked(cls) -> SchemaShape:
        """The shape recorded for the last version."""
        return cls.model_validate_json(SHAPE.read_text())

    def render(self) -> str:
        """The shape as the file holds it."""
        return self.model_dump_json(indent=2) + "\n"

    def write(self) -> Path:
        """Record this shape in :data:`SHAPE`; where it went."""
        SHAPE.write_text(self.render())
        return SHAPE

    def problem_since(self, locked: SchemaShape) -> str | None:
        """Why this version does not follow from ``locked``'s, or None when it does."""
        before = {_key(line): line for line in locked.members}
        now = {_key(line): line for line in self.members}
        removed = sorted(k for k in before if k not in now)
        changed = sorted(k for k in before if k in now and before[k] != now[k])
        added = sorted(k for k in now if k not in before)
        required = sorted(
            k for k in added if k in self.inputs and _REQUIRED in now[k] and _owner(k) in before
        )
        old, new = _semver(locked.version), _semver(self.version)
        if new < old:
            return f"the host schema went back from {locked.version} to {self.version}"
        breaking = [*removed, *changed, *required]
        if breaking and new[0] <= old[0]:
            return (
                f"the host schema changed or removed members since {locked.version} "
                f"({_named(breaking)}) and is still {self.version}: that is a major version"
            )
        if added and new[:2] <= old[:2]:
            return (
                f"the host schema added members since {locked.version} "
                f"({_named(added)}) and is still {self.version}: that is a minor version"
            )
        return None
