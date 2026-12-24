#!/usr/bin/env python3
# verify_cmd: python3 -B scripts/check_cpp_loc_guard.py && python3 -B -m unittest -v tests/test_cpp_loc_guard.py tests/test_llvm_bridge_cache.py tests/tooling/test_std_core_boundaries.py && git diff --check
"""Check the C++ retirement budget and fingerprint LLVM bridge builds.

With no subcommand, print an informational JSON C++ LOC report and exit 0.
Use --enforce --limit N to exit 1 when C++ LOC exceeds N.
The cache-key subcommand takes the resolved target triple, toolchain identities
(including the C++ compiler, LLVM, LLD and any SDK in use), and effective build
options. Supply toolchain identities and build options as JSON objects. Use
arrays for ordered compiler or linker flags.
"""

from __future__ import annotations

import argparse
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import re
import stat


ROOT = Path(__file__).resolve().parents[1]
BRIDGE_DIR = Path("compiler/backend/llvm/bridge")
ABI_HEADER = BRIDGE_DIR / "llvm_bridge.h"
HOTPATCH_RELOC_HEADER = Path("runtime/native/hotpatch_reloc_core.h")
ABI_DEFINE = re.compile(
    rb"[ \t]*#[ \t]*define[ \t]+KEEL_LLVM_BRIDGE_ABI_VERSION[ \t]+([0-9]+)[ \t]*(?://.*)?"
)

CPP_SUFFIXES = frozenset({
    ".C", ".c++", ".cc", ".cpp", ".cppm", ".cxx", ".h", ".h++", ".hh", ".hpp",
    ".hxx", ".inc", ".inl", ".ipp", ".ixx", ".mm", ".tpp",
})
EXCLUDED_ROOT_DIRECTORIES = (
    ".cache", ".git", "benchmarks", "build", "cmake-build-*", "generated",
    "tests", "third_party", "vendor",
)
C_HEADER_DIRECTORIES = (
    "runtime/abi/include/keel/runtime", "runtime/abi/include/kova/runtime",
    "sdk/runtime", "runtime/native", "runtime/obs",
)
C_HEADER_SUFFIXES = (".h", ".inc")


def raise_walk_error(error):
    raise error


def is_cmake_build_tree(path: Path) -> bool:
    return (
        path.name.startswith("build-")
        and not path.is_symlink()
        and not (path / "CMakeLists.txt").exists()
        and (path / "CMakeCache.txt").is_file()
        and (path / "CMakeFiles").is_dir()
    )


def bridge_cache_key(root: Path, *, target: str, toolchain: dict, build_options: dict) -> str:
    """Hash the bridge input paths, exact file contents and build configuration."""
    if not target.strip() or not isinstance(toolchain, dict) or not toolchain:
        raise ValueError("cache keys require a resolved target and a nonempty toolchain object")
    if not isinstance(build_options, dict):
        raise ValueError("build options must be a JSON object")

    bridge = root / BRIDGE_DIR
    if bridge.resolve() != root.resolve() / BRIDGE_DIR:
        raise ValueError(f"bridge directory must not be a symbolic link: {bridge}")

    files = {}
    abi_version = None
    for directory, dirs, names in os.walk(bridge, onerror=raise_walk_error):
        for name in dirs + names:
            path = Path(directory) / name
            if path.is_symlink():
                raise ValueError(f"symbolic link among bridge inputs: {path}")
        for name in names:
            path = Path(directory) / name
            if not path.is_file():
                raise ValueError(f"bridge input must be a regular file: {path}")
            relative = path.relative_to(root)
            content = path.read_bytes()
            files[relative.as_posix()] = hashlib.sha256(content).hexdigest()
            if relative == ABI_HEADER:
                versions = [
                    match[1] for line in content.splitlines()
                    if (match := ABI_DEFINE.fullmatch(line))
                ]
                if len(versions) != 1 or int(versions[0]) <= 0:
                    raise ValueError(f"expected one positive KEEL_LLVM_BRIDGE_ABI_VERSION in {relative}")
                abi_version = int(versions[0])
    if abi_version is None:
        raise ValueError(f"missing bridge ABI header: {ABI_HEADER}")

    relocator = root / HOTPATCH_RELOC_HEADER
    if relocator.exists() or relocator.is_symlink():
        if relocator.resolve() != root.resolve() / HOTPATCH_RELOC_HEADER or not relocator.is_file():
            raise ValueError(f"bridge input must be a regular file: {relocator}")
        files[HOTPATCH_RELOC_HEADER.as_posix()] = hashlib.sha256(relocator.read_bytes()).hexdigest()

    inputs = {
        "schema": "keel-llvm-bridge-cache-v1",
        "abi_version": abi_version,
        "target": target,
        "toolchain": toolchain,
        "build_options": build_options,
        "files": files,
    }
    encoded = json.dumps(inputs, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def cpp_loc_report(root: Path, *, limit: int | None = None, enforce: bool = False) -> dict:
    """Count physical lines in regular C++ sources, headers and include fragments."""
    if limit is not None and limit < 0:
        raise ValueError("limit must be non-negative")
    if enforce and limit is None:
        raise ValueError("--enforce requires --limit")
    if not root.is_dir():
        raise ValueError(f"source root is not a directory: {root}")

    loc = file_count = 0
    c_header_dirs = tuple(map(Path, C_HEADER_DIRECTORIES))
    for directory, dirs, names in os.walk(root, onerror=raise_walk_error):
        relative = Path(directory).relative_to(root)
        if relative == Path("."):
            dirs[:] = [name for name in dirs if not is_cmake_build_tree(root / name) and not any(
                fnmatchcase(name, pattern) for pattern in EXCLUDED_ROOT_DIRECTORIES
            )]
        c_headers = any(relative.is_relative_to(path) for path in c_header_dirs)
        for name in names:
            path = Path(directory) / name
            suffix = path.suffix if path.suffix == ".C" else path.suffix.lower()
            if suffix not in CPP_SUFFIXES or (c_headers and suffix in C_HEADER_SUFFIXES):
                continue
            if not stat.S_ISREG(path.lstat().st_mode):
                continue
            loc += len(path.read_bytes().splitlines())
            file_count += 1

    return {
        "cpp_loc": loc,
        "limit": limit,
        "enforced": enforce,
        "passed": True if (not enforce or limit is None) else loc <= limit,
        "remaining_file_count": file_count,
        "counted_suffixes": sorted(CPP_SUFFIXES),
        "line_counting": "physical lines, including blank and comment lines",
        "exclusions": {
            "root_directories": EXCLUDED_ROOT_DIRECTORIES,
            "c_header_directories": C_HEADER_DIRECTORIES,
            "c_header_suffixes": C_HEADER_SUFFIXES,
            "file_types": ["symbolic links", "non-regular files"],
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="repository source root")
    parser.add_argument("--enforce", action="store_true", help="fail if C++ LOC exceeds --limit")
    parser.add_argument("--limit", type=int, default=None, help="C++ LOC ceiling")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("report", help="print the C++ LOC report (default)")
    cache_key = commands.add_parser("cache-key", help="print the LLVM bridge cache key")
    cache_key.add_argument("--target", required=True, help="resolved target triple")
    cache_key.add_argument("--toolchain", required=True, help="toolchain identities as a JSON object")
    cache_key.add_argument("--build-options", required=True, help="effective build options as a JSON object")
    args = parser.parse_args(argv)

    try:
        if args.command == "cache-key":
            print(bridge_cache_key(
                args.root, target=args.target, toolchain=json.loads(args.toolchain),
                build_options=json.loads(args.build_options),
            ))
            return 0
        report = cpp_loc_report(args.root, limit=args.limit, enforce=args.enforce)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0 if report["passed"] else 1
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
