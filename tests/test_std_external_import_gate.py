#!/usr/bin/env python3
"""Check public std imports and reserved modules from an external consumer."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from std_visibility import PACKAGES, PRIVATE_STD, check_compiler_policy

IMPORT_TIMEOUT_SECONDS = 180
PACKAGE = re.compile(
    r"package[ \t\r\n]+(std(?:[ \t\r\n]*\.[ \t\r\n]*[A-Za-z_][A-Za-z_0-9]*)+)"
    r"[ \t]*(?=$|[\r\n;]|//|/\*)",
)
HEADER_TRIVIA = re.compile(r'@experimental\s*\(\s*reason\s*:\s*"(?:[^"\\]|\\.)*"\s*\)|[ \t\r\n;]+|//[^\r\n]*|/\*')
BLOCK_COMMENT = re.compile(r"/\*|\*/")
EXPORT = re.compile(
    r'^pub[ \t]+(?:extern[ \t]+"[^"]+"[ \t]+)?'
    r'(?:fn|struct|enum|trait|type|const|union)[ \t]+([A-Za-z_]\w*)',
    re.MULTILINE,
)
# These legacy API sketches ship beside the source that implements them.
REFERENCE_IMPLEMENTATIONS = {
    "collections/btree/btree_contract.kova": "collections/btree/btree.kova",
    "collections/lru/lru_contract.kova": "collections/lru/lru.kova",
    "iter/generic/iterator_contract.kova": "iter/generic/generic.kova",
    "sync/rwlock/rwlock_reference.kova": "sync/rwlock/rwlock.kova",
    "unicode/text/text_reference.kova": "unicode/text/text.kova",
}
REFERENCE_PREFIXES = ("// Reference-only ", "// Keel public API reference ")
# kova emits one Make rule, doubling dollar signs and escaping whitespace,
# hash and non-drive colon with an odd backslash run.
DEPFILE_CHUNK = re.compile(r"\\*[ \t#:]|[^\\ \t#:$]+|\\+|\$\$|\$")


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
        # Recipe snippets are standalone package main examples, not std modules.
        if path in (internal, internal.parent / "recipes"):
            continue
        if path.is_dir():
            yield from public_sources(path, internal)
        elif path.suffix == ".kova":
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
        exports = []
        for declaration in EXPORT.finditer(source):
            attributes = re.search(r"(?m)(?:^@[^\n]*\n)+\Z", source[:declaration.start()])
            if attributes and re.search(r"(?m)^@internal(?:\s|\(|$)", attributes.group()):
                continue
            exports.append(declaration.group(1))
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
    if source_root == ROOT:
        check_compiler_policy()
        for name, row in PACKAGES.items():
            if row["tier"] == "INTERNAL_ONLY":
                packages.setdefault(name, {"reserved"})
        discovered = {".".join(name.split(".")[:2]) for name in packages}
        expected = {name for name in PACKAGES if name.startswith("std.")}
        if discovered != expected:
            raise ValueError(f"std import inventory differs from manifest: {sorted(discovered ^ expected)}")
    return packages


def depfile_sources(depfile):
    rule = depfile.read_text(encoding="utf-8").removesuffix("\n")
    target, separator, inputs = rule.partition(": ")
    if not target or not separator or not inputs or "\n" in rule:
        raise ValueError(f"expected one nonempty dependency rule in {depfile}")

    path = ""
    for match in DEPFILE_CHUNK.finditer(inputs + " "):
        chunk = match[0]
        special = chunk[-1]
        if special in " \t#:":
            backslashes = len(chunk) - 1
            path += "\\" * (backslashes // 2)
            if backslashes % 2:
                path += special
            elif special in " \t":
                if path:
                    yield Path(path)
                    path = ""
            elif special == ":" and os.name == "nt" and len(path) == 1:
                path += special
            else:
                raise ValueError(f"unescaped {special!r} in {depfile}")
        elif chunk == "$":
            raise ValueError(f"unescaped dollar sign in {depfile}")
        else:
            path += "$" if chunk == "$$" else chunk
    if path:
        raise ValueError(f"unterminated dependency path in {depfile}")


def verify_dependencies(depfile, distribution, entry):
    distribution = distribution.resolve(strict=True)
    entry = entry.resolve(strict=True)
    sources = set()
    for path in depfile_sources(depfile):
        if not path.is_absolute():
            raise ValueError(f"dependency path must be absolute: {path}")
        resolved = path.resolve(strict=True)
        if not resolved.is_file() or not resolved.is_relative_to(distribution):
            raise ValueError(f"dependency outside staged distribution: {path} (resolved to {resolved})")
        sources.add(resolved)

    staged_std = distribution / "std"
    if entry not in sources or not any(source.is_relative_to(staged_std) for source in sources):
        raise ValueError(f"dependency trace is missing the consumer or staged std sources: {depfile}")


def check_import(compiler, consumer, distribution, package, symbol, env, *, reserved):
    entry = consumer / (package + ".kova")
    output = entry.with_suffix(".o")
    depfile = entry.with_suffix(".d")
    entry.write_text(f"import {package}.{{{symbol}}}\nfn main() -> void {{}}\n", encoding="utf-8")
    command = [compiler, "build", entry, "--emit-obj", "-o", output, "--emit-depfile", depfile]
    if package == "std.unicode.text":
        # Avoid expensive debug code generation for the generated Unicode
        # tables. The cold import still emits a native object and depfile.
        command.append("-O2")
    if reserved:
        command.append("--format=json")
    try:
        result = subprocess.run(
            command,
            cwd=consumer, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding="utf-8", timeout=IMPORT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return f"timed out after {IMPORT_TIMEOUT_SECONDS} seconds"

    if reserved:
        message = f"cannot import internal module `{package}`"
        if result.returncode == 1:
            try:
                [diagnostic] = json.loads(result.stdout)["diagnostics"]
                if (
                    diagnostic["code"] == "E0925"
                    and diagnostic["severity"] == "error"
                    and diagnostic["message"] == message
                ):
                    return None
            except (KeyError, TypeError, ValueError):
                pass
        return f"expected E0925: {message}\nrc={result.returncode}\n{result.stdout.strip()[-2000:]}"

    if result.returncode != 0:
        return f"rc={result.returncode}\n{result.stdout.strip()[-2000:]}"
    try:
        verify_dependencies(depfile, distribution, entry)
    except (OSError, ValueError) as error:
        return f"rc=0, dependency containment failed: {error}"
    return None


def main():
    from migrated_l3.compiler_sidecar import stage_distribution_compiler

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kova", type=Path, help="Stage-1 compiler executable")
    parser.add_argument("--jobs", type=int, default=1, help="concurrent cold imports")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    compiler = args.kova.resolve(strict=True)

    try:
        packages = discover_packages(ROOT)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    if not packages:
        parser.error("discovered no public std packages")

    compiled = 0
    rejected = 0
    temp_base = Path(tempfile.gettempdir()).resolve()
    if temp_base.is_relative_to(ROOT):
        temp_base = ROOT.parent
    with tempfile.TemporaryDirectory(prefix="kova-std-imports-", dir=temp_base) as directory:
        temp = Path(directory)
        distribution = temp / "distribution"
        # Stage only bundled language/runtime sources. Resolving an import
        # must never depend on an ambient checkout or optional x packages.
        for tree in ("std", "core", "runtime"):
            shutil.copytree(ROOT / tree, distribution / tree)
        # Bundled annotation privileges follow the executable's distribution.
        staged_compiler = stage_distribution_compiler(compiler, distribution)
        consumer = distribution / "consumer"
        consumer.mkdir()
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
        def run_package(item):
            package, exports = item
            if not exports:
                return f"FAIL {package} has no public declaration to import", 0, 0
            symbol = min(exports)
            workspace = consumer / package
            workspace.mkdir()
            # Keep the reserved modules in the inventory and check that the
            # staged compiler enforces the same boundary as the checkout.
            reserved = bool(PRIVATE_STD.match(package))
            failure = check_import(staged_compiler, workspace, distribution, package, symbol, env, reserved=reserved)
            if failure is not None:
                return f"FAIL {package}.{{{symbol}}} {failure}", 0, 0
            if reserved:
                return f"PASS {package}.{{{symbol}}} rejected with E0925", 0, 1
            return f"PASS {package}.{{{symbol}}} rc=0", 1, 0

        with ThreadPoolExecutor(max_workers=args.jobs) as executor:
            for message, compile_count, reject_count in executor.map(run_package, sorted(packages.items())):
                print(message, flush=True)
                compiled += compile_count
                rejected += reject_count

    passed = compiled + rejected
    print(
        f"External std import checks passed {passed}/{len(packages)} "
        f"({compiled} compiled, {rejected} rejected with E0925)"
    )
    return 0 if passed == len(packages) else 1


if __name__ == "__main__":
    raise SystemExit(main())
