"""Generate the offline std capability summary and per-import signatures."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import re

from std_visibility import PRIVATE_STD, check_compiler_policy
from audit_std_core_boundaries import keel_imports, mask_keel_source


LEVEL_ZERO_LIMIT = 550
SUMMARY_FILE = "std_capability_index.json"
FILE_LIST = "std_capability_files.txt"
PUBLIC_STABILITIES = {"Stable", "Beta"}
PACKAGE = r"(?:std|x)(?:\.[A-Za-z_]\w*)+"
PACKAGE_LINE = re.compile(rf"(?m)^package\s+({PACKAGE})[ \t]*$")
# Apply only to masked source so comments and string literals cannot opt in.
EXPERIMENTAL_PACKAGE = re.compile(r"@experimental\s*\([^)]*\)\s*(?:@\w+(?:\([^)]*\))?\s*)*package\b")
PRIVATE_NAMESPACE = PRIVATE_STD
DECLARATION = re.compile(
    r"\b(?:pub\s+(?:extern\s+)?(fn|const|struct|enum|trait|type)\s+([A-Za-z_]\w*)"
    r"|impl\b)|[{}]"
)
IMPL_NAME = re.compile(r"impl\s*(?:\[[^\]]*\]\s*)?([A-Za-z_]\w*)")
HIDDEN_ATTRIBUTE = re.compile(r"(?:@internal\b|@doc\(\s*hidden\s*\))(?:\s*@\w+(?:\([^\n]*\))?)*\s*$")


def signature_end(masked, declaration, kind):
    # Parentheses and square brackets can contain multiline parameter lists
    # and higher-order types. The outer body or initializer ends a signature.
    depth = 0
    for index in range(declaration.end(), len(masked)):
        char = masked[index]
        if char in "([":
            depth += 1
        elif char in ")]":
            depth -= 1
        elif depth == 0:
            if char in "{};" or (char == "=" and kind == "const"):
                return index
            if char == "\n" and (kind != "fn" or ")" in masked[declaration.end():index]):
                return index
    return len(masked)


def public_signatures(source, masked):
    scope = []
    pending = None
    offset = 0
    signatures = set()
    while match := DECLARATION.search(masked, offset):
        offset = match.end()
        if match[0] == "impl" and not scope:
            owner = IMPL_NAME.match(masked, match.start())
            if owner:
                pending = owner[1]
        elif match[0] == "{":
            scope.append(pending)
            pending = None
        elif match[0] == "}":
            if scope:
                scope.pop()
        elif match[1] and (not scope or (len(scope) == 1 and scope[0] and match[1] == "fn")):
            end = signature_end(masked, match, match[1])
            offset = end
            if HIDDEN_ATTRIBUTE.search(masked[max(0, match.start() - 256):match.start()]):
                continue
            signature = " ".join(source[match.start():end].split())
            if PRIVATE_NAMESPACE.search(signature) or re.search(r'\bextern\s+"[cC]"', signature) or not signature:
                continue
            if scope:
                signature = f"{scope[0]}.{signature.removeprefix('pub fn ')}"
            signatures.add(signature)
    return signatures


def import_paths(path):
    parts = path.with_suffix("").parts
    key = ".".join(parts)
    if len(parts) >= 3 and parts[-1] == parts[-2]:
        yield ".".join(parts[:-1])
    yield key


def scan_std(root, policies, files=None):
    sources = {}
    modules = {}
    for path in sorted(p for tree in ("std", "x") for p in (root / tree).rglob("*.kova")):
        relative = path.relative_to(root)
        top_level = ".".join(relative.with_suffix("").parts[:2])
        if top_level not in policies:
            continue
        source = path.read_text(encoding="utf-8")
        masked = mask_keel_source(source)
        declared = PACKAGE_LINE.search(masked)
        if not declared or (files is not None and files.get(relative.as_posix()) != declared[1]) or PRIVATE_NAMESPACE.search(declared[1]):
            continue
        if EXPERIMENTAL_PACKAGE.search(masked):
            policies[top_level] = "Beta"
        sources[relative] = (declared[1], public_signatures(source, masked), keel_imports(source))
        for module in import_paths(relative):
            # Nested entries have precedence over a sibling flat file.
            if module not in modules or len(relative.parts) > len(modules[module].parts):
                modules[module] = relative
    return sources, modules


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
            if name.startswith(("std.", "x.")):
                if name in modules:
                    pending.append(modules[name])
            elif "." not in name:
                pending.extend((path.parent / name / f"{name}.kova", path.parent / f"{name}.kova"))
    return signatures


def generate(root, destination):
    check_compiler_policy()
    manifest = json.loads((root / "contracts/std_core_manifest.json").read_text(encoding="utf-8"))
    policies = {}
    for package, row in manifest["packages"].items():
        if not re.fullmatch(PACKAGE, package) or PRIVATE_NAMESPACE.search(package):
            continue
        stability = row.get("stability", "Stable" if row["tier"] == "TIER1_FREEZE" else "Beta")
        if stability in PUBLIC_STABILITIES:
            policies[package] = stability

    sources, modules = scan_std(root, policies, manifest.get("query_files", {}))
    groups = defaultdict(list)
    slices = {}
    for module, entry in sorted(modules.items()):
        signatures = signatures_in_module(entry, sources, modules)
        if signatures:
            slices[module] = "\n".join(sorted(signatures)) + "\n"
            if module.startswith("x."):
                continue
            groups[".".join(module.split(".")[:2])].append(module)

    # The summary shares the std. prefix. Use an actual import path for
    # packages that ship submodules without a top-level entry.
    level_zero = {"Stable": [], "Beta": []}
    for package, candidates in sorted(groups.items()):
        primary = min(candidates, key=lambda name: (name.count("."), name))
        level_zero[policies[package]].append(primary.removeprefix("std."))
    summary = json.dumps({"prefix": "std.", **level_zero}, separators=(",", ":")) + "\n"
    # All summary text is ASCII. The byte count bounds byte-based tokenizers,
    # including the least favorable case of one token per byte.
    if len(summary.encode("ascii")) > LEVEL_ZERO_LIMIT:
        raise ValueError("std capability summary exceeds its 550-token budget")

    destination.mkdir(parents=True, exist_ok=True)
    signature_dir = destination / "std"
    signature_dir.mkdir(exist_ok=True)
    expected = {f"{module}.txt": text for module, text in slices.items()}
    for name, text in expected.items():
        (signature_dir / name).write_text(text, encoding="utf-8", newline="\n")
    for path in signature_dir.glob("*.txt"):
        if path.name not in expected:
            path.unlink()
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
