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
PACKAGE = re.compile(r"^package[ \t]+(std(?:\.[A-Za-z_]\w*)+)", re.MULTILINE)
EXPORT = re.compile(
    r'^pub[ \t]+(?:extern[ \t]+"[^"]+"[ \t]+)?'
    r'(?:fn|struct|enum|trait|type|const|union)[ \t]+([A-Za-z_]\w*)',
    re.MULTILINE,
)


def discover_packages(source_root):
    packages = {}
    for path in sorted((source_root / "std").rglob("*")):
        if path.suffix not in {".keel", ".kova"}:
            continue
        source = path.read_text(encoding="utf-8")
        declaration = PACKAGE.search(source)
        if declaration is None:
            continue
        package = declaration[1]
        if package == "std.internal" or package.startswith("std.internal."):
            continue
        exports = EXPORT.findall(source)
        packages.setdefault(package, set()).update(exports)

        # The loader also exposes directory roots by path. Some roots share
        # a package declaration with another directory (for example, cmap).
        if path.stem == path.parent.name:
            module = ".".join(path.parent.relative_to(source_root).parts)
            if module != "std.internal" and not module.startswith("std.internal."):
                packages.setdefault(module, set()).update(exports)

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

    packages = discover_packages(ROOT)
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
