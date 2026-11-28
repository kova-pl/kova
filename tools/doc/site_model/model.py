"""Immutable input and output records for the Kovar documentation site model."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence


SITE_SCHEMA = "kovar.doc.site.v1"
SEARCH_SCHEMA = "kovar.doc.search.v1"


class InvalidSiteInput(ValueError):
    """Raised when a documentation source record is structurally invalid."""


class SiteModelError(ValueError):
    """Raised by strict builds when diagnostics contain errors."""

    def __init__(self, diagnostics: Sequence["Diagnostic"]):
        self.diagnostics = tuple(diagnostics)
        super().__init__(
            "; ".join(f"{item.code}: {item.message}" for item in self.diagnostics)
        )


def _as_tuple(value: Iterable[Any] | None) -> tuple[Any, ...]:
    if value is None:
        return ()
    return tuple(value)


def _text(mapping: Mapping[str, Any], *names: str, default: str = "") -> str:
    for name in names:
        value = mapping.get(name)
        if value is not None:
            return str(value)
    return default


@dataclass(frozen=True)
class Import:
    """A module-local alias for a package, module, or symbol."""

    alias: str
    target: str

    @classmethod
    def from_value(cls, alias: str, value: Any) -> "Import":
        if isinstance(value, Mapping):
            return cls(
                alias=str(value.get("alias", alias)),
                target=str(value.get("target", "")),
            )
        return cls(alias=str(alias), target=str(value))


@dataclass(frozen=True)
class Link:
    """A documentation link attached to a package, module, or symbol."""

    target: str
    label: str = ""

    @classmethod
    def from_value(cls, value: Any) -> "Link":
        if isinstance(value, Mapping):
            return cls(
                target=str(value.get("target", "")),
                label=_text(value, "label", "text"),
            )
        return cls(target=str(value))


@dataclass(frozen=True)
class Symbol:
    """A documented Kovar declaration or declaration member."""

    name: str
    kind: str
    anchor: str | None = None
    signature: str = ""
    summary: str = ""
    documentation: str = ""
    aliases: tuple[str, ...] = ()
    links: tuple[Link, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "aliases", tuple(str(alias) for alias in self.aliases))
        object.__setattr__(self, "links", tuple(_coerce_link(link) for link in self.links))

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "Symbol":
        return cls(
            name=str(value.get("name", "")),
            kind=str(value.get("kind", "")),
            anchor=(
                str(value["anchor"])
                if value.get("anchor") is not None
                else None
            ),
            signature=str(value.get("signature", "")),
            summary=str(value.get("summary", "")),
            documentation=_text(value, "documentation", "doc"),
            aliases=tuple(str(alias) for alias in value.get("aliases", ())),
            links=tuple(Link.from_value(link) for link in value.get("links", ())),
        )


@dataclass(frozen=True)
class Module:
    """One documentation page inside a package."""

    name: str
    title: str = ""
    documentation: str = ""
    symbols: tuple[Symbol, ...] = ()
    imports: tuple[Import, ...] = ()
    links: tuple[Link, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "symbols", tuple(_coerce_symbol(item) for item in self.symbols)
        )
        object.__setattr__(self, "imports", tuple(_coerce_import(item) for item in self.imports))
        object.__setattr__(self, "links", tuple(_coerce_link(item) for item in self.links))

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "Module":
        imports: list[Import] = []
        raw_imports = value.get("imports", ())
        if isinstance(raw_imports, Mapping):
            imports.extend(
                Import.from_value(alias, target)
                for alias, target in raw_imports.items()
            )
        else:
            for item in raw_imports:
                if isinstance(item, Mapping):
                    imports.append(
                        Import(
                            alias=str(item.get("alias", "")),
                            target=str(item.get("target", "")),
                        )
                    )
                else:
                    alias, separator, target = str(item).partition("=")
                    if not separator:
                        raise InvalidSiteInput(
                            f"module {value.get('name', '')!r} has an import without '='"
                        )
                    imports.append(Import(alias=alias.strip(), target=target.strip()))
        return cls(
            name=str(value.get("name", "")),
            title=str(value.get("title", "")),
            documentation=_text(value, "documentation", "doc"),
            symbols=tuple(
                Symbol.from_mapping(symbol) for symbol in value.get("symbols", ())
            ),
            imports=tuple(imports),
            links=tuple(Link.from_value(link) for link in value.get("links", ())),
        )


@dataclass(frozen=True)
class Package:
    """A Kovar package and all modules included in the documentation site."""

    name: str
    title: str = ""
    documentation: str = ""
    modules: tuple[Module, ...] = ()
    links: tuple[Link, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "modules", tuple(_coerce_module(item) for item in self.modules)
        )
        object.__setattr__(self, "links", tuple(_coerce_link(item) for item in self.links))

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "Package":
        return cls(
            name=str(value.get("name", "")),
            title=str(value.get("title", "")),
            documentation=_text(value, "documentation", "doc"),
            modules=tuple(
                Module.from_mapping(module) for module in value.get("modules", ())
            ),
            links=tuple(Link.from_value(link) for link in value.get("links", ())),
        )


def _coerce_link(value: Link | Mapping[str, Any] | str) -> Link:
    return value if isinstance(value, Link) else Link.from_value(value)


def _coerce_import(value: Import | Mapping[str, Any] | str) -> Import:
    if isinstance(value, Import):
        return value
    if isinstance(value, Mapping):
        return Import(
            alias=str(value.get("alias", "")),
            target=str(value.get("target", "")),
        )
    alias, separator, target = str(value).partition("=")
    if not separator:
        raise InvalidSiteInput(f"import {value!r} must use 'alias=target'")
    return Import(alias=alias.strip(), target=target.strip())


def _coerce_symbol(value: Symbol | Mapping[str, Any]) -> Symbol:
    return value if isinstance(value, Symbol) else Symbol.from_mapping(value)


def _coerce_module(value: Module | Mapping[str, Any]) -> Module:
    return value if isinstance(value, Module) else Module.from_mapping(value)


def packages_from_mapping(value: Any) -> tuple[Package, ...]:
    """Decode a JSON-compatible site document or package list."""

    if isinstance(value, Mapping):
        packages = value.get("packages", ())
    else:
        packages = value
    if not isinstance(packages, Sequence) or isinstance(packages, (str, bytes)):
        raise InvalidSiteInput("site document must contain a 'packages' list")
    return tuple(Package.from_mapping(package) for package in packages)


@dataclass(frozen=True)
class Diagnostic:
    code: str
    severity: str
    subject: str
    message: str
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "details": dict(self.details),
            "message": self.message,
            "severity": self.severity,
            "subject": self.subject,
        }


@dataclass(frozen=True)
class SitePackage:
    name: str
    title: str
    documentation: str
    page_id: str
    slug: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "documentation": self.documentation,
            "name": self.name,
            "page_id": self.page_id,
            "slug": self.slug,
            "title": self.title,
        }


@dataclass(frozen=True)
class SitePage:
    id: str
    kind: str
    canonical_name: str
    package: str
    module: str
    title: str
    url: str
    documentation: str
    symbol_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_name": self.canonical_name,
            "documentation": self.documentation,
            "id": self.id,
            "kind": self.kind,
            "module": self.module,
            "package": self.package,
            "symbol_ids": list(self.symbol_ids),
            "title": self.title,
            "url": self.url,
        }


@dataclass(frozen=True)
class SiteSymbol:
    id: str
    canonical_name: str
    name: str
    kind: str
    package: str
    module: str
    page_id: str
    anchor: str
    url: str
    signature: str
    summary: str
    documentation: str
    aliases: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "aliases": list(self.aliases),
            "anchor": self.anchor,
            "canonical_name": self.canonical_name,
            "documentation": self.documentation,
            "id": self.id,
            "kind": self.kind,
            "module": self.module,
            "name": self.name,
            "package": self.package,
            "page_id": self.page_id,
            "signature": self.signature,
            "summary": self.summary,
            "url": self.url,
        }


@dataclass(frozen=True)
class ResolvedLink:
    source_id: str
    source_page_id: str
    target: str
    label: str
    status: str
    kind: str
    page_id: str
    anchor: str
    href: str
    url: str
    diagnostic: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "anchor": self.anchor,
            "diagnostic": self.diagnostic,
            "href": self.href,
            "kind": self.kind,
            "label": self.label,
            "page_id": self.page_id,
            "source_id": self.source_id,
            "source_page_id": self.source_page_id,
            "status": self.status,
            "target": self.target,
            "url": self.url,
        }


@dataclass(frozen=True)
class SearchEntry:
    id: str
    page_id: str
    symbol_id: str
    name: str
    kind: str
    package: str
    module: str
    url: str
    anchor: str
    signature: str
    text: str
    aliases: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "aliases": list(self.aliases),
            "anchor": self.anchor,
            "id": self.id,
            "kind": self.kind,
            "module": self.module,
            "name": self.name,
            "package": self.package,
            "page_id": self.page_id,
            "signature": self.signature,
            "symbol_id": self.symbol_id,
            "text": self.text,
            "url": self.url,
        }


@dataclass(frozen=True)
class SearchIndex:
    entries: tuple[SearchEntry, ...]
    schema: str = SEARCH_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "entries": [entry.to_dict() for entry in self.entries],
            "schema": self.schema,
        }

    def to_json(self) -> str:
        from .serialize import canonical_json

        return canonical_json(self.to_dict())


@dataclass(frozen=True)
class SiteModel:
    site_name: str
    packages: tuple[SitePackage, ...]
    pages: tuple[SitePage, ...]
    symbols: tuple[SiteSymbol, ...]
    links: tuple[ResolvedLink, ...]
    diagnostics: tuple[Diagnostic, ...]
    search_index: SearchIndex
    schema: str = SITE_SCHEMA

    @property
    def errors(self) -> tuple[Diagnostic, ...]:
        return tuple(item for item in self.diagnostics if item.severity == "error")

    @property
    def ok(self) -> bool:
        return not self.errors

    def raise_for_errors(self) -> None:
        if self.errors:
            raise SiteModelError(self.errors)

    def to_dict(self) -> dict[str, Any]:
        return {
            "diagnostics": [item.to_dict() for item in self.diagnostics],
            "links": [item.to_dict() for item in self.links],
            "packages": [item.to_dict() for item in self.packages],
            "pages": [item.to_dict() for item in self.pages],
            "schema": self.schema,
            "search_index": self.search_index.to_dict(),
            "site_name": self.site_name,
            "symbols": [item.to_dict() for item in self.symbols],
        }

    def to_json(self) -> str:
        from .serialize import canonical_json

        return canonical_json(self.to_dict())
