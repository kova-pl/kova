"""Deterministic static HTML rendering for Kovar documentation models."""

from __future__ import annotations

from dataclasses import replace
import errno
import json
import os
from pathlib import Path, PurePosixPath
import stat
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from ..site_model import (
    Diagnostic,
    InvalidSiteInput,
    ResolvedLink,
    SEARCH_SCHEMA,
    SITE_SCHEMA,
    SearchEntry,
    SearchIndex,
    SiteModel,
    SitePage,
    SitePackage,
    SiteSymbol,
    build_site_from_mapping,
    relative_href,
    serialize_search_index,
    symbol_url,
)
from .assets import SEARCH_JS, STYLE_CSS
from .errors import SiteRenderError


SEARCH_GLOBAL = "KOVAR_SEARCH_INDEX"
_ALLOWED_LINK_SCHEMES = frozenset({"ftp", "http", "https", "mailto", "tel"})
_NETWORK_SCHEMES = frozenset({"ftp", "http", "https"})
_UNSAFE_SCHEMES = frozenset({"blob", "data", "file", "javascript", "vbscript"})
_DOCUMENT_KEYS = frozenset(
    {"packages", "pages", "schema", "search_index", "site_name", "symbols"}
)
_RENDERER_ID_PREFIX = "renderer:"
_MAIN_ID = f"{_RENDERER_ID_PREFIX}main"
_SEARCH_INPUT_ID = f"{_RENDERER_ID_PREFIX}search"
_SEARCH_HINT_ID = f"{_RENDERER_ID_PREFIX}search-hint"
_SEARCH_RESULTS_ID = f"{_RENDERER_ID_PREFIX}search-results"
_PACKAGES_TITLE_ID = f"{_RENDERER_ID_PREFIX}packages-title"
_MODULES_TITLE_ID = f"{_RENDERER_ID_PREFIX}modules-title"
_SYMBOLS_TITLE_ID = f"{_RENDERER_ID_PREFIX}symbols-title"
_ARTIFACT_PATH_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "0123456789._-/"
)
_HTML_ESCAPES = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
}


def escape_html(value: object) -> str:
    """Escape text for use in HTML content or a quoted attribute."""

    text = str(value)
    return "".join(_HTML_ESCAPES.get(character, character) for character in text)


html_escape = escape_html


def safe_href(value: object) -> str:
    """Return a URL that is safe to place in an href attribute."""

    href = str(value).strip()
    if not href:
        return ""
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in href):
        return ""
    if "\\" in href:
        return ""
    try:
        parsed = urlsplit(href)
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    if scheme in _UNSAFE_SCHEMES or (
        scheme and scheme not in _ALLOWED_LINK_SCHEMES
    ):
        return ""
    if scheme in _NETWORK_SCHEMES or href.startswith("//"):
        try:
            hostname = parsed.hostname
            _ = parsed.port
        except ValueError:
            return ""
        if not hostname or any(character.isspace() for character in hostname):
            return ""
    return href


def _normalize_newlines(value: str) -> str:
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _text(value: object) -> str:
    return escape_html(_normalize_newlines(str(value)))


def _root_prefix(url: str) -> str:
    depth = url.count("/")
    return "../" * depth


def _artifact_path(value: str) -> str:
    path = str(value)
    if not path or path.startswith("/") or "\\" in path or "\x00" in path:
        raise SiteRenderError(f"unsafe site artifact path {path!r}")
    if any(character not in _ARTIFACT_PATH_CHARS for character in path):
        raise SiteRenderError(f"unsafe site artifact path {path!r}")
    parts = path.split("/")
    if any(part in {"", ".", ".."} or ":" in part for part in parts):
        raise SiteRenderError(f"unsafe site artifact path {path!r}")
    return PurePosixPath(*parts).as_posix()


def _href(source_url: str, target_url: str, anchor: str = "") -> str:
    href = relative_href(source_url, target_url, anchor)
    safe = safe_href(href)
    if not safe:
        raise SiteRenderError(f"unsafe page URL {href!r}")
    return safe


def _doc(value: str, class_name: str = "doc") -> str:
    if not value:
        return ""
    return f'<div class="{class_name}">{_text(value)}</div>'


def _page_title(page_title: str, site_name: str) -> str:
    if page_title == site_name:
        return _text(site_name)
    return f"{_text(page_title)} · {_text(site_name)}"


class _Indexes:
    def __init__(self, model: SiteModel):
        self.packages_by_name = {
            package.name: package
            for package in sorted(model.packages, key=lambda item: item.name)
        }
        self.pages_by_id = {
            page.id: page
            for page in sorted(model.pages, key=lambda item: item.id)
        }
        self.symbols_by_id = {
            symbol.id: symbol
            for symbol in sorted(model.symbols, key=lambda item: item.id)
        }
        self.symbols_by_page: dict[str, list[SiteSymbol]] = {}
        for symbol in sorted(model.symbols, key=lambda item: item.id):
            self.symbols_by_page.setdefault(symbol.page_id, []).append(symbol)
        self.links_by_source: dict[str, list[ResolvedLink]] = {}
        for link in sorted(
            model.links,
            key=lambda item: (
                item.source_page_id,
                item.source_id,
                item.target,
                item.label,
                item.status,
                item.href,
            ),
        ):
            self.links_by_source.setdefault(link.source_id, []).append(link)

    def package_page(self, package: SitePackage) -> SitePage:
        return self.pages_by_id[package.page_id]

    def module_pages(self, package_name: str) -> list[SitePage]:
        return sorted(
            (
                page
                for page in self.pages_by_id.values()
                if page.kind == "module" and page.package == package_name
            ),
            key=lambda page: page.id,
        )


def _render_link(link: ResolvedLink) -> str:
    label = link.label or link.target or "link"
    if link.status in {"resolved", "external"}:
        href = safe_href(link.href)
        if href:
            external = link.status == "external"
            rel = ' rel="noreferrer noopener"' if external else ""
            return (
                f'<a class="doc-link {_text(link.kind)}" '
                f'href="{_text(href)}"{rel}>{_text(label)}</a>'
            )
    if _unsafe_link_target(link.target):
        label = "unsafe link"
        css_class = "doc-link unsafe"
    else:
        label = label or link.target or "unresolved link"
        css_class = "doc-link broken"
    return f'<span class="{css_class}">{_text(label)}</span>'


def _unsafe_link_target(value: object) -> bool:
    target = str(value).strip()
    if not target:
        return False
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in target):
        return True
    if "\\" in target:
        return True
    try:
        parsed = urlsplit(target)
    except ValueError:
        return False
    scheme = parsed.scheme.lower()
    return bool(scheme) and (
        scheme in _UNSAFE_SCHEMES or scheme not in _ALLOWED_LINK_SCHEMES
    )


def _render_links(
    links: Sequence[ResolvedLink],
    *,
    heading: str = "Links",
) -> str:
    if not links:
        return ""
    items = "\n".join(
        f"<li>{_render_link(link)}</li>" for link in links
    )
    return (
        f'<nav class="links" aria-label="{_text(heading)}">\n'
        f"<h4>{_text(heading)}</h4>\n"
        f"<ul>\n{items}\n</ul>\n"
        "</nav>\n"
    )


def _render_navigation(
    model: SiteModel,
    indexes: _Indexes,
    *,
    current_page_id: str,
    current_url: str,
) -> str:
    lines = [
        '<nav class="site-nav" aria-label="Documentation">',
        '<h2 class="nav-title">Packages</h2>',
        "<ul>",
    ]
    for package in sorted(model.packages, key=lambda item: item.name):
        package_page = indexes.package_page(package)
        package_href = _href(current_url, package_page.url)
        package_current = package_page.id == current_page_id
        current = ' class="current" aria-current="page"' if package_current else ""
        lines.append("<li>")
        lines.append(
            f'<a href="{_text(package_href)}"{current}>{_text(package.title)}</a>'
        )
        modules = indexes.module_pages(package.name)
        if modules:
            lines.append('<ul class="module-nav">')
            for page in modules:
                module_href = _href(current_url, page.url)
                module_current = page.id == current_page_id
                current = (
                    ' class="current" aria-current="page"'
                    if module_current
                    else ""
                )
                lines.append(
                    f'<li><a href="{_text(module_href)}"{current}>'
                    f"{_text(page.title)}</a></li>"
                )
            lines.append("</ul>")
        lines.append("</li>")
    lines.extend(["</ul>", "</nav>"])
    return "\n".join(lines)


def _render_shell(
    model: SiteModel,
    indexes: _Indexes,
    *,
    page_title: str,
    current_page_id: str,
    current_url: str,
    content: str,
) -> str:
    root = _root_prefix(current_url)
    navigation = _render_navigation(
        model,
        indexes,
        current_page_id=current_page_id,
        current_url=current_url,
    )
    brand_href = _href(current_url, "index.html")
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f'<meta name="description" content="{_text(model.site_name)} documentation">\n'
        f"<title>{_page_title(page_title, model.site_name)}</title>\n"
        f'<link rel="stylesheet" href="{_text(root + "style.css")}">\n'
        "</head>\n"
        "<body>\n"
        f'<a class="skip-link" href="#{_MAIN_ID}">Skip to content</a>\n'
        '<div class="layout">\n'
        '<aside class="sidebar">\n'
        f'<a class="brand" href="{_text(brand_href)}">{_text(model.site_name)}</a>\n'
        '<div class="search" role="search">\n'
        f'<label for="{_SEARCH_INPUT_ID}">Search</label>\n'
        f'<input id="{_SEARCH_INPUT_ID}" type="search" autocomplete="off" '
        f'spellcheck="false" aria-controls="{_SEARCH_RESULTS_ID}" '
        f'aria-describedby="{_SEARCH_HINT_ID}">\n'
        f'<div id="{_SEARCH_HINT_ID}" class="muted">Press / to focus search.</div>\n'
        f'<div id="{_SEARCH_RESULTS_ID}" class="search-results" hidden></div>\n'
        "</div>\n"
        f"{navigation}\n"
        "</aside>\n"
        f'<main id="{_MAIN_ID}">\n{content}\n</main>\n'
        "</div>\n"
        f'<script src="{_text(root + "search-index.js")}"></script>\n'
        f'<script src="{_text(root + "search.js")}" '
        f'data-site-root="{_text(root)}" '
        f'data-search-index="{_text(root + "search-index.json")}"></script>\n'
        "</body>\n"
        "</html>\n"
    )


def _breadcrumbs(items: Sequence[tuple[str, str | None]]) -> str:
    parts: list[str] = []
    for label, href in items:
        if href is None:
            parts.append(f"<span>{_text(label)}</span>")
        else:
            parts.append(f'<a href="{_text(href)}">{_text(label)}</a>')
    return f'<nav class="breadcrumb" aria-label="Breadcrumb">{"<span>/</span>".join(parts)}</nav>\n'


def _render_root_page(model: SiteModel, indexes: _Indexes) -> str:
    packages: list[str] = []
    for package in sorted(model.packages, key=lambda item: item.name):
        page = indexes.package_page(package)
        modules = indexes.module_pages(package.name)
        module_items = []
        for module in modules:
            module_items.append(
                f'<li><a href="{_text(_href("index.html", module.url))}">'
                f"{_text(module.title)}</a> "
                f'<span class="muted">{len(module.symbol_ids)} symbols</span></li>'
            )
        module_list = (
            '<ul class="module-list">\n' + "\n".join(module_items) + "\n</ul>"
            if module_items
            else '<p class="muted">No modules.</p>'
        )
        packages.append(
            '<article class="card">\n'
            f'<h2 class="card-title"><a href="{_text(_href("index.html", page.url))}">'
            f"{_text(package.title)}</a></h2>\n"
            f'<p class="identifier">{_text(package.name)}</p>\n'
            f"{_doc(package.documentation)}\n"
            f"{module_list}\n"
            "</article>"
        )

    if packages:
        package_section = (
            f'<section aria-labelledby="{_PACKAGES_TITLE_ID}">\n'
            f'<h2 id="{_PACKAGES_TITLE_ID}">Packages</h2>\n'
            '<div class="card-grid">\n'
            + "\n".join(packages)
            + "\n</div>\n</section>"
        )
    else:
        package_section = (
            f'<section aria-labelledby="{_PACKAGES_TITLE_ID}">\n'
            f'<h2 id="{_PACKAGES_TITLE_ID}">Packages</h2>\n'
            '<p class="empty">No packages were provided.</p>\n'
            "</section>"
        )

    content = (
        '<header class="header">\n'
        '<p class="eyebrow">Documentation</p>\n'
        f"<h1>{_text(model.site_name)}</h1>\n"
        f'<p class="lead">Browse {len(model.packages)} '
        f'{"package" if len(model.packages) == 1 else "packages"} and '
        f"{len(model.symbols)} documented "
        f'{"symbol" if len(model.symbols) == 1 else "symbols"}.</p>\n'
        "</header>\n"
        f"{package_section}"
    )
    return _render_shell(
        model,
        indexes,
        page_title=model.site_name,
        current_page_id="",
        current_url="index.html",
        content=content,
    )


def _render_package_page(
    model: SiteModel,
    package: SitePackage,
    indexes: _Indexes,
) -> str:
    page = indexes.package_page(package)
    root_href = _href(page.url, "index.html")
    modules = indexes.module_pages(package.name)
    links = tuple(indexes.links_by_source.get(page.id, ()))

    cards = []
    for module in modules:
        cards.append(
            f'<a class="card" href="{_text(_href(page.url, module.url))}">\n'
            f'<div class="card-head"><span class="card-title">{_text(module.title)}</span>\n'
            f'<span class="muted">{len(module.symbol_ids)} symbols</span></div>\n'
            f'<p class="identifier">{_text(module.canonical_name)}</p>\n'
            f"{_doc(module.documentation)}\n"
            "</a>"
        )
    module_section = (
        f'<section aria-labelledby="{_MODULES_TITLE_ID}">\n'
        f'<h2 id="{_MODULES_TITLE_ID}">Modules</h2>\n'
        '<div class="card-grid">\n'
        + "\n".join(cards)
        + "\n</div>\n</section>"
        if cards
        else (
            f'<section aria-labelledby="{_MODULES_TITLE_ID}">\n'
            f'<h2 id="{_MODULES_TITLE_ID}">Modules</h2>\n'
            '<p class="empty">This package has no documented modules.</p>\n'
            "</section>"
        )
    )

    content = (
        _breadcrumbs(
            (
                (model.site_name, root_href),
                (package.title, None),
            )
        )
        + '<header class="header">\n'
        '<p class="eyebrow">Package</p>\n'
        f"<h1>{_text(package.title)}</h1>\n"
        f'<p class="identifier">{_text(package.name)}</p>\n'
        f"{_doc(package.documentation)}\n"
        f"{_render_links(links, heading='Package links')}"
        "</header>\n"
        f"{module_section}"
    )
    return _render_shell(
        model,
        indexes,
        page_title=package.title,
        current_page_id=page.id,
        current_url=page.url,
        content=content,
    )


def _render_symbol(
    page: SitePage,
    symbol: SiteSymbol,
    links: Sequence[ResolvedLink],
) -> str:
    anchor = _text(symbol.anchor)
    self_href = _href(page.url, page.url, symbol.anchor)
    signature = (
        f'<pre class="signature"><code>{_text(symbol.signature)}</code></pre>\n'
        if symbol.signature
        else ""
    )
    summary = (
        f'<p class="summary">{_text(symbol.summary)}</p>\n'
        if symbol.summary
        else ""
    )
    aliases = (
        '<p class="aliases">Aliases: '
        + ", ".join(
            f"<code>{_text(alias)}</code>"
            for alias in sorted(symbol.aliases)
        )
        + "</p>\n"
        if symbol.aliases
        else ""
    )
    return (
        f'<article class="symbol {_text(symbol.kind)}" id="{anchor}">\n'
        '<div class="symbol-head">\n'
        f'<h2><a href="{_text(self_href)}">{_text(symbol.name)}</a></h2>\n'
        f'<span class="kind">{_text(symbol.kind)}</span>\n'
        "</div>\n"
        f'<p class="identifier">{_text(symbol.canonical_name)}</p>\n'
        f"{signature}{summary}{_doc(symbol.documentation)}{aliases}"
        f"{_render_links(links, heading='Symbol links')}"
        "</article>"
    )


def _render_module_page(
    model: SiteModel,
    page: SitePage,
    indexes: _Indexes,
) -> str:
    package = indexes.packages_by_name[page.package]
    package_page = indexes.package_page(package)
    root_href = _href(page.url, "index.html")
    package_href = _href(page.url, package_page.url)
    module_links = tuple(indexes.links_by_source.get(page.id, ()))

    symbols = []
    for symbol_id in sorted(page.symbol_ids):
        symbol = indexes.symbols_by_id.get(symbol_id)
        if symbol is None:
            continue
        symbol_links = tuple(indexes.links_by_source.get(symbol.id, ()))
        symbols.append(_render_symbol(page, symbol, symbol_links))
    if symbols:
        symbol_section = (
            f'<section aria-labelledby="{_SYMBOLS_TITLE_ID}">\n'
            f'<h2 id="{_SYMBOLS_TITLE_ID}">Symbols</h2>\n'
            + "\n".join(symbols)
            + "\n</section>"
        )
    else:
        symbol_section = (
            f'<section aria-labelledby="{_SYMBOLS_TITLE_ID}">\n'
            f'<h2 id="{_SYMBOLS_TITLE_ID}">Symbols</h2>\n'
            '<p class="empty">This module has no documented symbols.</p>\n'
            "</section>"
        )

    content = (
        _breadcrumbs(
            (
                (model.site_name, root_href),
                (package.title, package_href),
                (page.title, None),
            )
        )
        + '<header class="header">\n'
        f'<p class="eyebrow">{_text(package.name)}</p>\n'
        f"<h1>{_text(page.title)}</h1>\n"
        f'<p class="identifier">{_text(page.canonical_name)}</p>\n'
        f"{_doc(page.documentation)}\n"
        f"{_render_links(module_links, heading='Module links')}"
        "</header>\n"
        f"{symbol_section}"
    )
    return _render_shell(
        model,
        indexes,
        page_title=page.title,
        current_page_id=page.id,
        current_url=page.url,
        content=content,
    )


def _canonical_search_index(index: SearchIndex) -> SearchIndex:
    return SearchIndex(
        entries=tuple(
            replace(entry, aliases=tuple(sorted(entry.aliases)))
            for entry in sorted(
                index.entries,
                key=lambda item: (
                    item.name.casefold(),
                    item.name,
                    item.kind,
                    item.url,
                    item.id,
                ),
            )
        ),
        schema=index.schema,
    )


def _canonical_search_entry(
    entry: SearchEntry,
    pages_by_id: Mapping[str, SitePage],
    symbols_by_id: Mapping[str, SiteSymbol],
) -> SearchEntry:
    if entry.symbol_id:
        symbol = symbols_by_id.get(entry.symbol_id)
        if symbol is None:
            raise InvalidSiteInput(
                f"search entry {entry.id!r} references unknown symbol "
                f"{entry.symbol_id!r}"
            )
        page = pages_by_id.get(symbol.page_id)
        if page is None:
            raise InvalidSiteInput(
                f"symbol {symbol.id!r} references unknown page {symbol.page_id!r}"
            )
        page_id = page.id
        anchor = symbol.anchor
        url = symbol_url(page.url, anchor)
    else:
        page = pages_by_id.get(entry.page_id)
        if page is None:
            raise InvalidSiteInput(
                f"search entry {entry.id!r} references unknown page "
                f"{entry.page_id!r}"
            )
        page_id = page.id
        anchor = ""
        url = page.url
    _artifact_path(url.partition("#")[0])
    return replace(entry, page_id=page_id, anchor=anchor, url=url)


def _canonicalize_model(model: SiteModel) -> SiteModel:
    pages_by_id = {page.id: page for page in model.pages}
    symbols_by_id = {symbol.id: symbol for symbol in model.symbols}
    for page in model.pages:
        _artifact_path(page.url)
    entries = tuple(
        _canonical_search_entry(entry, pages_by_id, symbols_by_id)
        for entry in model.search_index.entries
    )
    return replace(
        model,
        search_index=_canonical_search_index(
            SearchIndex(entries=entries, schema=model.search_index.schema)
        ),
    )


def _search_script(index: SearchIndex) -> str:
    payload = json.dumps(
        _canonical_search_index(index).to_dict(),
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    payload = (
        payload.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    return f"window.{SEARCH_GLOBAL} = {payload};\n"


def _record(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise InvalidSiteInput(f"{path} must be an object")
    return value


def _records(value: Any, path: str) -> Sequence[Any]:
    if not isinstance(value, Sequence) or isinstance(
        value,
        (str, bytes, bytearray),
    ):
        raise InvalidSiteInput(f"{path} must be a list")
    return value


def _document(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, Sequence) and not isinstance(
        value,
        (str, bytes, bytearray),
    ):
        return {"packages": list(value)}
    raise InvalidSiteInput(
        "site document must be an object or package list"
    )


def _coerce_model(
    model: SiteModel | Mapping[str, Any] | Sequence[Any],
) -> SiteModel:
    if isinstance(model, SiteModel):
        return _canonicalize_model(model)
    return render_model_from_document(model)


def load_site_model(
    document: Mapping[str, Any],
    *,
    strict: bool = False,
) -> SiteModel:
    """Decode a serialized site model produced by ``SiteModel.to_dict()``."""

    value = _record(document, "site model")
    if value.get("schema") != SITE_SCHEMA:
        raise InvalidSiteInput(f"site model schema must be {SITE_SCHEMA!r}")

    packages = []
    for index, item in enumerate(_records(value.get("packages"), "packages")):
        record = _record(item, f"packages[{index}]")
        packages.append(
            SitePackage(
                name=str(record["name"]),
                title=str(record["title"]),
                documentation=str(record["documentation"]),
                page_id=str(record["page_id"]),
                slug=str(record["slug"]),
            )
        )

    pages = []
    for index, item in enumerate(_records(value.get("pages"), "pages")):
        record = _record(item, f"pages[{index}]")
        pages.append(
            SitePage(
                id=str(record["id"]),
                kind=str(record["kind"]),
                canonical_name=str(record["canonical_name"]),
                package=str(record["package"]),
                module=str(record["module"]),
                title=str(record["title"]),
                url=str(record["url"]),
                documentation=str(record["documentation"]),
                symbol_ids=tuple(
                    str(symbol_id)
                    for symbol_id in _records(
                        record.get("symbol_ids", ()),
                        f"pages[{index}].symbol_ids",
                    )
                ),
            )
        )

    symbols = []
    for index, item in enumerate(_records(value.get("symbols"), "symbols")):
        record = _record(item, f"symbols[{index}]")
        symbols.append(
            SiteSymbol(
                id=str(record["id"]),
                canonical_name=str(record["canonical_name"]),
                name=str(record["name"]),
                kind=str(record["kind"]),
                package=str(record["package"]),
                module=str(record["module"]),
                page_id=str(record["page_id"]),
                anchor=str(record["anchor"]),
                url=str(record["url"]),
                signature=str(record["signature"]),
                summary=str(record["summary"]),
                documentation=str(record["documentation"]),
                aliases=tuple(
                    str(alias)
                    for alias in _records(
                        record.get("aliases", ()),
                        f"symbols[{index}].aliases",
                    )
                ),
            )
        )

    links = []
    for index, item in enumerate(_records(value.get("links"), "links")):
        record = _record(item, f"links[{index}]")
        links.append(
            ResolvedLink(
                source_id=str(record["source_id"]),
                source_page_id=str(record["source_page_id"]),
                target=str(record["target"]),
                label=str(record["label"]),
                status=str(record["status"]),
                kind=str(record["kind"]),
                page_id=str(record["page_id"]),
                anchor=str(record["anchor"]),
                href=str(record["href"]),
                url=str(record["url"]),
                diagnostic=str(record.get("diagnostic", "")),
            )
        )

    diagnostics = []
    for index, item in enumerate(
        _records(value.get("diagnostics"), "diagnostics")
    ):
        record = _record(item, f"diagnostics[{index}]")
        diagnostics.append(
            Diagnostic(
                code=str(record["code"]),
                severity=str(record["severity"]),
                subject=str(record["subject"]),
                message=str(record["message"]),
                details=dict(
                    _record(
                        record.get("details", {}),
                        f"diagnostics[{index}].details",
                    )
                ),
            )
        )

    search_record = _record(value.get("search_index"), "search_index")
    entries = []
    for index, item in enumerate(
        _records(search_record.get("entries"), "search_index.entries")
    ):
        record = _record(item, f"search_index.entries[{index}]")
        entries.append(
            SearchEntry(
                id=str(record["id"]),
                page_id=str(record["page_id"]),
                symbol_id=str(record["symbol_id"]),
                name=str(record["name"]),
                kind=str(record["kind"]),
                package=str(record["package"]),
                module=str(record["module"]),
                url=str(record["url"]),
                anchor=str(record["anchor"]),
                signature=str(record["signature"]),
                text=str(record["text"]),
                aliases=tuple(
                    str(alias)
                    for alias in _records(
                        record.get("aliases", ()),
                        f"search_index.entries[{index}].aliases",
                    )
                ),
            )
        )

    search_entries = tuple(
        sorted(
            entries,
            key=lambda entry: (
                entry.name.casefold(),
                entry.name,
                entry.kind,
                entry.url,
                entry.id,
            ),
        )
    )
    model = SiteModel(
        site_name=str(value.get("site_name", "Kovar")),
        packages=tuple(sorted(packages, key=lambda item: item.name)),
        pages=tuple(sorted(pages, key=lambda item: item.id)),
        symbols=tuple(sorted(symbols, key=lambda item: item.id)),
        links=tuple(
            sorted(
                links,
                key=lambda item: (
                    item.source_page_id,
                    item.source_id,
                    item.target,
                    item.label,
                    item.status,
                    item.href,
                ),
            )
        ),
        diagnostics=tuple(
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
        ),
        search_index=SearchIndex(
            entries=search_entries,
            schema=str(search_record.get("schema", SEARCH_SCHEMA)),
        ),
        schema=str(value.get("schema", SITE_SCHEMA)),
    )
    model = _canonicalize_model(model)
    if strict:
        model.raise_for_errors()
    return model


def render_search_index(
    model: SiteModel | Mapping[str, Any] | Sequence[Any],
) -> str:
    """Return the canonical JSON search index for a site model."""

    model = _coerce_model(model)
    return serialize_search_index(_canonical_search_index(model.search_index))


def render_site(
    model: SiteModel | Mapping[str, Any] | Sequence[Any],
) -> dict[str, str]:
    """Render all site artifacts, keyed by POSIX-style relative path."""

    model = _coerce_model(model)

    indexes = _Indexes(model)
    files: dict[str, str] = {
        "index.html": _render_root_page(model, indexes),
        "search-index.json": render_search_index(model),
        "search-index.js": _search_script(model.search_index),
        "search.js": SEARCH_JS,
        "style.css": STYLE_CSS,
    }

    for page in sorted(model.pages, key=lambda item: item.id):
        artifact = _artifact_path(page.url)
        if artifact in files:
            raise SiteRenderError(f"duplicate site artifact path {artifact!r}")
        if page.kind == "package":
            package = indexes.packages_by_name.get(page.package)
            if package is None:
                raise SiteRenderError(
                    f"package page {page.id!r} has no package record"
                )
            files[artifact] = _render_package_page(model, package, indexes)
        elif page.kind == "module":
            files[artifact] = _render_module_page(model, page, indexes)
        else:
            raise SiteRenderError(
                f"page {page.id!r} has unsupported kind {page.kind!r}"
            )

    return {path: files[path] for path in sorted(files)}


def render_site_bytes(
    model: SiteModel | Mapping[str, Any] | Sequence[Any],
) -> dict[str, bytes]:
    """Render all site artifacts as canonical UTF-8 bytes."""

    return {
        path: text.encode("utf-8")
        for path, text in render_site(model).items()
    }


def render_root_page(
    model: SiteModel | Mapping[str, Any] | Sequence[Any],
) -> str:
    model = _coerce_model(model)
    return _render_root_page(model, _Indexes(model))


def render_package_page(
    model: SiteModel | Mapping[str, Any] | Sequence[Any],
    package_name: str | SitePackage,
) -> str:
    model = _coerce_model(model)
    indexes = _Indexes(model)
    if isinstance(package_name, SitePackage):
        package = package_name
    else:
        package = indexes.packages_by_name.get(str(package_name))
        if package is None:
            page = indexes.pages_by_id.get(str(package_name))
            if page is not None and page.kind == "package":
                package = indexes.packages_by_name.get(page.package)
    if package is None:
        raise KeyError(package_name)
    return _render_package_page(model, package, indexes)


def render_module_page(
    model: SiteModel | Mapping[str, Any] | Sequence[Any],
    page_id: str | SitePage,
) -> str:
    model = _coerce_model(model)
    indexes = _Indexes(model)
    if isinstance(page_id, SitePage):
        page = page_id
    else:
        page = indexes.pages_by_id.get(str(page_id))
        if page is None:
            matches = [
                item
                for item in indexes.pages_by_id.values()
                if item.kind == "module" and item.canonical_name == str(page_id)
            ]
            page = matches[0] if len(matches) == 1 else None
    if page is None or page.kind != "module":
        raise KeyError(page_id)
    return _render_module_page(model, page, indexes)


def render_site_from_mapping(
    document: Mapping[str, Any] | Sequence[Any],
    *,
    site_name: str | None = None,
    strict: bool = False,
) -> dict[str, str]:
    """Build or load a site model from JSON-compatible input and render it."""

    return render_site(
        render_model_from_document(
            document,
            site_name=site_name,
            strict=strict,
        )
    )


def render_model_from_document(
    document: Mapping[str, Any] | Sequence[Any],
    *,
    site_name: str | None = None,
    strict: bool = False,
) -> SiteModel:
    """Build a new model or load one serialized as JSON-compatible data."""

    value = _document(document)
    if value.get("schema") == SITE_SCHEMA:
        model = load_site_model(value, strict=strict)
        if site_name is None or site_name == model.site_name:
            return model
        return SiteModel(
            site_name=site_name,
            packages=model.packages,
            pages=model.pages,
            symbols=model.symbols,
            links=model.links,
            diagnostics=model.diagnostics,
            search_index=model.search_index,
            schema=model.schema,
        )
    return build_site_from_mapping(
        value,
        site_name=site_name,
        strict=strict,
    )


def render_site_from_json(
    text: str,
    *,
    site_name: str | None = None,
    strict: bool = False,
) -> dict[str, str]:
    """Build and render a site from a JSON document string."""

    try:
        document = json.loads(text)
    except json.JSONDecodeError as error:
        raise InvalidSiteInput(f"invalid JSON input: {error}") from error
    if isinstance(document, list):
        document = {"packages": document}
    if not isinstance(document, dict):
        raise InvalidSiteInput(
            "site document must be a JSON object or package list"
        )
    return render_site_from_mapping(
        document,
        site_name=site_name,
        strict=strict,
    )


_DIRECTORY_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(
    os, "O_NOFOLLOW", 0
)
_FILE_OPEN_FLAGS = (
    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
)
_DIR_FD_SUPPORTED = (
    os.open in os.supports_dir_fd
    and hasattr(os, "O_DIRECTORY")
    and hasattr(os, "O_NOFOLLOW")
)


def _unsafe_symlink_error(target: Path) -> SiteRenderError:
    return SiteRenderError(
        f"refusing to write site artifact {str(target)!r} through a symlink"
    )


def _write_artifact_nofollow(
    root: Path,
    target: Path,
    parts: Sequence[str],
    data: bytes,
) -> None:
    try:
        directory_fd = os.open(root, _DIRECTORY_OPEN_FLAGS)
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise _unsafe_symlink_error(target) from error
        raise
    try:
        for part in parts[:-1]:
            try:
                os.mkdir(part, dir_fd=directory_fd)
            except FileExistsError:
                pass
            try:
                child_fd = os.open(
                    part,
                    _DIRECTORY_OPEN_FLAGS,
                    dir_fd=directory_fd,
                )
            except OSError as error:
                if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                    raise _unsafe_symlink_error(target) from error
                raise
            os.close(directory_fd)
            directory_fd = child_fd

        try:
            artifact_fd = os.open(
                parts[-1],
                _FILE_OPEN_FLAGS,
                0o666,
                dir_fd=directory_fd,
            )
        except OSError as error:
            if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise _unsafe_symlink_error(target) from error
            raise
        try:
            if not stat.S_ISREG(os.fstat(artifact_fd).st_mode):
                raise SiteRenderError(
                    f"refusing to write non-regular site artifact "
                    f"{str(target)!r}"
                )
            offset = 0
            while offset < len(data):
                offset += os.write(artifact_fd, data[offset:])
        finally:
            os.close(artifact_fd)
    finally:
        os.close(directory_fd)


def _write_artifact_fallback(
    root: Path,
    target: Path,
    parts: Sequence[str],
    data: bytes,
) -> None:
    current = root
    if current.is_symlink():
        raise SiteRenderError(
            f"refusing to write site artifact {str(target)!r} through a symlink"
        )
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise SiteRenderError(
                f"refusing to write site artifact {str(target)!r} "
                "through a symlink"
            )
        current.mkdir(exist_ok=True)
        if current.is_symlink():
            raise SiteRenderError(
                f"refusing to write site artifact {str(target)!r} "
                "through a symlink"
            )
    if target.is_symlink():
        raise SiteRenderError(
            f"refusing to write site artifact {str(target)!r} through a symlink"
        )
    target.write_bytes(data)


def _write_artifact(
    root: Path,
    relative: str,
    data: bytes,
) -> Path:
    relative_path = _artifact_path(relative)
    parts = PurePosixPath(relative_path).parts
    target = root.joinpath(*parts)
    root.mkdir(parents=True, exist_ok=True)
    if _DIR_FD_SUPPORTED:
        _write_artifact_nofollow(root, target, parts, data)
    else:
        _write_artifact_fallback(root, target, parts, data)
    return target


def write_site_files(
    files: Mapping[str, str | bytes],
    output: str | Path,
) -> tuple[Path, ...]:
    """Write pre-rendered site artifacts and return their paths."""

    if not isinstance(files, Mapping):
        raise TypeError("site artifacts must be a mapping")
    root = Path(output)
    written: list[Path] = []
    for relative, contents in sorted(files.items()):
        data = (
            contents
            if isinstance(contents, bytes)
            else str(contents).encode("utf-8")
        )
        written.append(_write_artifact(root, str(relative), data))
    return tuple(written)


def write_site(
    model: SiteModel | Mapping[str, Any] | Sequence[Any],
    output: str | Path,
) -> tuple[Path, ...]:
    """Render a site model or source document, then write its artifacts."""

    if (
        isinstance(model, (str, Path))
        and not isinstance(output, (str, Path))
        and isinstance(output, (SiteModel, Mapping, Sequence))
    ):
        model, output = output, model
    if (
        isinstance(model, Mapping)
        and model
        and not any(key in _DOCUMENT_KEYS for key in model)
    ):
        raise SiteRenderError(
            "write_site expects a site document or model; "
            "use write_site_files for rendered artifacts"
        )
    return write_site_files(render_site(model), output)


class SiteRenderer:
    """A small object-oriented wrapper around the renderer functions."""

    def __init__(
        self,
        model: SiteModel | Mapping[str, Any] | Sequence[Any],
    ):
        self.model = _coerce_model(model)

    def render(self) -> dict[str, str]:
        return render_site(self.model)

    def render_bytes(self) -> dict[str, bytes]:
        return render_site_bytes(self.model)

    def write(self, output: str | Path) -> tuple[Path, ...]:
        return write_site(self.model, output)


__all__ = [
    "SEARCH_GLOBAL",
    "SiteRenderError",
    "SiteRenderer",
    "escape_html",
    "html_escape",
    "load_site_model",
    "render_module_page",
    "render_model_from_document",
    "render_package_page",
    "render_root_page",
    "render_search_index",
    "render_site",
    "render_site_bytes",
    "render_site_from_json",
    "render_site_from_mapping",
    "safe_href",
    "write_site",
    "write_site_files",
]
