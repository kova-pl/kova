"""Typed model shared by the WIT parser, validator, and generators."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Iterable


PRIMITIVES = frozenset(
    {
        "bool",
        "u8",
        "u16",
        "u32",
        "u64",
        "s8",
        "s16",
        "s32",
        "s64",
        "f32",
        "f64",
        "char",
        "string",
    }
)

_PACKAGE_RE = re.compile(
    r"^(?P<namespace>[a-z0-9][a-z0-9-]*):(?P<name>[a-z0-9][a-z0-9-]*)"
    r"(?:@(?P<version>[0-9A-Za-z][0-9A-Za-z.+-]*))?$"
)


class WitError(ValueError):
    """A source-located WIT parse or validation error."""

    def __init__(self, message: str, location: "Location | None" = None):
        self.message = message
        self.location = location
        if location is None:
            super().__init__(message)
        else:
            super().__init__(f"{location}: {message}")


@dataclass(frozen=True, order=True)
class Location:
    file: str
    line: int
    column: int

    def __str__(self) -> str:
        return f"{self.file}:{self.line}:{self.column}"


@dataclass(frozen=True, order=True)
class PackageId:
    namespace: str
    name: str
    version: str

    @classmethod
    def parse(cls, text: str, location: Location | None = None) -> "PackageId":
        match = _PACKAGE_RE.fullmatch(text)
        if not match or not match.group("version"):
            raise WitError(f"invalid pinned package id {text!r}", location)
        return cls(
            match.group("namespace"),
            match.group("name"),
            match.group("version"),
        )

    def __str__(self) -> str:
        return f"{self.namespace}:{self.name}@{self.version}"


@dataclass(frozen=True, order=True)
class InterfaceId:
    package: PackageId
    name: str

    @classmethod
    def parse(cls, text: str, location: Location | None = None) -> "InterfaceId":
        package_text, separator, name = text.partition("/")
        if not separator or not name or "/" in name:
            raise WitError(f"invalid interface id {text!r}", location)
        if "@" not in package_text:
            short_name, marker, version = name.partition("@")
            if not marker or not short_name or not version:
                raise WitError(f"invalid interface id {text!r}", location)
            package_text = package_text + "@" + version
            name = short_name
        return cls(PackageId.parse(package_text, location), name)

    def __str__(self) -> str:
        return f"{self.package}/{self.name}"

    @property
    def component_id(self) -> str:
        return (
            f"{self.package.namespace}:{self.package.name}/"
            f"{self.name}@{self.package.version}"
        )

    @property
    def short_name(self) -> str:
        return self.name


@dataclass(frozen=True, order=True)
class WorldId:
    package: PackageId
    name: str

    @classmethod
    def parse(cls, text: str, location: Location | None = None) -> "WorldId":
        package_text, separator, name = text.partition("/")
        if not separator or not name or "/" in name:
            raise WitError(f"invalid world id {text!r}", location)
        if "@" not in package_text:
            short_name, marker, version = name.partition("@")
            if not marker or not short_name or not version:
                raise WitError(f"invalid world id {text!r}", location)
            package_text = package_text + "@" + version
            name = short_name
        return cls(PackageId.parse(package_text, location), name)

    def __str__(self) -> str:
        return f"{self.package}/{self.name}"

    @property
    def component_id(self) -> str:
        return (
            f"{self.package.namespace}:{self.package.name}/"
            f"{self.name}@{self.package.version}"
        )


@dataclass(frozen=True)
class TypeExpr:
    """A WIT type expression.

    ``kind`` is one of ``primitive``, ``named``, ``unit``, ``list``,
    ``option``, ``result``, ``tuple``, ``own``, ``borrow``, ``future``, or
    ``stream``. ``args`` contains nested types in source order.
    """

    kind: str
    name: str | None = None
    args: tuple["TypeExpr", ...] = ()

    @classmethod
    def primitive(cls, name: str) -> "TypeExpr":
        return cls("primitive", name=name)

    @classmethod
    def named(cls, name: str) -> "TypeExpr":
        return cls("named", name=normalize_name(name))

    @classmethod
    def unit(cls) -> "TypeExpr":
        return cls("unit")

    def render(self) -> str:
        if self.kind in {"primitive", "named"}:
            return self.name or ""
        if self.kind == "unit":
            return "_"
        if self.kind in {"own", "borrow", "future", "stream"}:
            return f"{self.kind}<{self.args[0].render()}>"
        if self.kind == "tuple":
            return "tuple<" + ", ".join(arg.render() for arg in self.args) + ">"
        if self.kind == "result":
            return "result<" + ", ".join(arg.render() for arg in self.args) + ">"
        return f"{self.kind}<" + ", ".join(arg.render() for arg in self.args) + ">"


@dataclass(frozen=True)
class Param:
    name: str
    type: TypeExpr
    location: Location


@dataclass(frozen=True)
class Function:
    name: str
    params: tuple[Param, ...]
    result: TypeExpr | None
    location: Location
    kind: str = "function"
    resource: str | None = None


@dataclass(frozen=True)
class Field:
    name: str
    type: TypeExpr
    location: Location


@dataclass(frozen=True)
class Case:
    name: str
    payload: TypeExpr | None
    location: Location


@dataclass(frozen=True)
class TypeDef:
    name: str
    kind: str
    location: Location
    fields: tuple[Field, ...] = ()
    cases: tuple[Case, ...] = ()
    flags: tuple[str, ...] = ()
    target: TypeExpr | None = None
    functions: tuple[Function, ...] = ()


@dataclass(frozen=True)
class UseDecl:
    target: str
    names: tuple[tuple[str, str], ...]
    location: Location


@dataclass
class InterfaceDecl:
    package: PackageId
    name: str
    location: Location
    uses: list[UseDecl] = field(default_factory=list)
    types: list[TypeDef] = field(default_factory=list)
    functions: list[Function] = field(default_factory=list)

    @property
    def id(self) -> InterfaceId:
        return InterfaceId(self.package, self.name)


@dataclass(frozen=True)
class WorldFunctionItem:
    name: str
    function: Function
    location: Location


@dataclass(frozen=True)
class WorldInterfaceItem:
    target: str
    location: Location


@dataclass(frozen=True)
class WorldInclude:
    target: str
    location: Location


WorldItem = WorldInterfaceItem | WorldFunctionItem


@dataclass
class WorldDecl:
    package: PackageId
    name: str
    location: Location
    imports: list[WorldItem] = field(default_factory=list)
    exports: list[WorldItem] = field(default_factory=list)
    includes: list[WorldInclude] = field(default_factory=list)

    @property
    def id(self) -> WorldId:
        return WorldId(self.package, self.name)


@dataclass
class ParsedFile:
    path: str
    package: PackageId
    interfaces: list[InterfaceDecl] = field(default_factory=list)
    worlds: list[WorldDecl] = field(default_factory=list)


def normalize_name(name: str) -> str:
    return name[1:] if name.startswith("%") else name


def walk_type(expr: TypeExpr | None) -> Iterable[TypeExpr]:
    if expr is None:
        return
    yield expr
    for arg in expr.args:
        yield from walk_type(arg)


def pascal_case(name: str) -> str:
    parts = re.split(r"[^0-9A-Za-z]+", normalize_name(name))
    return "".join(part[:1].upper() + part[1:] for part in parts if part)


def snake_case(name: str) -> str:
    normalized = normalize_name(name)
    value = re.sub(r"[^0-9A-Za-z]+", "_", normalized).strip("_")
    if not value:
        return "anonymous"
    if value[0].isdigit():
        value = "_" + value
    return value.lower()
