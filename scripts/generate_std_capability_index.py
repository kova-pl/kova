"""Generate the std capability index from compiler frontend JSON."""

import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import subprocess

from std_visibility import PRIVATE_STD, check_compiler_policy
from audit_std_core_boundaries import keel_imports, mask_keel_source

LEVEL_ZERO_LIMIT = 550
SUMMARY_FILE = "std_capability_index.json"
FILE_LIST = "std_capability_files.txt"
PUBLIC_STABILITIES = {"Stable", "Beta"}
PACKAGE = re.compile(r"(?:std|x)(?:\.[A-Za-z_]\w*)+")
EXPERIMENTAL_PACKAGE = re.compile(r"@experimental\s*\([^)]*\)\s*(?:@\w+(?:\([^)]*\))?\s*)*package\b")
PRIVATE_NAMESPACE = PRIVATE_STD


def import_paths(path):
    parts = path.with_suffix("").parts
    key = ".".join(parts)
    if len(parts) >= 3 and parts[-1] == parts[-2]:
        yield ".".join(parts[:-1])
    yield key


def _compiler(root):
    return os.environ.get("KOVA_BIN") or "kova"


def _frontend_document(root, path):
    result = subprocess.run(
        [_compiler(root), "check", str(path), "--emit-sema-json"],
        cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        detail = result.stderr.strip() or f"compiler exited with status {result.returncode}"
        raise RuntimeError(f"compiler frontend did not emit semantic JSON for {path}: {detail}") from error


def _symbol_text(symbol):
    if isinstance(symbol, str):
        return symbol.strip()
    if not isinstance(symbol, dict):
        return ""
    for key in ("signature", "declaration", "text"):
        value = symbol.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())
    return ""


def _frontend_symbols(document):
    return {row["qualified_name"] for row in document.get("symbols", [])
            if row.get("is_pub") and row.get("qualified_name")}


def _tokens(masked):
    tokens = []
    index = 0
    while index < len(masked):
        if masked[index].isalpha() or masked[index] == "_":
            end = index + 1
            while end < len(masked) and (masked[end].isalnum() or masked[end] == "_"):
                end += 1
            tokens.append((masked[index:end], index, end))
            index = end
        else:
            if masked[index] in "{};=":
                tokens.append((masked[index], index, index + 1))
            index += 1
    return tokens


def _source_signatures(source, package, frontend_symbols):
    masked = mask_keel_source(source)
    tokens = _tokens(masked)
    signatures = set()
    owner = None
    brace_depth = 0
    index = 0
    while index < len(tokens):
        token, start, _ = tokens[index]
        if token == "{":
            brace_depth += 1
        elif token == "}":
            brace_depth = max(0, brace_depth - 1)
            if brace_depth == 0:
                owner = None
        if token == "impl" and brace_depth == 0 and index + 1 < len(tokens):
            candidate = tokens[index + 1][0]
            owner = candidate
        if token != "pub":
            index += 1
            continue
        kind_index = index + 1
        if kind_index < len(tokens) and tokens[kind_index][0] == "extern":
            kind_index += 1
        if kind_index + 1 >= len(tokens) or tokens[kind_index][0] not in {"fn", "const", "struct", "enum", "trait", "type"}:
            index += 1
            continue
        kind = tokens[kind_index][0]
        name = tokens[kind_index + 1][0]
        qualified = f"{package}.{name}"
        if (qualified not in frontend_symbols and kind == "fn") or kind_index != index + 1:
            index += 1
            continue
        end = tokens[kind_index + 2][1] if kind_index + 2 < len(tokens) else len(source)
        depth = 0
        cursor = end
        while cursor < len(masked):
            char = masked[cursor]
            if char in "([":
                depth += 1
            elif char in ")]":
                depth = max(0, depth - 1)
            elif depth == 0 and char in "{;=":
                break
            elif depth == 0 and char == "\n" and masked[start:cursor].count(")"):
                break
            cursor += 1
        text = " ".join(source[start:cursor].split())
        if owner and brace_depth:
            text = f"{owner}.{text.removeprefix('pub fn ')}"
        previous = masked[max(0, start - 256):start].rstrip()
        if text and not previous.endswith(("@internal", "@doc(hidden)")):
            signatures.add(text)
        index = kind_index + 2
    return signatures


def signatures_in_module(entry, sources, modules):
    package = sources[entry][0]
    signatures = set()
    pending = [entry]
    visited = set()
    while pending:
        path = pending.pop()
        if path in visited or path not in sources or sources[path][0] != package:
            continue
        visited.add(path)
        _, exports, imports = sources[path]
        signatures.update(exports)
        for name in imports:
            if name.startswith(("std.", "x.")) and name in modules:
                pending.append(modules[name])
            elif "." not in name:
                pending.extend((path.parent / name / f"{name}.kova", path.parent / f"{name}.kova"))
    return signatures


def scan_std(root, policies, files=None):
    sources, modules = {}, {}
    paths = (path for tree in ("std", "x") for path in (root / tree).rglob("*.kova"))
    for source_path in sorted(paths):
        relative = source_path.relative_to(root)
        top_level = ".".join(relative.with_suffix("").parts[:2])
        package = (files or {}).get(relative.as_posix())
        if top_level not in policies or not package or PRIVATE_NAMESPACE.search(package):
            continue
        document = _frontend_document(root, source_path)
        frontend_symbols = _frontend_symbols(document)
        sources[relative] = (
            package, _source_signatures(source_path.read_text(encoding="utf-8"), package, frontend_symbols),
            keel_imports(source_path.read_text(encoding="utf-8")),
        )
        for module in import_paths(relative):
            if module not in modules or len(relative.parts) > len(modules[module].parts):
                modules[module] = relative
    return sources, modules


def generate(root, destination):
    check_compiler_policy()
    manifest = json.loads((root / "contracts/std_core_manifest.json").read_text(encoding="utf-8"))
    policies = {}
    for name, row in manifest["packages"].items():
        stability = row.get("stability", "Stable" if row.get("tier") == "TIER1_FREEZE" else "Beta")
        if stability in PUBLIC_STABILITIES:
            policies[name] = stability
    sources, modules = scan_std(root, policies, manifest.get("query_files", {}))
    groups, slices = defaultdict(list), {}
    for module, entry in sorted(modules.items()):
        signatures = signatures_in_module(entry, sources, modules)
        if signatures:
            slices[module] = "\n".join(sorted(signatures)) + "\n"
            if module.startswith("std."):
                groups[module.split(".")[1]].append(module)
    level_zero = {"Stable": [], "Beta": []}
    for package, candidates in sorted(groups.items()):
        primary = min(candidates, key=lambda name: (name.count("."), name))
        level_zero[policies[f"std.{package}"]].append(primary.removeprefix("std."))
    summary = json.dumps({"prefix": "std.", **level_zero}, separators=(",", ":")) + "\n"
    if len(summary.encode("ascii")) > LEVEL_ZERO_LIMIT:
        raise ValueError("std capability summary exceeds its 550-token budget")
    destination.mkdir(parents=True, exist_ok=True)
    signature_dir = destination / "std"
    signature_dir.mkdir(exist_ok=True)
    expected = {f"{module}.txt": text for module, text in slices.items()}
    for name, text in expected.items():
        (signature_dir / name).write_text(text, encoding="utf-8", newline="\n")
    (destination / SUMMARY_FILE).write_text(summary, encoding="ascii", newline="\n")
    (destination / FILE_LIST).write_text(
        SUMMARY_FILE + "\n" + "".join(f"std/{name}\n" for name in sorted(expected)),
        encoding="ascii", newline="\n",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    generate(args.root, args.out)


if __name__ == "__main__":
    main()
