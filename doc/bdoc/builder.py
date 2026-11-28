"""Build a bundle from a documentation site definition and its source checkout."""

from pathlib import Path

from tools.doc.site_model import build_site_from_mapping, symbol_page_id

from .bundle import Bundle
from .doctests import SUFFIXES, extract_examples, verify_examples
from .schema import array, doc_ranges, kind_name, record, reference_key, require
from .sources import SourceTree


def source_spans(packages, sources):
    spans = {}
    for package in packages:
        for module in package.get("modules", ()):
            for symbol in module.get("symbols", ()):
                symbol_id = symbol_page_id(str(package["name"]), str(module["name"]),
                                           kind_name(str(symbol["kind"])), str(symbol["name"]))
                require("source_span" in symbol, f"{symbol_id} requires source_span")
                spans[symbol_id] = {
                    "source_span": sources.span(symbol["source_span"]),
                    "doc_span": sources.span(symbol["doc_span"]) if symbol.get("doc_span") is not None else None,
                }
    return spans


def build_bundle(document, source_root, *, verify=False, compiler=None, timeout=30):
    """Build from site-model input extended with source spans and doctest files."""
    if isinstance(document, list):
        document = {"packages": document}
    require(isinstance(document, dict) and "packages" in document,
            "bundle input must be a site document or package list")
    packages = array(document["packages"], "packages")
    model = build_site_from_mapping(document, strict=True)
    sources = SourceTree(source_root)
    spans = source_spans(packages, sources)
    pages = [
        {field: getattr(page, field) for field in ("id", "package", "module", "title", "documentation", "url")}
        for page in model.pages
    ]
    symbols = []
    anchors = {}
    for symbol in model.symbols:
        entry = symbol.to_dict()
        for field in ("anchor", "canonical_name", "page_id"):
            del entry[field]
        entry.update(spans[symbol.id])
        symbols.append(entry)
        anchors[symbol.page_id, symbol.anchor] = symbol.id

    references = []
    for link in model.links:
        if link.status == "resolved":
            references.append({
                "source_id": link.source_id,
                "target_id": anchors[link.page_id, link.anchor] if link.anchor else link.page_id,
                "target": link.target,
                "label": link.label,
                "href": link.href,
                "kind": link.kind,
            })

    files = {}
    for entry in array(document.get("doctest_files", []), "doctest_files"):
        if isinstance(entry, dict):
            record(entry, "path package_root", "doctest file")
            path = sources.normalize(entry["path"])
            package_root = sources.package_root(entry["package_root"])
            require(files.get(path) in (None, package_root), f"conflicting doctest package roots for {path!r}")
            files[path] = package_root
        else:
            path = sources.normalize(entry)
            files.setdefault(path, None)
        require(Path(path).suffix in SUFFIXES, f"unsupported doctest source {path!r}")
    for symbol in symbols:
        for span in (symbol["source_span"], symbol["doc_span"]):
            if span and Path(span["rel_path"]).suffix in SUFFIXES:
                files.setdefault(span["rel_path"], None)
    examples = extract_examples(sources, files, doc_ranges(symbols))
    if verify:
        verify_examples(sources, examples, files, compiler=compiler, timeout=timeout)

    return Bundle({
        "site_name": model.site_name,
        "pages": pages,
        "symbols": symbols,
        "references": sorted(references, key=reference_key),
        "examples": examples,
    })
