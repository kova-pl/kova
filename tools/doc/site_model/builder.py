"""Build a deterministic Kovar documentation model from multiple packages."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from .model import (
    Diagnostic,
    Import,
    InvalidSiteInput,
    Link,
    Module,
    Package,
    ResolvedLink,
    SearchEntry,
    SearchIndex,
    SiteModel,
    SiteModelError,
    SitePackage,
    SitePage,
    SiteSymbol,
    Symbol,
    packages_from_mapping,
)
from .slug import (
    page_url,
)


_EXTERNAL_SCHEMES = frozenset({"ftp", "http", "https", "mailto", "tel"})


@dataclass(frozen=True)
class _ModuleRecord:
    package: Package
    module: Module
    slug: str
    page: SitePage


@dataclass(frozen=True)
class _SymbolRecord:
    symbol: Symbol
    output: SiteSymbol
    page: SitePage


@dataclass(frozen=True)
class _LinkSource:
    source_id: str
    source_page: SitePage
    package: Package
    module: Module | None
    links: tuple[Link, ...]


@dataclass(frozen=True)
class _ModuleContext:
    package: Package
    module: Module
    page: SitePage
    imports: tuple[Import, ...]
    local_symbols: Mapping[str, tuple[SiteSymbol, ...]]


@dataclass(frozen=True)
class _Indexes:
    pages_by_id: Mapping[str, SitePage]
    pages_by_name: Mapping[str, tuple[SitePage, ...]]
    symbols_by_id: Mapping[str, SiteSymbol]
    symbols_by_name: Mapping[str, tuple[SiteSymbol, ...]]
    anchors_by_page: Mapping[str, Mapping[str, SiteSymbol]]
    modules_by_page: Mapping[str, _ModuleContext]


@dataclass(frozen=True)
class _Target:
    page: SitePage | None = None
    symbol: SiteSymbol | None = None


def _stable_input_key(value: Any) -> tuple[Any, ...]:
    if isinstance(value, Package):
        return (
            "package",
            value.name,
            value.title,
            value.documentation,
            tuple(sorted(_stable_input_key(link) for link in value.links)),
            tuple(sorted(_stable_input_key(module) for module in value.modules)),
        )
    if isinstance(value, Module):
        return (
            "module",
            value.name,
            value.title,
            value.documentation,
            tuple(sorted(_stable_input_key(link) for link in value.links)),
            tuple(sorted(_stable_input_key(item) for item in value.imports)),
            tuple(sorted(_stable_input_key(symbol) for symbol in value.symbols)),
        )
    if isinstance(value, Symbol):
        return (
            "symbol",
            value.name,
            value.kind,
            value.anchor or "",
            value.signature,
            value.summary,
            value.documentation,
            tuple(sorted(value.aliases)),
            tuple(sorted(_stable_input_key(link) for link in value.links)),
        )
    if isinstance(value, Import):
        return ("import", value.alias, value.target)
    if isinstance(value, Link):
        return ("link", value.target, value.label)
    return ("value", json.dumps(value, ensure_ascii=False, sort_keys=True))


def _diagnostic(
    diagnostics: list[Diagnostic],
    code: str,
    severity: str,
    subject: str,
    message: str,
    **details: Any,
) -> None:
    diagnostics.append(
        Diagnostic(
            code=code,
            severity=severity,
            subject=subject,
            message=message,
            details=details,
        )
    )


def _deduplicate(
    items: Iterable[Any],
    key: Callable[[Any], str],
    diagnostics: list[Diagnostic],
    code: str,
    noun: str,
) -> list[Any]:
    ordered = sorted(items, key=lambda item: (key(item), _stable_input_key(item)))
    unique: list[Any] = []
    seen: dict[str, int] = {}
    for item in ordered:
        item_key = key(item)
        seen[item_key] = seen.get(item_key, 0) + 1
        if seen[item_key] == 1:
            unique.append(item)
            continue
    for item_key, count in sorted(seen.items()):
        if count > 1:
            _diagnostic(
                diagnostics,
                code,
                "error",
                item_key,
                f"{noun} {item_key!r} appears {count} times; one deterministic record was kept",
                occurrences=count,
            )
    return unique


def _sorted_links(links: Iterable[Link]) -> tuple[Link, ...]:
    return tuple(
        sorted(
            set(links),
            key=lambda link: (link.target, link.label),
        )
    )


def _sorted_aliases(aliases: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted(set(aliases)))


def _normalize_text(text: str) -> str:
    return " ".join(text.split())


def _search_text(*parts: str) -> str:
    return " ".join(part for part in (_normalize_text(value) for value in parts) if part)


def _validate_packages(packages: Iterable[Package]) -> list[Package]:
    from .slug import validate_kind, validate_name

    validated: list[Package] = []
    for package in packages:
        validate_name(package.name, what="package")
        for module in package.modules:
            validate_name(module.name, what="module")
            for item in module.imports:
                validate_name(item.alias, what="import alias")
                validate_name(item.target, what="import target")
            for symbol in module.symbols:
                validate_name(symbol.name, what="symbol")
                validate_kind(symbol.kind)
                for alias in symbol.aliases:
                    validate_name(alias, what="symbol alias")
        validated.append(package)
    return validated


def _package_allocation(
    packages: Sequence[Package],
    diagnostics: list[Diagnostic],
) -> tuple[list[tuple[Package, str]], dict[str, str]]:
    from .slug import SlugAllocator, package_page_id, sanitize_slug

    allocator = SlugAllocator(case_sensitive=False)
    allocated: list[tuple[Package, str]] = []
    slugs: dict[str, str] = {}
    for package in packages:
        owner = package_page_id(package.name)
        allocation = allocator.allocate(
            sanitize_slug(package.name, "package"),
            owner,
        )
        slugs[package.name] = allocation.value
        allocated.append((package, allocation.value))
        if allocation.conflicts_with:
            _diagnostic(
                diagnostics,
                "url-collision",
                "warning",
                owner,
                (
                    f"package URL {allocation.requested!r} collides "
                    f"case-insensitively with {allocation.conflicts_with}; "
                    f"allocated {allocation.value!r}"
                ),
                scope="package",
                requested=allocation.requested,
                allocated=allocation.value,
                conflicts_with=allocation.conflicts_with,
            )
    return allocated, slugs


def _module_pages(
    package: Package,
    package_slug: str,
    diagnostics: list[Diagnostic],
) -> list[_ModuleRecord]:
    from .slug import (
        SlugAllocator,
        module_canonical_name,
        module_page_id,
        package_page_id,
        page_url,
        sanitize_slug,
    )

    modules = _deduplicate(
        package.modules,
        key=lambda module: module_canonical_name(package.name, module.name),
        diagnostics=diagnostics,
        code="duplicate-module",
        noun="module",
    )
    allocator = SlugAllocator(case_sensitive=False)
    allocator.reserve("index", package_page_id(package.name))
    records: list[_ModuleRecord] = []
    for module in modules:
        owner = module_page_id(package.name, module.name)
        allocation = allocator.allocate(
            sanitize_slug(module.name, "module"),
            owner,
        )
        imports_by_alias: dict[str, set[str]] = {}
        for item in module.imports:
            imports_by_alias.setdefault(item.alias, set()).add(item.target)
        for alias, targets in sorted(imports_by_alias.items()):
            if len(targets) > 1:
                _diagnostic(
                    diagnostics,
                    "duplicate-import",
                    "error",
                    owner,
                    (
                        f"import alias {alias!r} has multiple targets: "
                        f"{', '.join(sorted(targets))}"
                    ),
                    alias=alias,
                    targets=sorted(targets),
                )
        if allocation.conflicts_with:
            _diagnostic(
                diagnostics,
                "url-collision",
                "warning",
                owner,
                (
                    f"module URL {allocation.requested!r} collides "
                    f"case-insensitively with {allocation.conflicts_with}; "
                    f"allocated {allocation.value!r}"
                ),
                scope="module",
                requested=allocation.requested,
                allocated=allocation.value,
                conflicts_with=allocation.conflicts_with,
            )
        canonical = module_canonical_name(package.name, module.name)
        page = SitePage(
            id=owner,
            kind="module",
            canonical_name=canonical,
            package=package.name,
            module=module.name,
            title=module.title or module.name,
            url=page_url(package_slug, allocation.value),
            documentation=module.documentation,
        )
        records.append(
            _ModuleRecord(
                package=package,
                module=module,
                slug=allocation.value,
                page=page,
            )
        )
    return records


def _symbol_records(
    module_record: _ModuleRecord,
    diagnostics: list[Diagnostic],
) -> list[_SymbolRecord]:
    from .slug import (
        SlugAllocator,
        sanitize_anchor,
        symbol_canonical_name,
        symbol_page_id,
        symbol_url,
        validate_kind,
    )

    package = module_record.package
    module = module_record.module
    ordered = _deduplicate(
        module.symbols,
        key=lambda item: symbol_page_id(
            package.name,
            module.name,
            validate_kind(item.kind),
            item.name,
        ),
        diagnostics=diagnostics,
        code="duplicate-symbol",
        noun="symbol",
    )
    allocator = SlugAllocator(case_sensitive=True)
    records: list[_SymbolRecord] = []
    for item in ordered:
        kind = validate_kind(item.kind)
        symbol_id = symbol_page_id(package.name, module.name, kind, item.name)
        requested_anchor = item.anchor or f"{kind}.{item.name}"
        allocation = allocator.allocate(
            sanitize_anchor(requested_anchor, "symbol"),
            symbol_id,
        )
        if allocation.conflicts_with:
            _diagnostic(
                diagnostics,
                "anchor-collision",
                "warning",
                symbol_id,
                (
                    f"anchor {allocation.requested!r} on {module_record.page.id} "
                    f"collides with {allocation.conflicts_with}; "
                    f"allocated {allocation.value!r}"
                ),
                page_id=module_record.page.id,
                requested=allocation.requested,
                allocated=allocation.value,
                conflicts_with=allocation.conflicts_with,
            )
        canonical = symbol_canonical_name(package.name, module.name, item.name)
        output = SiteSymbol(
            id=symbol_id,
            canonical_name=canonical,
            name=item.name,
            kind=kind,
            package=package.name,
            module=module.name,
            page_id=module_record.page.id,
            anchor=allocation.value,
            url=symbol_url(module_record.page.url, allocation.value),
            signature=item.signature,
            summary=item.summary,
            documentation=item.documentation,
            aliases=_sorted_aliases(item.aliases),
        )
        records.append(
            _SymbolRecord(
                symbol=item,
                output=output,
                page=module_record.page,
            )
        )
    return records


def _build_search_index(
    pages: Sequence[SitePage],
    symbols: Sequence[SiteSymbol],
    package_records: Sequence[SitePackage],
    diagnostics: list[Diagnostic],
) -> SearchIndex:
    package_by_name = {package.name: package for package in package_records}
    entries: list[SearchEntry] = []
    for page in pages:
        package = package_by_name[page.package]
        if page.kind == "package":
            name = package.name
            documentation = package.documentation
            title = package.title
        else:
            name = page.canonical_name
            documentation = page.documentation
            title = page.title
        entries.append(
            SearchEntry(
                id=f"search:page:{page.id}",
                page_id=page.id,
                symbol_id="",
                name=name,
                kind=page.kind,
                package=page.package,
                module=page.module,
                url=page.url,
                anchor="",
                signature=title if title != name else "",
                text=_search_text(documentation),
            )
        )
    for symbol in symbols:
        entries.append(
            SearchEntry(
                id=f"search:symbol:{symbol.id}",
                page_id=symbol.page_id,
                symbol_id=symbol.id,
                name=symbol.name,
                kind=symbol.kind,
                package=symbol.package,
                module=symbol.module,
                url=symbol.url,
                anchor=symbol.anchor,
                signature=symbol.signature,
                text=_search_text(symbol.summary, symbol.documentation),
                aliases=symbol.aliases,
            )
        )
    entries.sort(
        key=lambda entry: (
            entry.name.casefold(),
            entry.name,
            entry.kind,
            entry.url,
            entry.id,
        )
    )
    seen_ids: dict[str, str] = {}
    seen_urls: dict[str, str] = {}
    for entry in entries:
        if entry.id in seen_ids:
            _diagnostic(
                diagnostics,
                "search-index-collision",
                "error",
                entry.id,
                (
                    f"search entry ID {entry.id!r} collides with "
                    f"{seen_ids[entry.id]!r}"
                ),
                existing=seen_ids[entry.id],
            )
        else:
            seen_ids[entry.id] = entry.id
        if entry.url in seen_urls:
            _diagnostic(
                diagnostics,
                "search-index-collision",
                "error",
                entry.id,
                (
                    f"search URL {entry.url!r} collides with "
                    f"{seen_urls[entry.url]!r}"
                ),
                existing=seen_urls[entry.url],
                url=entry.url,
            )
        else:
            seen_urls[entry.url] = entry.id
    return SearchIndex(entries=tuple(entries))


def _build_indexes(
    pages: Sequence[SitePage],
    symbols: Sequence[SiteSymbol],
    module_records: Sequence[_ModuleRecord],
) -> _Indexes:
    pages_by_id = {page.id: page for page in pages}
    page_names: dict[str, list[SitePage]] = {}
    for page in pages:
        page_names.setdefault(page.canonical_name, []).append(page)

    symbols_by_id = {symbol.id: symbol for symbol in symbols}
    symbol_names: dict[str, list[SiteSymbol]] = {}
    for symbol in symbols:
        names = {symbol.canonical_name, *symbol.aliases}
        for name in names:
            symbol_names.setdefault(name, []).append(symbol)

    anchors_by_page: dict[str, dict[str, SiteSymbol]] = {}
    for symbol in symbols:
        anchors_by_page.setdefault(symbol.page_id, {})[symbol.anchor] = symbol

    modules_by_page: dict[str, _ModuleContext] = {}
    symbols_by_page: dict[str, list[SiteSymbol]] = {}
    for symbol in symbols:
        symbols_by_page.setdefault(symbol.page_id, []).append(symbol)
    for record in module_records:
        imports = sorted(
            set(record.module.imports),
            key=lambda item: (item.alias, item.target),
        )
        local: dict[str, list[SiteSymbol]] = {}
        for symbol in symbols_by_page.get(record.page.id, ()):
            for name in {symbol.name, *symbol.aliases}:
                local.setdefault(name, []).append(symbol)
        modules_by_page[record.page.id] = _ModuleContext(
            package=record.package,
            module=record.module,
            page=record.page,
            imports=imports,
            local_symbols={
                name: tuple(sorted(items, key=lambda item: item.id))
                for name, items in local.items()
            },
        )

    return _Indexes(
        pages_by_id=pages_by_id,
        pages_by_name={
            name: tuple(sorted(items, key=lambda item: item.id))
            for name, items in page_names.items()
        },
        symbols_by_id=symbols_by_id,
        symbols_by_name={
            name: tuple(sorted(items, key=lambda item: item.id))
            for name, items in symbol_names.items()
        },
        anchors_by_page={
            page_id: dict(anchors)
            for page_id, anchors in anchors_by_page.items()
        },
        modules_by_page=modules_by_page,
    )


def _unique_targets(targets: Iterable[_Target]) -> list[_Target]:
    found: dict[tuple[str, str], _Target] = {}
    for target in targets:
        if target.page is not None:
            found[("page", target.page.id)] = target
        elif target.symbol is not None:
            found[("symbol", target.symbol.id)] = target
    return [found[key] for key in sorted(found)]


def _lookup_name(name: str, indexes: _Indexes) -> list[_Target]:
    targets: list[_Target] = []
    page = indexes.pages_by_id.get(name)
    if page is not None:
        targets.append(_Target(page=page))
    symbol = indexes.symbols_by_id.get(name)
    if symbol is not None:
        targets.append(_Target(symbol=symbol))
    targets.extend(
        _Target(page=item) for item in indexes.pages_by_name.get(name, ())
    )
    targets.extend(
        _Target(symbol=item) for item in indexes.symbols_by_name.get(name, ())
    )
    return _unique_targets(targets)


def _resolve_head(
    head: str,
    source: _LinkSource,
    indexes: _Indexes,
) -> list[_Target]:
    targets = _lookup_name(head, indexes)
    if targets:
        return targets

    context = (
        indexes.modules_by_page.get(source.source_page.id)
        if source.module is not None
        else None
    )
    if context is None:
        targets.extend(
            _lookup_name(f"{source.package.name}.{head}", indexes)
        )
        return _unique_targets(targets)

    if "." not in head:
        local = context.local_symbols.get(head, ())
        targets.extend(_Target(symbol=item) for item in local)

    sibling_name = f"{source.package.name}.{head}"
    targets.extend(_lookup_name(sibling_name, indexes))
    if targets:
        return _unique_targets(targets)

    matching_aliases = [
        item
        for item in context.imports
        if head == item.alias or head.startswith(f"{item.alias}.")
    ]
    if matching_aliases:
        longest = max(len(item.alias) for item in matching_aliases)
        for item in matching_aliases:
            if len(item.alias) != longest:
                continue
            remainder = head[len(item.alias):].lstrip(".")
            candidate = item.target if not remainder else f"{item.target}.{remainder}"
            targets.extend(_lookup_name(candidate, indexes))
    return _unique_targets(targets)


def _is_external(target: str) -> bool:
    if target.startswith("//"):
        return True
    return urlsplit(target).scheme.lower() in _EXTERNAL_SCHEMES


def _broken_link(
    source: _LinkSource,
    link: Link,
    diagnostics: list[Diagnostic],
    code: str,
    message: str,
    **details: Any,
) -> ResolvedLink:
    _diagnostic(
        diagnostics,
        code,
        "error",
        source.source_id,
        message,
        target=link.target,
        source_page_id=source.source_page.id,
        **details,
    )
    return ResolvedLink(
        source_id=source.source_id,
        source_page_id=source.source_page.id,
        target=link.target,
        label=link.label,
        status="broken",
        kind="broken",
        page_id="",
        anchor="",
        href="",
        url="",
        diagnostic=code,
    )


def _resolve_link(
    source: _LinkSource,
    link: Link,
    indexes: _Indexes,
    diagnostics: list[Diagnostic],
) -> ResolvedLink:
    from .slug import relative_href, symbol_url

    target = link.target.strip()
    if not target:
        return _broken_link(
            source,
            link,
            diagnostics,
            "invalid-link",
            f"{source.source_id} has an empty link target",
        )
    if _is_external(target):
        return ResolvedLink(
            source_id=source.source_id,
            source_page_id=source.source_page.id,
            target=link.target,
            label=link.label,
            status="external",
            kind="external",
            page_id="",
            anchor="",
            href=target,
            url=target,
        )

    head, separator, fragment = target.partition("#")
    if not head:
        if not separator:
            return _broken_link(
                source,
                link,
                diagnostics,
                "invalid-link",
                f"{source.source_id} has an empty link target",
            )
        targets = [_Target(page=source.source_page)]
    else:
        targets = _resolve_head(head, source, indexes)
    if not targets:
        return _broken_link(
            source,
            link,
            diagnostics,
            "broken-link",
            f"link target {target!r} from {source.source_id} does not resolve",
        )
    if len(targets) > 1:
        candidates = sorted(
            (
                f"page:{item.page.id}"
                if item.page is not None
                else f"symbol:{item.symbol.id}"
            )
            for item in targets
        )
        return _broken_link(
            source,
            link,
            diagnostics,
            "ambiguous-link",
            f"link target {target!r} from {source.source_id} is ambiguous",
            candidates=candidates,
        )

    selected = targets[0]
    resolved_page = selected.page or selected.symbol.page_id
    page = (
        resolved_page
        if isinstance(resolved_page, SitePage)
        else indexes.pages_by_id[resolved_page]
    )
    anchor = ""
    if separator:
        if fragment not in indexes.anchors_by_page.get(page.id, {}):
            return _broken_link(
                source,
                link,
                diagnostics,
                "broken-anchor",
                (
                    f"link target {target!r} from {source.source_id} resolves "
                    f"to {page.id} but anchor {fragment!r} does not exist"
                ),
                page_id=page.id,
                anchor=fragment,
            )
        anchor = fragment
    elif selected.symbol is not None:
        anchor = selected.symbol.anchor

    if page.id == source.source_page.id:
        relation = "intra-page"
    elif page.package == source.source_page.package:
        relation = "intra-package"
    else:
        relation = "cross-package"
    return ResolvedLink(
        source_id=source.source_id,
        source_page_id=source.source_page.id,
        target=link.target,
        label=link.label,
        status="resolved",
        kind=relation,
        page_id=page.id,
        anchor=anchor,
        href=relative_href(source.source_page.url, page.url, anchor),
        url=symbol_url(page.url, anchor) if anchor else page.url,
    )


def _link_sources(
    packages: Sequence[Package],
    package_slugs: Mapping[str, str],
    module_records: Sequence[_ModuleRecord],
    symbol_records: Sequence[_SymbolRecord],
) -> list[_LinkSource]:
    sources: list[_LinkSource] = []
    package_by_name = {package.name: package for package in packages}
    module_by_name = {
        (record.package.name, record.module.name): record
        for record in module_records
    }
    package_pages = {
        package.name: SitePage(
            id=f"package:{package.name}",
            kind="package",
            canonical_name=package.name,
            package=package.name,
            module="",
            title=package.title or package.name,
            url="",
            documentation=package.documentation,
        )
        for package in packages
    }
    for package in packages:
        source_page = package_pages[package.name]
        source_page = SitePage(
            id=source_page.id,
            kind=source_page.kind,
            canonical_name=source_page.canonical_name,
            package=source_page.package,
            module=source_page.module,
            title=source_page.title,
            url=page_url(package_slugs[package.name]),
            documentation=source_page.documentation,
        )
        sources.append(
            _LinkSource(
                source_id=source_page.id,
                source_page=source_page,
                package=package_by_name[package.name],
                module=None,
                links=_sorted_links(package.links),
            )
        )
    for record in module_records:
        sources.append(
            _LinkSource(
                source_id=record.page.id,
                source_page=record.page,
                package=record.package,
                module=record.module,
                links=_sorted_links(record.module.links),
            )
        )
    for record in symbol_records:
        module = module_by_name[(record.output.package, record.output.module)]
        sources.append(
            _LinkSource(
                source_id=record.output.id,
                source_page=module.page,
                package=module.package,
                module=module.module,
                links=_sorted_links(record.symbol.links),
            )
        )
    return sorted(
        sources,
        key=lambda item: (
            item.source_page.id,
            item.source_id,
            tuple((link.target, link.label) for link in item.links),
        ),
    )


def _sort_diagnostics(diagnostics: Iterable[Diagnostic]) -> tuple[Diagnostic, ...]:
    return tuple(
        sorted(
            diagnostics,
            key=lambda item: (
                item.code,
                item.severity,
                item.subject,
                item.message,
                json.dumps(
                    item.details,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            ),
        )
    )


def build_site(
    packages: Iterable[Package] | Mapping[str, Any],
    *,
    site_name: str = "Kovar",
    strict: bool = False,
) -> SiteModel:
    """Build a canonical site model independent of input iteration order."""

    from .slug import package_page_id, page_url

    if isinstance(packages, Mapping):
        document = packages
        raw_packages = packages_from_mapping(document)
        site_name = str(document.get("site_name", site_name))
    else:
        raw_packages = tuple(packages)
    diagnostics: list[Diagnostic] = []
    validated = _deduplicate(
        _validate_packages(raw_packages),
        key=lambda package: package.name,
        diagnostics=diagnostics,
        code="duplicate-package",
        noun="package",
    )
    allocated_packages, package_slugs = _package_allocation(validated, diagnostics)

    site_packages: list[SitePackage] = []
    pages: list[SitePage] = []
    module_records: list[_ModuleRecord] = []
    for package, package_slug in allocated_packages:
        package_page = SitePage(
            id=package_page_id(package.name),
            kind="package",
            canonical_name=package.name,
            package=package.name,
            module="",
            title=package.title or package.name,
            url=page_url(package_slug),
            documentation=package.documentation,
        )
        pages.append(package_page)
        site_packages.append(
            SitePackage(
                name=package.name,
                title=package.title or package.name,
                documentation=package.documentation,
                page_id=package_page.id,
                slug=package_slug,
            )
        )
        module_records.extend(_module_pages(package, package_slug, diagnostics))

    symbol_records: list[_SymbolRecord] = []
    for record in module_records:
        symbol_records.extend(_symbol_records(record, diagnostics))

    symbols_by_page: dict[str, list[SiteSymbol]] = {}
    for record in symbol_records:
        symbols_by_page.setdefault(record.output.page_id, []).append(record.output)
    for record in module_records:
        page_symbols = tuple(
            sorted(
                symbols_by_page.get(record.page.id, ()),
                key=lambda item: item.id,
            )
        )
        pages.append(
            SitePage(
                id=record.page.id,
                kind=record.page.kind,
                canonical_name=record.page.canonical_name,
                package=record.page.package,
                module=record.page.module,
                title=record.page.title,
                url=record.page.url,
                documentation=record.page.documentation,
                symbol_ids=tuple(item.id for item in page_symbols),
            )
        )

    pages.sort(key=lambda page: page.id)
    site_packages.sort(key=lambda package: package.name)
    symbols = tuple(
        sorted(
            (record.output for record in symbol_records),
            key=lambda symbol: symbol.id,
        )
    )
    indexes = _build_indexes(pages, symbols, module_records)
    search_index = _build_search_index(pages, symbols, site_packages, diagnostics)

    resolved_links: list[ResolvedLink] = []
    for source in _link_sources(
        validated,
        package_slugs,
        module_records,
        symbol_records,
    ):
        for link in source.links:
            resolved_links.append(
                _resolve_link(source, link, indexes, diagnostics)
            )
    resolved_links.sort(
        key=lambda link: (
            link.source_page_id,
            link.source_id,
            link.target,
            link.label,
            link.status,
            link.href,
        )
    )

    model = SiteModel(
        site_name=site_name,
        packages=tuple(site_packages),
        pages=tuple(pages),
        symbols=symbols,
        links=tuple(resolved_links),
        diagnostics=_sort_diagnostics(diagnostics),
        search_index=search_index,
    )
    if strict and not model.ok:
        raise SiteModelError(model.errors)
    return model


def build_site_from_mapping(
    document: Mapping[str, Any],
    *,
    site_name: str | None = None,
    strict: bool = False,
) -> SiteModel:
    resolved_name = (
        str(document.get("site_name", "Kovar"))
        if site_name is None
        else site_name
    )
    return build_site(document, site_name=resolved_name, strict=strict)
