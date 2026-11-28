"""Validation for the versioned .bdoc payload."""

from collections import defaultdict
import re

from tools.doc.site_model import (
    module_page_id, package_page_id, relative_href, symbol_page_id, symbol_url,
    validate_kind, validate_name,
)

SCHEMA = "keel.doc.bundle.v1"
MAX_BYTES = 64 * 1024 * 1024
MAX_COORDINATE = 2**31 - 1
SPAN_FIELDS = ("rel_path", "start_line", "start_col", "end_line", "end_col")
POSITION_FIELDS = SPAN_FIELDS[1:]
MODES = {"run", "no_run", "compile_fail", "should_panic", "ignore"}
PAGE_URL = re.compile(r"p/[a-z0-9_-]+/[a-z0-9_-]+\.html")
ANCHOR = re.compile(r"[A-Za-z0-9_.-]+")


class BundleError(ValueError):
    """Invalid bundle or build input."""


def require(condition, message):
    if not condition:
        raise BundleError(message)


def record(value, fields, where):
    require(isinstance(value, dict) and value.keys() == set(fields.split()),
            f"{where} has invalid fields")


def array(value, where):
    require(isinstance(value, list), f"{where} must be an array")
    return value


def strings(value, fields):
    for field in fields.split():
        require(isinstance(value[field], str), f"{field} must be a string")


def nullable_string(value, field):
    require(value is None or isinstance(value, str), f"{field} must be a string or null")


def relative_path(path):
    require(isinstance(path, str) and not any(ord(c) < 32 or ord(c) == 127 for c in path)
            and not any(c in path for c in "\\:")
            and all(part not in {"", ".", ".."} for part in path.split("/")),
            f"invalid relative source path {path!r}")
    return path


def positions(span):
    return tuple(span[field] for field in POSITION_FIELDS)


def validate_span(span):
    record(span, " ".join(SPAN_FIELDS), "source span")
    relative_path(span["rel_path"])
    coordinates = positions(span)
    require(all(type(value) is int and 1 <= value <= MAX_COORDINATE
                for value in coordinates), "source span coordinates are out of bounds")
    require(coordinates[:2] <= coordinates[2:], "source span ends before it starts")


def contains(outer, inner):
    return (outer["rel_path"] == inner["rel_path"]
            and positions(outer)[:2] <= positions(inner)[:2]
            and positions(inner)[2:] <= positions(outer)[2:])


def identity_name(name):
    require(all(ord(c) >= 32 and ord(c) != 127 for c in name), "control character in name")
    try:
        return validate_name(name, what="documentation")
    except ValueError as error:
        raise BundleError(str(error)) from error


def kind_name(kind):
    require(isinstance(kind, str), "symbol kind must be a string")
    try:
        return validate_kind(kind)
    except ValueError as error:
        raise BundleError(str(error)) from error


def ordered_unique(key, previous, where):
    require(previous is None or previous < key, f"{where} must be sorted and unique")
    return key


def validate_pages(records):
    pages = {}
    urls = set()
    previous = None
    for page in array(records, "pages"):
        record(page, "id package module title documentation url", "page")
        strings(page, "id package module title documentation url")
        package = identity_name(page["package"])
        module = page["module"]
        require(page["id"] == (module_page_id(package, identity_name(module)) if module
                              else package_page_id(package)), "invalid page ID")
        previous = ordered_unique(page["id"], previous, "pages")
        require(PAGE_URL.fullmatch(page["url"]) and page["url"] not in urls,
                "invalid or duplicate page URL")
        package_page = pages.get(package_page_id(package))
        if module:
            require(package_page and package_page["url"].rsplit("/", 1)[0]
                    == page["url"].rsplit("/", 1)[0], "invalid parent package page")
        else:
            require(page["url"].endswith("/index.html"), "invalid package page URL")
        pages[page["id"]] = page
        urls.add(page["url"])
    return pages


def validate_symbols(records, pages):
    symbols = {}
    urls = set()
    previous = None
    for symbol in array(records, "symbols"):
        fields = "id package module kind name signature summary documentation aliases url"
        record(symbol, fields + " source_span doc_span", "symbol")
        strings(symbol, fields.replace(" aliases", ""))
        package, module, name = (identity_name(symbol[field]) for field in ("package", "module", "name"))
        kind = kind_name(symbol["kind"])
        require(symbol["kind"] == kind and symbol["id"] == symbol_page_id(package, module, kind, name),
                "invalid symbol ID")
        previous = ordered_unique(symbol["id"], previous, "symbols")
        page = pages.get(module_page_id(package, module))
        _, _, anchor = symbol["url"].partition("#")
        require(page and ANCHOR.fullmatch(anchor) and symbol["url"] == symbol_url(page["url"], anchor)
                and symbol["url"] not in urls, "invalid or duplicate symbol URL")
        aliases = array(symbol["aliases"], "aliases")
        require(all(isinstance(alias, str) for alias in aliases), "aliases must be strings")
        require(aliases == sorted(set(aliases)),
                "aliases must be sorted and unique")
        validate_span(symbol["source_span"])
        if symbol["doc_span"] is not None:
            validate_span(symbol["doc_span"])
        symbols[symbol["id"]] = symbol
        urls.add(symbol["url"])
    return symbols


def reference_key(reference):
    return tuple(reference[field] for field in ("source_id", "target_id", "target", "label"))


def validate_references(records, pages, symbols):
    objects = pages | symbols
    previous = None
    for reference in array(records, "references"):
        fields = "source_id target_id target label kind href"
        record(reference, fields, "reference")
        strings(reference, fields)
        previous = ordered_unique(reference_key(reference), previous, "references")
        source = objects.get(reference["source_id"])
        target = objects.get(reference["target_id"])
        require(source and target, "reference points to an unknown ID")
        source_url = source["url"].partition("#")[0]
        target_url, _, anchor = target["url"].partition("#")
        relation = "cross-package"
        if source["package"] == target["package"]:
            relation = "intra-page" if source_url == target_url else "intra-package"
        require(reference["kind"] == relation and reference["href"] == relative_href(
            source_url, target_url, anchor), "reference disagrees with its target")


def example_id(span):
    return f'example:{span["rel_path"]}:{span["start_line"]}:{span["start_col"]}'


def example_key(example):
    span = example["source_span"]
    return span["rel_path"], span["start_line"], span["start_col"]


def diagnostic_key(diagnostic):
    span = diagnostic["source_span"]
    return (span["rel_path"] if span else "", positions(span) if span else (),
            diagnostic["code"] is not None, diagnostic["code"] or "")


def doc_ranges(symbols):
    """Index documentation ranges by file, with inner ranges first."""
    by_file = defaultdict(list)
    for symbol in symbols:
        if span := symbol["doc_span"]:
            by_file[span["rel_path"]].append(symbol)

    def priority(symbol):
        line, col, end_line, end_col = positions(symbol["doc_span"])
        return -line, -col, end_line, end_col, symbol["id"]

    for entries in by_file.values():
        entries.sort(key=priority)
    return by_file


def example_owner(span, ranges):
    return next((item["id"] for item in ranges.get(span["rel_path"], ())
                 if contains(item["doc_span"], span)), None)


def validate_examples(records, symbols):
    owner_ranges = doc_ranges(symbols.values())
    previous = None
    for example in array(records, "examples"):
        record(example, "id symbol_id source_span code mode isolation expected error result", "example")
        strings(example, "id code mode isolation")
        nullable_string(example["expected"], "expected")
        nullable_string(example["error"], "error")
        require(example["mode"] in MODES and example["isolation"] in {"domain", "process"},
                "invalid doctest options")
        span = example["source_span"]
        validate_span(span)
        previous = ordered_unique(example_key(example), previous, "examples")
        require(example["id"] == example_id(span), "invalid example ID")
        require(example["symbol_id"] == example_owner(span, owner_ranges), "invalid example owner")
        lines = example["code"].split("\n")
        require(span["end_line"] - span["start_line"] == len(lines) - 1
                and span["end_col"] >= len(lines[-1].encode("utf-8")) + 1
                and (len(lines) != 1 or span["end_col"] - span["start_col"]
                     == len(lines[0].encode("utf-8"))), "invalid example code span")
        if (result := example["result"]) is None:
            continue
        record(result, "status diagnostics", "doctest result")
        strings(result, "status")
        status = result["status"]
        require(status in {"passed", "failed", "skipped"}, "invalid doctest result status")
        require((status == "skipped") == (example["mode"] == "ignore" and example["error"] is None)
                and (example["error"] is None or status == "failed"), "inconsistent doctest result")
        diagnostics = array(result["diagnostics"], "diagnostics")
        require((status != "skipped" or not diagnostics) and (status != "failed" or diagnostics),
                "inconsistent doctest diagnostics")
        for diagnostic in diagnostics:
            record(diagnostic, "code source_span", "doctest diagnostic")
            nullable_string(diagnostic["code"], "code")
            if (span := diagnostic["source_span"]) is not None:
                validate_span(span)
                require(positions(span)[:2] == positions(span)[2:],
                        "doctest diagnostic must have a point location")
        require(diagnostics == sorted(diagnostics, key=diagnostic_key), "unsorted doctest diagnostics")


def validate_payload(payload):
    record(payload, "site_name pages symbols references examples", "bundle payload")
    strings(payload, "site_name")
    pages = validate_pages(payload["pages"])
    symbols = validate_symbols(payload["symbols"], pages)
    validate_references(payload["references"], pages, symbols)
    validate_examples(payload["examples"], symbols)
