"""A small, dependency-free parser for the WIT subset used by DWU 158."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

from .model import (
    Case,
    Field,
    Function,
    InterfaceDecl,
    Location,
    PackageId,
    Param,
    ParsedFile,
    PRIMITIVES,
    TypeDef,
    TypeExpr,
    UseDecl,
    WitError,
    WorldDecl,
    WorldFunctionItem,
    WorldInclude,
    WorldInterfaceItem,
    normalize_name,
)


_VERSION_RE = re.compile(
    r"[0-9]+(?:\.[0-9A-Za-z-]+)*(?:\+[0-9A-Za-z.-]+)?"
)
_IDENT_RE = re.compile(r"%?[A-Za-z_][A-Za-z0-9_-]*")
_GENERIC_TYPES = frozenset(
    {"list", "option", "result", "tuple", "own", "borrow", "future", "stream"}
)


@dataclass(frozen=True)
class Token:
    kind: str
    value: str
    location: Location


def lex(text: str, path: str) -> list[Token]:
    tokens: list[Token] = []
    index = 0
    line = 1
    column = 1
    length = len(text)

    def location() -> Location:
        return Location(path, line, column)

    def advance(value: str) -> None:
        nonlocal line, column
        newlines = value.count("\n")
        if newlines:
            line += newlines
            column = len(value.rsplit("\n", 1)[-1]) + 1
        else:
            column += len(value)

    while index < length:
        char = text[index]
        if char.isspace():
            start = index
            while index < length and text[index].isspace():
                index += 1
            advance(text[start:index])
            continue
        if text.startswith("//", index):
            start = index
            newline = text.find("\n", index)
            index = length if newline < 0 else newline
            advance(text[start:index])
            continue
        if text.startswith("/*", index):
            end = text.find("*/", index + 2)
            if end < 0:
                raise WitError("unterminated block comment", location())
            start = index
            index = end + 2
            advance(text[start:index])
            continue
        if text.startswith("->", index):
            tokens.append(Token("punct", "->", location()))
            index += 2
            column += 2
            continue
        if char in "{}()<>,:;.=/@":
            tokens.append(Token("punct", char, location()))
            index += 1
            column += 1
            continue
        if char.isdigit():
            match = _VERSION_RE.match(text, index)
            if not match:
                raise WitError(f"unexpected character {char!r}", location())
            value = match.group(0)
            tokens.append(Token("version", value, location()))
            index = match.end()
            column += len(value)
            continue
        if char.isalpha() or char in "_%":
            match = _IDENT_RE.match(text, index)
            if not match:
                raise WitError(f"unexpected character {char!r}", location())
            value = match.group(0)
            if value == "%":
                raise WitError("expected an identifier after '%'", location())
            tokens.append(Token("ident", value, location()))
            index = match.end()
            column += len(value)
            continue
        raise WitError(f"unexpected character {char!r}", location())
    tokens.append(Token("eof", "", Location(path, line, column)))
    return tokens


class Parser:
    def __init__(self, tokens: list[Token], path: str):
        self.tokens = tokens
        self.path = path
        self.index = 0

    @property
    def current(self) -> Token:
        return self.tokens[self.index]

    def peek(self, offset: int = 1) -> Token:
        position = min(self.index + offset, len(self.tokens) - 1)
        return self.tokens[position]

    def at(self, value: str) -> bool:
        return self.current.value == value

    def accept(self, value: str) -> Token | None:
        if self.at(value):
            token = self.current
            self.index += 1
            return token
        return None

    def expect(self, value: str) -> Token:
        token = self.accept(value)
        if token is None:
            raise WitError(
                f"expected {value!r}, found {self.current.value!r}",
                self.current.location,
            )
        return token

    def expect_ident(self) -> Token:
        if self.current.kind != "ident":
            raise WitError(
                f"expected an identifier, found {self.current.value!r}",
                self.current.location,
            )
        token = self.current
        self.index += 1
        return token

    def expect_version(self) -> str:
        if self.current.kind != "version":
            raise WitError(
                f"expected a version, found {self.current.value!r}",
                self.current.location,
            )
        token = self.current
        self.index += 1
        return token.value

    def skip_annotations(self) -> None:
        while self.accept("@"):
            self.expect_ident()
            if self.accept("("):
                depth = 1
                while depth:
                    if self.current.kind == "eof":
                        raise WitError(
                            "unterminated annotation",
                            self.current.location,
                        )
                    if self.accept("("):
                        depth += 1
                    elif self.accept(")"):
                        depth -= 1
                    else:
                        self.index += 1

    def parse_package_id(self, *, version_required: bool = True) -> PackageId:
        namespace = self.expect_ident().value
        self.expect(":")
        name = self.expect_ident().value
        version = "0.0.0"
        if self.accept("@"):
            version = self.expect_version()
        elif version_required:
            raise WitError(
                "pinned packages require an explicit version",
                self.current.location,
            )
        try:
            return PackageId(namespace, name, version)
        except ValueError as error:
            raise WitError(str(error), self.current.location) from error

    def parse_reference(self, *, allow_local: bool) -> str:
        first = self.expect_ident().value
        if self.accept(":"):
            package = self.expect_ident().value
            version_before = self.expect_version() if self.accept("@") else None
            self.expect("/")
            interface = self.expect_ident().value
            version_after = self.expect_version() if self.accept("@") else None
            version = version_after or version_before
            if version is None:
                raise WitError(
                    "fully-qualified references require a version",
                    self.current.location,
                )
            if (
                version_before is not None
                and version_after is not None
                and version_before != version_after
            ):
                raise WitError(
                    "conflicting versions in qualified reference",
                    self.current.location,
                )
            return f"{first}:{package}@{version}/{interface}"
        if not allow_local:
            raise WitError(
                "expected a fully-qualified interface or world",
                self.current.location,
            )
        return first

    def parse_type(self) -> TypeExpr:
        token = self.expect_ident()
        name = normalize_name(token.value)
        if name == "_":
            return TypeExpr.unit()
        if name in PRIMITIVES:
            return TypeExpr.primitive(name)
        if name in _GENERIC_TYPES:
            if name == "result" and not self.at("<"):
                return TypeExpr("result")
            if not self.at("<"):
                if name in {"future", "stream"}:
                    return TypeExpr(name)
                raise WitError(
                    f"{name} requires type arguments",
                    self.current.location,
                )
            self.expect("<")
            args: list[TypeExpr] = []
            if not self.at(">"):
                while True:
                    args.append(self.parse_type())
                    if not self.accept(","):
                        break
                    if self.at(">"):
                        break
            self.expect(">")
            expected = {
                "list": {1},
                "option": {1},
                "result": {0, 1, 2},
                "tuple": set(range(1, 65)),
                "own": {1},
                "borrow": {1},
                "future": {0, 1},
                "stream": {0, 1},
            }[name]
            if len(args) not in expected:
                raise WitError(
                    f"{name} has an invalid number of type arguments",
                    token.location,
                )
            return TypeExpr(name, args=tuple(args))
        return TypeExpr.named(name)

    def parse_params(self) -> tuple[Param, ...]:
        self.expect("(")
        params: list[Param] = []
        if self.accept(")"):
            return ()
        while True:
            name = normalize_name(self.expect_ident().value)
            self.expect(":")
            params.append(Param(name, self.parse_type(), self.current.location))
            if not self.accept(","):
                break
            if self.at(")"):
                break
        self.expect(")")
        return tuple(params)

    def parse_function_after_name(
        self,
        name: str,
        location: Location,
        *,
        kind: str = "function",
        resource: str | None = None,
        allow_static: bool = False,
    ) -> Function:
        if allow_static:
            self.accept("static")
        self.expect("func")
        params = self.parse_params()
        result: TypeExpr | None = None
        if self.accept("->"):
            result = self.parse_type()
        self.expect(";")
        return Function(
            name,
            params,
            result,
            location,
            kind=kind,
            resource=resource,
        )

    def parse_use(self) -> UseDecl:
        location = self.expect("use").location
        target = self.parse_reference(allow_local=True)
        self.expect(".")
        self.expect("{")
        names: list[tuple[str, str]] = []
        if not self.at("}"):
            while True:
                imported = normalize_name(self.expect_ident().value)
                local = imported
                if self.current.kind == "ident" and self.current.value == "as":
                    self.index += 1
                    local = normalize_name(self.expect_ident().value)
                names.append((imported, local))
                if not self.accept(","):
                    break
                if self.at("}"):
                    break
        self.expect("}")
        self.expect(";")
        return UseDecl(target, tuple(names), location)

    def parse_record(self) -> TypeDef:
        location = self.expect("record").location
        name = normalize_name(self.expect_ident().value)
        self.expect("{")
        fields: list[Field] = []
        while not self.at("}"):
            self.skip_annotations()
            field_name = normalize_name(self.expect_ident().value)
            self.expect(":")
            field_type = self.parse_type()
            fields.append(Field(field_name, field_type, location))
            if not self.accept(","):
                break
        self.expect("}")
        return TypeDef(name, "record", location, fields=tuple(fields))

    def parse_variant(self) -> TypeDef:
        location = self.expect("variant").location
        name = normalize_name(self.expect_ident().value)
        self.expect("{")
        cases: list[Case] = []
        while not self.at("}"):
            self.skip_annotations()
            case_name = normalize_name(self.expect_ident().value)
            payload = None
            if self.accept("("):
                payload = self.parse_type()
                self.expect(")")
            cases.append(Case(case_name, payload, location))
            if not self.accept(","):
                break
        self.expect("}")
        return TypeDef(name, "variant", location, cases=tuple(cases))

    def parse_enum(self) -> TypeDef:
        location = self.expect("enum").location
        name = normalize_name(self.expect_ident().value)
        self.expect("{")
        cases: list[Case] = []
        while not self.at("}"):
            self.skip_annotations()
            case_name = normalize_name(self.expect_ident().value)
            cases.append(Case(case_name, None, location))
            if not self.accept(","):
                break
        self.expect("}")
        return TypeDef(name, "enum", location, cases=tuple(cases))

    def parse_flags(self) -> TypeDef:
        location = self.expect("flags").location
        name = normalize_name(self.expect_ident().value)
        self.expect("{")
        values: list[str] = []
        while not self.at("}"):
            self.skip_annotations()
            values.append(normalize_name(self.expect_ident().value))
            if not self.accept(","):
                break
        self.expect("}")
        return TypeDef(name, "flags", location, flags=tuple(values))

    def parse_alias(self) -> TypeDef:
        location = self.expect("type").location
        name = normalize_name(self.expect_ident().value)
        self.expect("=")
        target = self.parse_type()
        self.expect(";")
        return TypeDef(name, "alias", location, target=target)

    def parse_resource(self) -> TypeDef:
        location = self.expect("resource").location
        name = normalize_name(self.expect_ident().value)
        if self.accept(";"):
            return TypeDef(name, "resource", location)
        self.expect("{")
        functions: list[Function] = []
        while not self.at("}"):
            self.skip_annotations()
            if self.at("constructor"):
                function_location = self.current.location
                self.index += 1
                params = self.parse_params()
                self.expect(";")
                functions.append(
                    Function(
                        "constructor",
                        params,
                        TypeExpr.named(name),
                        function_location,
                        kind="constructor",
                        resource=name,
                    )
                )
                continue
            function_name = normalize_name(self.expect_ident().value)
            function_location = self.current.location
            self.expect(":")
            kind = "static" if self.at("static") else "method"
            functions.append(
                self.parse_function_after_name(
                    function_name,
                    function_location,
                    kind=kind,
                    resource=name,
                    allow_static=True,
                )
            )
        self.expect("}")
        return TypeDef(
            name,
            "resource",
            location,
            functions=tuple(functions),
        )

    def parse_interface(self) -> InterfaceDecl:
        location = self.expect("interface").location
        name = normalize_name(self.expect_ident().value)
        self.expect("{")
        declaration = InterfaceDecl(
            PackageId("invalid", "invalid", "0.0.0"),
            name,
            location,
        )
        while not self.at("}"):
            self.skip_annotations()
            if self.at("use"):
                declaration.uses.append(self.parse_use())
            elif self.at("record"):
                declaration.types.append(self.parse_record())
            elif self.at("variant"):
                declaration.types.append(self.parse_variant())
            elif self.at("enum"):
                declaration.types.append(self.parse_enum())
            elif self.at("flags"):
                declaration.types.append(self.parse_flags())
            elif self.at("type"):
                declaration.types.append(self.parse_alias())
            elif self.at("resource"):
                declaration.types.append(self.parse_resource())
            elif self.current.kind == "ident":
                function_name = normalize_name(self.current.value)
                function_location = self.current.location
                self.index += 1
                self.expect(":")
                declaration.functions.append(
                    self.parse_function_after_name(
                        function_name,
                        function_location,
                    )
                )
            else:
                raise WitError(
                    f"unexpected interface item {self.current.value!r}",
                    self.current.location,
                )
        self.expect("}")
        return declaration

    def parse_world_item(self) -> WorldInterfaceItem | WorldFunctionItem:
        location = self.current.location
        if (
            self.current.kind == "ident"
            and self.peek().value == ":"
            and self.peek(2).value == "func"
        ):
            name = normalize_name(self.expect_ident().value)
            self.expect(":")
            function = self.parse_function_after_name(name, location)
            return WorldFunctionItem(name, function, location)
        target = self.parse_reference(allow_local=True)
        self.expect(";")
        return WorldInterfaceItem(target, location)

    def parse_world(self) -> WorldDecl:
        location = self.expect("world").location
        name = normalize_name(self.expect_ident().value)
        declaration = WorldDecl(
            PackageId("invalid", "invalid", "0.0.0"),
            name,
            location,
        )
        self.expect("{")
        while not self.at("}"):
            self.skip_annotations()
            direction = self.accept("import") or self.accept("export")
            if direction is not None:
                item = self.parse_world_item()
                if direction.value == "import":
                    declaration.imports.append(item)
                else:
                    declaration.exports.append(item)
                continue
            if self.accept("include"):
                target = self.parse_reference(allow_local=True)
                self.expect(";")
                declaration.includes.append(WorldInclude(target, location))
                continue
            if self.at("use"):
                raise WitError(
                    "world-level use is not supported; use an exported interface",
                    self.current.location,
                )
            raise WitError(
                f"unexpected world item {self.current.value!r}",
                self.current.location,
            )
        self.expect("}")
        return declaration

    def parse_file(self) -> ParsedFile:
        self.skip_annotations()
        package_location = self.expect("package").location
        package = self.parse_package_id()
        self.expect(";")
        parsed = ParsedFile(self.path, package)
        while self.current.kind != "eof":
            self.skip_annotations()
            if self.current.kind == "eof":
                break
            if self.at("interface"):
                declaration = self.parse_interface()
                declaration.package = package
                parsed.interfaces.append(declaration)
            elif self.at("world"):
                declaration = self.parse_world()
                declaration.package = package
                parsed.worlds.append(declaration)
            else:
                raise WitError(
                    f"unexpected package item {self.current.value!r}",
                    self.current.location,
                )
        if not parsed.interfaces and not parsed.worlds:
            raise WitError("package does not declare an interface or world", package_location)
        return parsed


def parse_file_text(text: str, path: str) -> ParsedFile:
    return Parser(lex(text, path), path).parse_file()


def parse_file(path: Path, *, root: Path | None = None) -> ParsedFile:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise WitError(f"cannot read WIT file: {error}") from error
    display = path.relative_to(root).as_posix() if root else path.name
    return parse_file_text(text, display)
