#!/usr/bin/env python3
"""Select the CI lane and cold-seed gate for a GitHub event."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


TOOLCHAIN_LOCKFILES = frozenset({"toolchain-sdk.lock.json", "toolchain-host-tools.lock.json"})
PLATFORM_WIRING_FILES = frozenset({
    *TOOLCHAIN_LOCKFILES,
    ".github/workflows/ci.yml",
    "CMakeLists.txt",
    "CMakePresets.json",
})
MACOS_EXTENSIONS = (".m", ".mm")
WINDOWS_EXTENSIONS = (".ps1", ".bat", ".cmd", ".def", ".rc")
NATIVE_SOURCE_SUFFIXES = (
    ".c", ".cc", ".cpp", ".cxx",
    ".h", ".hh", ".hpp", ".hxx", ".inc",
    ".m", ".mm",
    ".s", ".asm",
)
MACOS_MARKERS = ("macos", "darwin", "metal", "apple", "macho", "cocoa")
MERGE_GROUP_MACOS_ONLY_MARKERS = ("arm64", "aarch64", "dylib", "codesign")
WINDOWS_MARKERS = ("windows", "win32", "msvc", "mingw", "pe_coff", "d3d")
# Files rewritten or removed by the 0.5.0 and key-adapter staging modes
# in cmake/prepare_stage0_std.py (including the manifest default).
STAGE0_ADAPTER_INPUTS = frozenset({
    "compiler/llvm_ir_analysis_types.kova",
    "compiler/storage/map.kova",
    "compiler/storage/bytes.kova",
    "compiler/storage/storage.kova",
    "compiler/storage/vec.kova",
    "std/bytes/bytes.kova",
    "std/cmp/relations.kova",
    "std/collections/index_map.kova",
    "std/collections/key.kova",
    "std/collections/map.kova",
    "std/collections/relations.kova",
    "std/compress/lz4.kova",
    "std/fs/mem/mem.kova",
    "std/hash/relations.kova",
    "std/sync/locks.kova",
    "std/sys/workspace/workspace.kova",
    "std/task/task.kova",
})
HIGH_RISK_FILES = TOOLCHAIN_LOCKFILES | STAGE0_ADAPTER_INPUTS | frozenset({
    "compiler/target_abi.kova",
    "stage1/target_abi.kova",
    "scripts/ci_cache_helper.py",
    "scripts/check_rt_abi_parity.py",
    "CMakeLists.txt",
    "CMakePresets.json",
    ".github/workflows/ci.yml",
    "bootstrap.lock",
    "toolchain.lock",
})
HIGH_RISK_DIRECTORIES = ("bootstrap/", "compiler/", "cmake/", "scripts/bootstrap")
COLD_SEED_FILES = STAGE0_ADAPTER_INPUTS | frozenset({
    "compiler/target_abi.kova",
    "scripts/ci_cache_helper.py",
    "scripts/check_rt_abi_parity.py",
    "CMakeLists.txt",
    "CMakePresets.json",
    ".github/workflows/ci.yml",
    "bootstrap.lock",
    "toolchain.lock",
    *TOOLCHAIN_LOCKFILES,
})
COLD_SEED_DIRECTORIES = ("bootstrap/", "cmake/", "scripts/bootstrap")

LIGHTWEIGHT_FILES = frozenset({
    "README.md", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md",
    "tests/tooling/test_std_core_boundaries.py", "tests/tooling/test_stage1_boundaries.py",
})
MERGE_GROUP_MACOS_SKIP_ROOT_FILES = frozenset({
    "README.md", "CHANGELOG.md", "CONTRIBUTING.md", "SECURITY.md", "TRADEMARK.md",
})
MERGE_GROUP_MACOS_SKIP_DIRS = (
    "docs/", "tests/", "benchmarks/", "examples/", "editors/",
)
MACOS_GATED_BENCHMARK_FILES = frozenset({
    "benchmarks/benchmark_discipline.py",
    "benchmarks/test_benchmark_discipline.py",
})
MACOS_GATED_BENCHMARK_DIRS = (
    "benchmarks/b7_json_string_cow/",
    "benchmarks/b8_c10k_io/",
    "benchmarks/b11_wasm_runtime/",
    "benchmarks/b12_err_obs_overhead/",
)
PURE_KOVA_STD_SUFFIXES = (".kova", ".md")


class MissingBase(ValueError):
    """The event has no locally available base commit."""


def match_paths(paths):
    return sorted({
        path for path in paths
        if path in HIGH_RISK_FILES or path.startswith(HIGH_RISK_DIRECTORIES)
    })


def cold_seed_paths(paths):
    return sorted({
        path for path in paths
        if path in COLD_SEED_FILES or path.startswith(COLD_SEED_DIRECTORIES)
    })


def is_lightweight(path):
    directory, _, name = path.rpartition("/")
    return (
        path in LIGHTWEIGHT_FILES or path.startswith("docs/")
        or (path.startswith("contracts/") and path != "contracts/std_core_manifest.json")
        or (path.startswith("LICENSE") and "/" not in path)
        or (directory == "scripts" and name.startswith("audit_") and name.endswith(".py"))
    )


def platform_paths(paths):
    macos = False
    windows = False
    for path in paths:
        lowered = path.lower()
        shared = path in PLATFORM_WIRING_FILES
        macos = macos or shared or lowered.endswith(MACOS_EXTENSIONS) \
            or any(marker in lowered for marker in MACOS_MARKERS)
        windows = windows or shared or lowered.endswith(WINDOWS_EXTENSIONS) \
            or any(marker in lowered for marker in WINDOWS_MARKERS)
    return macos, windows


def is_merge_group_macos_skippable(path):
    if not path or "\\" in path or "\n" in path or "\r" in path or ".." in path.split("/"):
        return False
    lowered = path.lower()
    _, _, name = lowered.rpartition("/")
    if path in HIGH_RISK_FILES or path.startswith(HIGH_RISK_DIRECTORIES):
        return False
    macos, _ = platform_paths([path])
    if macos or any(marker in lowered for marker in MERGE_GROUP_MACOS_ONLY_MARKERS):
        return False
    if path in MACOS_GATED_BENCHMARK_FILES or path.startswith(MACOS_GATED_BENCHMARK_DIRS):
        return False
    if lowered.endswith(NATIVE_SOURCE_SUFFIXES):
        return False
    if name.startswith("cmakelists") or lowered.endswith(".cmake") or name == "cmakepresets.json":
        return False
    if path in MERGE_GROUP_MACOS_SKIP_ROOT_FILES or (path.startswith("LICENSE") and "/" not in path):
        return True
    if path.startswith(MERGE_GROUP_MACOS_SKIP_DIRS):
        return True
    if path.startswith("std/") and lowered.endswith(PURE_KOVA_STD_SUFFIXES):
        return True
    return False


def merge_group_skips_macos(paths, diff_available):
    return (
        diff_available
        and bool(paths)
        and all(is_merge_group_macos_skippable(path) for path in paths)
    )


def select_lane(event_name, paths, matched, diff_available):
    if event_name == "merge_group":
        return "targeted" if merge_group_skips_macos(paths, diff_available) else "full"
    if event_name != "pull_request":
        return "full"
    if diff_available and paths and all(is_lightweight(path) for path in paths):
        return "lightweight"
    return "fast_linux"


def git_paths(base, head):
    if not base or not base.strip("0"):
        raise MissingBase("the diff base is empty or all zeros")

    base_commit = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "--end-of-options", f"{base}^{{commit}}"],
        capture_output=True,
    )
    if base_commit.returncode == 1:
        raise MissingBase(f"the diff base {base!r} is unavailable")
    base_commit.check_returncode()

    head_commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{head}^{{commit}}"],
        stderr=subprocess.PIPE,
    )
    # Treat renames as deletions and additions so both paths are classified.
    changed = subprocess.check_output(
        ["git", "diff", "--no-ext-diff", "--no-relative", "--no-renames", "--name-only", "-z",
         base_commit.stdout.decode("ascii").strip(), head_commit.decode("ascii").strip(), "--"],
        stderr=subprocess.PIPE,
    )
    return os.fsdecode(changed).split("\0")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--paths-file", type=Path, help="read one repository path per line")
    source.add_argument("--git-diff", metavar="BASE..HEAD", help="compare two Git commits")
    parser.add_argument("paths", nargs="*", help="changed repository paths")
    parser.add_argument("--event-name", help="GitHub event name for CI lane routing")
    parser.add_argument("--fallback-escalate", action="store_true",
                        help="require cold-seed if the Git diff is unavailable")
    parser.add_argument("--github-output", type=Path, help="append GitHub Actions outputs")
    parser.add_argument("--json", action="store_true", help="print the decision as JSON")
    args = parser.parse_args(argv)
    if args.paths and (args.paths_file is not None or args.git_diff is not None):
        parser.error("choose exactly one path source")

    reason = None
    if args.git_diff is not None:
        base, separator, head = args.git_diff.partition("..")
        if not separator:
            parser.error("--git-diff requires BASE..HEAD")
        try:
            paths = git_paths(base, head)
        except MissingBase as exc:
            paths, reason = [], str(exc)
        except (OSError, subprocess.CalledProcessError) as exc:
            detail = (os.fsdecode(exc.stderr).strip()
                      if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else str(exc))
            reason = f"could not compare Git commits: {detail}"
            if args.event_name is None and not args.fallback_escalate:
                parser.exit(1, f"{reason}\n")
            paths = []
    elif args.paths_file is not None:
        try:
            paths = args.paths_file.read_text(encoding="utf-8", errors="surrogateescape").split("\n")
        except OSError as exc:
            if args.event_name is None:
                raise
            paths, reason = [], f"could not read changed paths: {exc}"
    else:
        paths = args.paths
        if args.event_name is not None and not paths:
            reason = "no changed path source was supplied"

    paths = [path for path in paths if path]
    matched = match_paths(paths)
    cold_matched = cold_seed_paths(paths)
    if args.event_name in {"push", "workflow_dispatch"}:
        cold_seed = True
    elif args.event_name == "merge_group":
        cold_seed = bool(cold_matched) or reason is not None
    elif args.event_name == "pull_request":
        cold_seed = False
    else:
        cold_seed = bool(matched) or (reason is not None and args.fallback_escalate)
    decision = {"cold_seed": cold_seed, "matched_paths": matched}
    if args.event_name is not None:
        lane = select_lane(args.event_name, paths, matched, reason is None)
        if args.event_name == "merge_group":
            macos = lane == "full"
            windows = True
        elif args.event_name == "pull_request":
            macos = windows = False
        else:
            macos = windows = True
        decision.update(
            lane=lane,
            run_linux=lane != "lightweight",
            run_macos=macos,
            run_windows=windows,
        )
    outputs = "".join(
        f"{key}={value if isinstance(value, str) else json.dumps(value)}\n"
        for key, value in decision.items()
    )
    if reason is not None:
        print(f"CI escalation fallback (cold_seed={str(cold_seed).lower()}): {reason}", file=sys.stderr)
    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as handle:
            handle.write(outputs)
    if args.json:
        print(json.dumps({**decision, "reason": reason}))
    else:
        print(outputs, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
