#!/usr/bin/env python3
"""Check every public std package from a consumer outside the checkout."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = re.compile(
    r"package[ \t\r\n]+(std(?:[ \t\r\n]*\.[ \t\r\n]*[A-Za-z_][A-Za-z_0-9]*)+)"
    r"[ \t]*(?=$|[\r\n;]|//|/\*)",
)
HEADER_TRIVIA = re.compile(r"[ \t\r\n;]+|//[^\r\n]*|/\*")
BLOCK_COMMENT = re.compile(r"/\*|\*/")
EXPORT = re.compile(
    r'^pub[ \t]+(?:extern[ \t]+"[^"]+"[ \t]+)?'
    r'(?:fn|struct|enum|trait|type|const|union)[ \t]+([A-Za-z_]\w*)',
    re.MULTILINE,
)
# These legacy API sketches ship beside the source that implements them.
REFERENCE_IMPLEMENTATIONS = {
    "collections/btree/btree_contract.kova": "collections/btree/btree.keel",
    "collections/lru/lru_contract.kova": "collections/lru/lru.keel",
    "iter/generic/iterator_contract.kova": "iter/generic/generic.keel",
    "sync/rwlock/rwlock.kova": "sync/rwlock/rwlock.keel",
    "unicode/text/text.kova": "unicode/text/text.keel",
}
REFERENCE_PREFIXES = ("// Reference-only ", "// Keel public API reference ")


def source_package(source):
    offset = 0
    while trivia := HEADER_TRIVIA.match(source, offset):
        offset = trivia.end()
        if trivia[0] == "/*":
            depth = 1
            for boundary in BLOCK_COMMENT.finditer(source, offset):
                depth += 1 if boundary[0] == "/*" else -1
                if depth == 0:
                    offset = boundary.end()
                    break
            else:
                return None
    declaration = PACKAGE.match(source, offset)
    if declaration is not None:
        return ".".join(part.strip() for part in declaration[1].split("."))
    return None


def public_sources(directory, internal):
    for path in sorted(directory.iterdir()):
        if path == internal:
            continue
        if path.is_dir():
            yield from public_sources(path, internal)
        elif path.suffix in {".keel", ".kova"}:
            yield path


def discover_packages(source_root):
    std = source_root / "std"
    packages = {}
    implementations = set()
    references = {}
    for path in public_sources(std, std / "internal"):
        relative = path.relative_to(std).as_posix()
        source = path.read_text(encoding="utf-8")
        if relative in REFERENCE_IMPLEMENTATIONS and source.startswith(REFERENCE_PREFIXES):
            references[relative] = REFERENCE_IMPLEMENTATIONS[relative]
            continue
        package = source_package(source)
        if package is None or package == "std.internal" or package.startswith("std.internal."):
            raise ValueError(f"{path.relative_to(source_root)} has no recognized public package declaration")
        exports = EXPORT.findall(source)
        packages.setdefault(package, set()).update(exports)
        implementations.add(relative)

        # Reconcile both root spellings the loader exposes. Other directories
        # can group subpackages or assets without having their own entry file.
        if path.parent == std or path.stem == path.parent.name:
            root = path.with_suffix("") if path.parent == std else path.parent
            module = ".".join(root.relative_to(source_root).parts)
            packages.setdefault(module, set()).update(exports)

    for reference, implementation in references.items():
        if implementation not in implementations:
            raise ValueError(f"std/{reference} has no discovered implementation at std/{implementation}")
    return packages


def check_import(compiler, consumer, package, symbol, env):
    entry = consumer / (package + ".keel")
    entry.write_text(f"import {package}.{{{symbol}}}\nfn main() -> void {{}}\n", encoding="utf-8")
    try:
        result = subprocess.run(
            [compiler, "check", "--format=json", entry],
            cwd=consumer, env=env, capture_output=True, encoding="utf-8", timeout=60,
        )
    except subprocess.TimeoutExpired:
        return "timed out after 60 seconds"

    try:
        report = json.loads(result.stdout)
        errors = [entry for entry in report["diagnostics"] if entry["severity"] == "error"]
    except (ValueError, KeyError, TypeError):
        return f"rc={result.returncode}, invalid JSON report\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}"
    if result.returncode == 0 and report.get("error_count") == 0 and not errors:
        return None
    diagnostics = [
        f"{error.get('file')}:{error.get('line')}:{error.get('col')} "
        f"{error.get('code')}: {error.get('message')}"
        for error in errors
    ]
    return "\n".join([f"rc={result.returncode}", *diagnostics, result.stderr.strip()]).rstrip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kova", type=Path, help="Stage-1 compiler executable")
    compiler = parser.parse_args().kova.resolve(strict=True)

    try:
        packages = discover_packages(ROOT)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if not packages:
        parser.error("discovered no public std packages")

    passed = 0
    temp_base = Path(tempfile.gettempdir()).resolve()
    if temp_base.is_relative_to(ROOT):
        temp_base = ROOT.parent
    with tempfile.TemporaryDirectory(prefix="kova-std-imports-", dir=temp_base) as directory:
        temp = Path(directory)
        consumer = temp / "consumer"
        consumer.mkdir()
        distribution = temp / "distribution"
        # Stage only bundled language/runtime sources. Resolving an import
        # must never depend on an ambient checkout or optional x packages.
        for tree in ("std", "core", "runtime"):
            shutil.copytree(ROOT / tree, distribution / tree)
        env = {
            **os.environ,
            "KEEL_SOURCE_ROOT": str(distribution),
            "KEEL_INSTALLED_ROOT": str(distribution),
            "KOVA_STD_DIR": str(distribution / "std"),
            "KEEL_STD_DIR": str(distribution / "std"),
            "KEEL_NO_CACHE": "1",
            "KEEL_GLOBAL_CACHE_DIR": str(temp / "cache"),
            "KEEL_VERIFY_MIDEND": "1",
        }
        for package, exports in sorted(packages.items()):
            if not exports:
                print(f"FAIL {package} has no public declaration to import", flush=True)
                continue
            symbol = min(exports)
            failure = check_import(compiler, consumer, package, symbol, env)
            if failure is None:
                passed += 1
                print(f"PASS {package}.{{{symbol}}} rc=0", flush=True)
            else:
                print(f"FAIL {package}.{{{symbol}}} {failure}", flush=True)

    print(f"External std imports passed {passed}/{len(packages)}")
    return 0 if passed == len(packages) else 1


if __name__ == "__main__":
    raise SystemExit(main())
