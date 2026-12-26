#!/usr/bin/env python3
"""Inventory numeric length/index/width boundaries using lexical evidence only.

Pass 1 indexes declarations, imports/aliases, receiver types, and lexical
function/loop ranges. Pass 2 classifies only owner-confirmed sites and keeps
unresolved candidates as `unknown`. Source is never rewritten.
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path


EXTENSIONS = {".kova", ".c", ".h", ".cpp", ".hpp", ".rs"}
SYMBOLS = ("Vec", "Buf", "Bytes", "Slice", "Batch.take", "lossy_to")
CATEGORIES = (
    "ordinary_count",
    "abi",
    "layout",
    "batch_local_index",
    "intentional_truncation",
    "unknown",
)
WIDTHS = {"u8", "i8", "u16", "i16", "u32", "i32", "u64", "i64", "u128", "i128", "usize", "isize"}
NARROW = {"u8", "i8", "u16", "i16", "u32", "i32"}
LENGTH = {"len", "length", "byte_len", "text_len", "iter_len", "size"}
CAPACITY = {
    "capacity",
    "cap",
    "reserve",
    "try_reserve",
    "reserve_total",
    "try_reserve_total",
    "with_capacity",
    "try_with_capacity",
}
INDEX = {
    "at",
    "get",
    "get_copy",
    "get_mut",
    "get_or",
    "index_get",
    "index_of_byte",
    "read",
    "set",
    "index_set",
    "replace",
    "remove",
    "swap_remove",
    "take",
}
METHODS = LENGTH | CAPACITY | INDEX
IDENT = r"[A-Za-z_][A-Za-z0-9_]*"


@dataclass
class Decl:
    name: str
    kind: str
    line: int
    start: int
    end: int
    owner: str | None = None


@dataclass
class Scope:
    kind: str
    name: str
    start_line: int
    end_line: int
    start: int
    end: int
    parent: "Scope | None" = None


@dataclass
class FileIndex:
    path: Path
    rel: str
    target: str
    text: str
    clean: str
    starts: list[int]
    lines: list[str]
    scopes: list[Scope] = field(default_factory=list)
    decls: dict[str, list[Decl]] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    imports: dict[str, str] = field(default_factory=dict)
    receivers: list[tuple[int, int, str, str, bool]] = field(default_factory=list)
    scopes_by_line: list[list[Scope]] = field(default_factory=list)
    receiver_windows: dict[str, list[tuple[int, int, str, str]]] = field(default_factory=dict)


MASK = re.compile(
    r"//[^\n]*|/\*.*?\*/|\"\"\".*?\"\"\"|'''.*?'''|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'",
    re.DOTALL,
)


def mask_source(text: str) -> str:
    return MASK.sub(lambda match: "".join("\n" if character == "\n" else " " for character in match.group(0)), text)


def line_starts(text: str) -> list[int]:
    return [0] + [match.end() for match in re.finditer("\n", text)]


def line_of(starts: list[int], offset: int) -> int:
    return bisect.bisect_right(starts, offset)


def normalized(text: str) -> str:
    return " ".join(re.findall(r"[A-Za-z_][A-Za-z0-9_]*|::|->|=>|[{}()\[\];,.<>:+*/%&|^!~=-]", text))[:640]


def matching_brace(clean: str, opening: int) -> int:
    depth = 0
    for position in range(opening, len(clean)):
        if clean[position] == "{":
            depth += 1
        elif clean[position] == "}":
            depth -= 1
            if depth == 0:
                return position
    return len(clean) - 1


def brace_matches(clean: str) -> dict[int, int]:
    result: dict[int, int] = {}
    stack: list[int] = []
    for position, character in enumerate(clean):
        if character == "{":
            stack.append(position)
        elif character == "}" and stack:
            opening = stack.pop()
            result[opening] = position
    for opening in stack:
        result[opening] = len(clean) - 1
    return result


def declarations(
    clean: str,
    text: str,
    starts: list[int],
    brace_map: dict[int, int] | None = None,
) -> tuple[list[Scope], dict[str, list[Decl]]]:
    scopes: list[Scope] = []
    decls: dict[str, list[Decl]] = {}
    pairs = brace_map if brace_map is not None else brace_matches(clean)
    for match in re.finditer(
        rf"(?m)^[ \t]*(?:(?:pub|pub\s*\([^)]*\))\s+)?"
        rf"(?:extern\s+\"[^\"]+\"\s+)?(?:fn|func|function)\s+({IDENT})",
        clean,
    ):
        name = match.group(1)
        opening = clean.find("{", match.end())
        semicolon = clean.find(";", match.end())
        if opening < 0 or (semicolon >= 0 and semicolon < opening):
            continue
        end = pairs.get(opening, len(clean) - 1)
        line = line_of(starts, match.start())
        decls.setdefault(name, []).append(Decl(name, "function", line, match.start(), end))
        scopes.append(Scope("function", name, line, line_of(starts, end), match.start(), end))
    for match in re.finditer(
        rf"(?m)^[ \t]*(?:(?:pub|pub\s*\([^)]*\))\s+)?(?:struct|type|enum|trait|interface|class|union)\s+({IDENT})",
        clean,
    ):
        name = match.group(1)
        opening = clean.find("{", match.end())
        end = pairs.get(opening, len(clean) - 1) if opening >= 0 else match.end()
        line = line_of(starts, match.start())
        decls.setdefault(name, []).append(Decl(name, "type", line, match.start(), end))
        if opening >= 0:
            scopes.append(Scope("type", name, line, line_of(starts, end), match.start(), end))
    for match in re.finditer(
        rf"(?m)^[ \t]*(?:(?:pub|pub\s*\([^)]*\))\s+)?impl(?:\[[^\]]*\])?\s+(?:[^/\n{{]+?\s+for\s+)?({IDENT})",
        clean,
    ):
        name = match.group(1)
        opening = clean.find("{", match.end())
        if opening < 0:
            continue
        end = pairs.get(opening, len(clean) - 1)
        line = line_of(starts, match.start())
        decls.setdefault(name, []).append(Decl(name, "impl", line, match.start(), end))
        scopes.append(Scope("impl", name, line, line_of(starts, end), match.start(), end))
    for match in re.finditer(rf"(?m)^[ \t]*(?:for|while|loop)\b[^\n{{]*", clean):
        opening = clean.find("{", match.end())
        if opening < 0:
            continue
        end = pairs.get(opening, len(clean) - 1)
        line = line_of(starts, match.start())
        name = re.search(r"\b(?:for|while|loop)\b", match.group(0)).group(0)
        scopes.append(Scope("loop", name, line, line_of(starts, end), match.start(), end))
    scopes.sort(key=lambda scope: (scope.start, -scope.end))
    return scopes, decls


def scope_at(scopes: list[Scope], offset: int) -> Scope | None:
    candidates = [scope for scope in scopes if scope.start <= offset <= scope.end]
    return candidates[-1] if candidates else None


def function_at(scopes: list[Scope], offset: int) -> Scope | None:
    candidates = [scope for scope in scopes if scope.kind == "function" and scope.start <= offset <= scope.end]
    return candidates[-1] if candidates else None


def scopes_by_line(scopes: list[Scope], line_count: int) -> list[list[Scope]]:
    result: list[list[Scope]] = [[] for _ in range(line_count + 1)]
    for scope in scopes:
        for line in range(scope.start_line, min(scope.end_line, line_count) + 1):
            result[line].append(scope)
    return result


def build_index(root: Path, path: Path, target: str, text: str, clean: str) -> FileIndex:
    starts = line_starts(text)
    index = FileIndex(
        path=path,
        rel=path.relative_to(root).as_posix(),
        target=target,
        text=text,
        clean=clean,
        starts=starts,
        lines=text.splitlines(),
    )
    pairs = brace_matches(clean)
    index.scopes, index.decls = declarations(clean, text, starts, pairs)
    index.scopes_by_line = scopes_by_line(index.scopes, len(index.lines))
    for match in re.finditer(rf"(?m)^[ \t]*(?:import|use|from)\b[^\n;]*", clean):
        line = match.group(0)
        for alias in re.finditer(rf"({IDENT})\s+as\s+({IDENT})", line):
            original, name = alias.groups()
            if any(symbol in original for symbol in ("lossy_to", "to", "bitcast", "cast")):
                index.aliases[name] = "lossy_to"
            else:
                index.aliases[name] = original
        for symbol in SYMBOLS:
            if re.search(rf"\b{symbol}\b", line):
                index.imports.setdefault(symbol, symbol)
    # Parameter and local bindings establish the receiver type for `.len()`.
    for scope in index.scopes:
        if scope.kind != "function":
            continue
        header = clean[scope.start:clean.find("{", scope.start)]
        for binding in re.finditer(rf"({IDENT})\s*:\s*(?:\*?&)?({IDENT})", header):
            variable, type_name = binding.groups()
            canonical_type = index.aliases.get(type_name, type_name)
            index.receivers.append((scope.start, scope.end, canonical_type, variable, type_name in index.aliases))
        body = clean[scope.start:scope.end]
        binding_pattern = (
            rf"\b(?:let|let\s+mut|mut|val|var|auto)\s+({IDENT})"
            rf"\s*(?::|=)\s*(?:\*?&)?({IDENT})"
        )
        for binding in re.finditer(binding_pattern, body):
            variable, type_name = binding.groups()
            receiver = (
                scope.start,
                scope.end,
                index.aliases.get(type_name, type_name),
                variable,
                type_name in index.aliases,
            )
            index.receivers.append(receiver)
    return index


def canonical_for(index: FileIndex, name: str, offset: int) -> tuple[str, str]:
    if name in index.aliases:
        return index.aliases[name], "aliased"
    if name in index.imports:
        return index.imports[name], "resolved"
    if any(decl.kind == "function" and decl.start <= offset for decl in index.decls.get(name, [])):
        return name, "unresolved"
    return (name, "resolved") if name in SYMBOLS else (name, "unresolved")


def receiver_type(index: FileIndex, variable: str, offset: int) -> tuple[str, str] | None:
    matches = index.receiver_windows.get(variable, [])
    if not matches:
        matches = [
            (start, end, type_name, "aliased" if aliased else "resolved")
            for start, end, type_name, name, aliased in index.receivers
            if name == variable
        ]
        index.receiver_windows[variable] = matches
    containing = [
        (start, type_name, resolution)
        for start, end, type_name, resolution in matches
        if start <= offset <= end
    ]
    return containing[-1][1:] if containing else None


def widths(text: str) -> tuple[str, str, str]:
    found = re.findall(r"\b(?:u|i)(?:8|16|32|64|128|size)\b", text)
    target = re.search(r"\b(?:lossy_to|to|bitcast|cast)\s*\[\s*([A-Za-z0-9_]+)\s*\]", text)
    cast = re.search(r"\bas\s+([A-Za-z0-9_]+)\b", text)
    target_width = target.group(1) if target else cast.group(1) if cast else found[-1] if found else "unknown"
    source_width = found[0] if found else "unknown"
    target_width = target_width if target_width in WIDTHS else "unknown"
    source_width = source_width if source_width in WIDTHS else "unknown"
    lowered = text.lower()
    if "byte" in lowered:
        unit = "bytes"
    elif "len" in lowered or "count" in lowered:
        unit = "elements"
    else:
        unit = "unknown"
    return source_width, target_width, unit


def category(target: str, symbol: str, text: str, *, declaration: bool, owner: str | None, target_width: str) -> str:
    if symbol == "Batch.take":
        return "batch_local_index"
    if symbol == "lossy_to":
        return "intentional_truncation" if target_width in NARROW else "unknown"
    if target == "runtime" and owner in SYMBOLS and re.search(r"(?:keel_|_c_abi|extern\b)", text):
        return "abi"
    if declaration and target in {"runtime", "compiler"}:
        return "layout"
    if target in {"runtime", "compiler"} and re.search(r"\b(?:sizeof|size_of|offset_of|align_of|layout)\b", text):
        return "layout"
    return "ordinary_count"


def add_record(
    records: list[dict],
    index: FileIndex,
    *,
    kind: str,
    symbol: str,
    line: int,
    owner: str,
    signature: str,
    source: str,
    target: str,
    unit: str,
    category_value: str,
    resolution: str,
    loop: str,
    occurrence: int,
) -> None:
    identity = "\x1f".join((index.target, index.rel, owner, symbol, normalized(signature), str(occurrence)))
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
    records.append({
        "id": f"{index.target}:{digest}",
        "site_kind": kind,
        "symbol": symbol,
        "enclosing_declaration": owner,
        "source_width": source,
        "target_width": target,
        "unit": unit,
        "category": category_value,
        "resolution": resolution,
        "loop_context": loop,
        "evidence": {
            "target_id": index.target,
            "path": index.rel,
            "line": line,
            "snippet": index.lines[line - 1].strip()[:400] if 0 < line <= len(index.lines) else "",
        },
    })


def loop_context(index: FileIndex, offset: int) -> str:
    function = function_at(index.scopes, offset)
    for scope in sorted(
        (scope for scope in index.scopes if scope.kind == "loop" and scope.start <= offset <= scope.end),
        key=lambda scope: scope.start,
    ):
        if function is None or scope.start >= function.start:
            nested = [
                item
                for item in index.scopes
                if item.kind == "function"
                and scope.start < item.start <= offset <= item.end
            ]
            if not nested:
                return "in_loop"
    return "none"


def classify(index: FileIndex, records: list[dict]) -> None:
    occurrences: dict[tuple[str, str, str], int] = {}

    def enclosing_name(line: int) -> str:
        functions = [
            scope for scope in index.scopes_by_line[line]
            if scope.kind == "function"
        ]
        return functions[-1].name if functions else "<file>"

    def in_loop(line: int) -> str:
        functions = [
            scope for scope in index.scopes_by_line[line]
            if scope.kind == "function"
        ]
        for scope in index.scopes_by_line[line]:
            if scope.kind != "loop":
                continue
            if any(item.start > scope.start for item in functions):
                continue
            return "in_loop"
        return "none"

    def ordinal(symbol: str, owner: str, signature: str) -> int:
        key = (symbol, owner, normalized(signature))
        value = occurrences.get(key, 0)
        occurrences[key] = value + 1
        return value

    for name, values in index.decls.items():
        if name not in SYMBOLS:
            continue
        for declaration in values:
            if declaration.kind not in {"type", "impl", "function"}:
                continue
            text = index.lines[declaration.line - 1] if 0 < declaration.line <= len(index.lines) else ""
            add_record(
                records,
                index,
                kind="declaration",
                symbol=name,
                line=declaration.line,
                owner=declaration.owner or name,
                signature=text,
                source="unknown",
                target="unknown",
                unit="unknown",
                category_value=category(
                    index.target,
                    name,
                    text,
                    declaration=True,
                    owner=name,
                    target_width="unknown",
                ),
                resolution="resolved",
                loop="none",
                occurrence=ordinal(name, declaration.owner or name, text),
            )
    combined = re.compile(
        rf"(?:\bBatch\s*\.\s*take\s*\([^\n]*)"
        rf"|(?:\b(?:builtin\.)?(?:lossy_to|to|bitcast|cast)\s*\[[^\]]+\]\s*\([^\n]*)"
        rf"|(?:\b(?:Vec|IntVec|Buf|Bytes|Slice|MutSlice)"
        rf"\s*(?:\[[^\]]+\])?\s*(?:\.|::)\s*"
        rf"(?:new|with_capacity|try_with_capacity|with_capacity_in|"
        rf"filled|len|capacity|index_get|get|set|at|from_slice|slice_copy)"
        rf"\s*\([^\n]*)"
        rf"|(?:\b(?:narrow|lossy|truncate)\s*\[[^\]]+\]\s*\([^\n]*)"
    )
    for match in combined.finditer(index.clean):
        offset = match.start()
        line = line_of(index.starts, offset)
        receiver = re.search(rf"({IDENT})", match.group(0))
        name = receiver.group(1) if receiver else None
        if name == "Batch":
            symbol, owner, resolution = "Batch.take", "Batch.take", "resolved"
        elif (
            name in {"lossy_to", "to", "bitcast", "cast", "narrow", "lossy", "truncate"}
            or (name is None and "lossy_to" in match.group(0))
        ):
            symbol, owner, resolution = "lossy_to", *canonical_for(index, "lossy_to", offset)
        elif name in {"Vec", "IntVec"}:
            symbol, owner, resolution = "Vec", *canonical_for(index, name, offset)
        elif name in {"Buf", "Bytes", "Slice", "MutSlice"}:
            symbol, owner, resolution = name, *canonical_for(index, name, offset)
        else:
            method_match = re.search(rf"\.({IDENT})", match.group(0))
            method = method_match.group(1) if method_match else None
            if method not in METHODS:
                continue
            receiver = receiver_type(index, name, offset) if name else None
            if receiver is None:
                continue
            symbol, resolution = receiver
            owner = symbol
            if any(decl.kind == "function" and decl.start <= offset for decl in index.decls.get(method, [])):
                continue
        if symbol not in SYMBOLS:
            continue
        if symbol == "lossy_to":
            owner, resolution = canonical_for(index, "lossy_to", offset)
        line_text = index.lines[line - 1] if 0 < line <= len(index.lines) else ""
        source, target, unit = widths(line_text)
        owner_name = enclosing_name(line)
        category_value = (
            "unknown"
            if resolution == "unresolved"
            else category(
                index.target,
                symbol,
                line_text,
                declaration=False,
                owner=owner,
                target_width=target,
            )
        )
        add_record(
            records,
            index,
            kind="call",
            symbol=symbol,
            line=line,
            owner=owner_name,
            signature=match.group(0),
            source=source,
            target=target,
            unit=unit,
            category_value=category_value,
            resolution=resolution,
            loop=in_loop(line),
            occurrence=ordinal(symbol, owner_name, match.group(0)),
        )
    for match in re.finditer(rf"\b({IDENT})\.({IDENT})\s*\([^\n]*", index.clean):
        variable, method = match.groups()
        if method not in METHODS or variable == "self":
            continue
        offset = match.start()
        if any(
            decl.kind == "function" and decl.start <= offset
            for decl in index.decls.get(method, [])
        ):
            continue
        receiver = receiver_type(index, variable, offset)
        if receiver is None:
            continue
        owner, resolution = receiver
        if owner not in SYMBOLS:
            continue
        line = line_of(index.starts, offset)
        line_text = index.lines[line - 1] if 0 < line <= len(index.lines) else ""
        source, target, unit = widths(line_text)
        owner_name = enclosing_name(line)
        category_value = category(
            index.target,
            owner,
            line_text,
            declaration=False,
            owner=owner,
            target_width=target,
        )
        add_record(
            records,
            index,
            kind="call",
            symbol=owner,
            line=line,
            owner=owner_name,
            signature=match.group(0),
            source=source,
            target=target,
            unit=unit,
            category_value=category_value,
            resolution=resolution,
            loop=in_loop(line),
            occurrence=ordinal(owner, owner_name, match.group(0)),
        )
    for match in re.finditer(rf"\bself\.({IDENT})\s*\([^\n]*", index.clean):
        method = match.group(1)
        if method not in METHODS:
            continue
        offset = match.start()
        impls = [
            declaration
            for values in index.decls.values()
            for declaration in values
            if declaration.kind == "impl"
            and declaration.start <= offset <= declaration.end
        ]
        if not impls:
            continue
        owner = impls[-1].name
        if owner not in SYMBOLS:
            continue
        line = line_of(index.starts, offset)
        line_text = index.lines[line - 1] if 0 < line <= len(index.lines) else ""
        source, target, unit = widths(line_text)
        owner_name = enclosing_name(line)
        category_value = category(
            index.target,
            owner,
            line_text,
            declaration=False,
            owner=owner,
            target_width=target,
        )
        add_record(
            records,
            index,
            kind="call",
            symbol=owner,
            line=line,
            owner=owner_name,
            signature=match.group(0),
            source=source,
            target=target,
            unit=unit,
            category_value=category_value,
            resolution="resolved",
            loop=in_loop(line),
            occurrence=ordinal(owner, owner_name, match.group(0)),
        )


def files_for(root: Path, target: str) -> list[Path]:
    base = root / target
    if not base.is_dir():
        return []
    return sorted(
        (
            path
            for path in base.rglob("*")
            if path.is_file() and path.suffix.lower() in EXTENSIONS
        ),
        key=lambda path: path.relative_to(root).as_posix(),
    )


def revision(root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else "unknown"


def summarize(records) -> dict:
    result = {
        key: {
            "overall": 0,
            "by_symbol": {symbol: 0 for symbol in SYMBOLS},
            "by_category": {category: 0 for category in CATEGORIES},
        }
        for key in ("static_sites", "in_loop_sites")
    }
    for record in records:
        bucket = result["in_loop_sites" if record["loop_context"] == "in_loop" else "static_sites"]
        bucket["overall"] += 1
        bucket["by_symbol"][record["symbol"]] += 1
        bucket["by_category"][record["category"]] += 1
    return result


def scan(repo_root: Path, goosedb_dir: Path | None) -> dict:
    missing = [name for name in ("std", "compiler", "runtime") if not (repo_root / name).is_dir()]
    if missing:
        raise FileNotFoundError("mandatory target roots missing: " + ", ".join(sorted(missing)))
    rev = revision(repo_root)
    targets = [
        {"target_id": target, "status": "complete", "revision": rev}
        for target in ("compiler", "runtime", "std")
    ]
    uncovered: list[dict] = []
    optional: list[tuple[str, Path, list[Path]]] = []
    if goosedb_dir is not None and goosedb_dir.is_dir():
        targets.append({"target_id": "goosedb", "status": "complete", "revision": revision(goosedb_dir)})
        goosedb_files = [
            path
            for path in goosedb_dir.rglob("*")
            if path.is_file() and path.suffix.lower() in EXTENSIONS
        ]
        optional.append(("goosedb", goosedb_dir, goosedb_files))
    else:
        targets.append({"target_id": "goosedb", "status": "unavailable", "revision": "unknown"})
        uncovered.append({"target_id": "goosedb", "item_id": "checkout", "reason_code": "missing_checkout", "detail": "optional --goosedb-dir checkout was not supplied or does not exist"})
    inputs = [("compiler", repo_root, files_for(repo_root, "compiler")), ("runtime", repo_root, files_for(repo_root, "runtime")), ("std", repo_root, files_for(repo_root, "std"))] + optional
    records: list[dict] = []
    for target, root, paths in inputs:
        for path in paths:
            text = path.read_text(encoding="utf-8")
            index = build_index(root, path, target, text, mask_source(text))
            classify(index, records)
    by_id = {record["id"]: record for record in records}
    if len(by_id) != len(records):
        raise ValueError("duplicate stable record ids")
    return {
        "schema_version": 1,
        "artifact_id": "numeric-boundaries",
        "commit": rev,
        "targets_checked": sorted(targets, key=lambda target: target["target_id"]),
        "uncovered_items": sorted(uncovered, key=lambda item: (item["target_id"], item["item_id"], item["reason_code"])),
        "summary": summarize(by_id.values()),
        "records": sorted(by_id.values(), key=lambda record: record["id"]),
    }


def validate(report: dict) -> None:
    if set(report) != {"schema_version", "artifact_id", "commit", "targets_checked", "uncovered_items", "summary", "records"}:
        raise ValueError("schema identity mismatch")
    if report["schema_version"] != 1 or report["artifact_id"] != "numeric-boundaries":
        raise ValueError("schema identity mismatch")
    if [target["target_id"] for target in report["targets_checked"]] != ["compiler", "goosedb", "runtime", "std"]:
        raise ValueError("targets_checked ordering mismatch")
    ids = [record["id"] for record in report["records"]]
    if ids != sorted(ids) or len(ids) != len(set(ids)):
        raise ValueError("records must be sorted and unique")
    for record in report["records"]:
        if set(record) != {"id", "site_kind", "symbol", "enclosing_declaration", "source_width", "target_width", "unit", "category", "resolution", "loop_context", "evidence"}:
            raise ValueError("record shape mismatch")
        if record["symbol"] not in SYMBOLS or record["category"] not in CATEGORIES:
            raise ValueError("record enum mismatch")
        if record["resolution"] not in {"resolved", "aliased", "unresolved"} or record["loop_context"] not in {"none", "in_loop"}:
            raise ValueError("record resolution/loop mismatch")
        if record["evidence"]["target_id"] != record["id"].split(":", 1)[0]:
            raise ValueError("evidence target mismatch")
        if "\\" in record["evidence"]["path"]:
            raise ValueError("evidence path must use forward slashes")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--goosedb-dir")
    args = parser.parse_args(argv)
    root = Path(args.repo_root).resolve()
    output = Path(args.output_dir).resolve()
    goosedb = Path(args.goosedb_dir).resolve() if args.goosedb_dir else None
    try:
        report = scan(root, goosedb)
        validate(report)
    except (FileNotFoundError, ValueError, OSError, UnicodeError) as error:
        print(f"numeric-boundaries: {error}", file=sys.stderr)
        return 2
    output.mkdir(parents=True, exist_ok=True)
    destination = output / "numeric-boundaries.v1.json"
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(destination), "records": len(report["records"]), "summary": report["summary"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
