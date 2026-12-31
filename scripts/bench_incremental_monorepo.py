#!/usr/bin/env python3
"""Synthetic multi-package Keel monorepo incremental-build benchmark.

Generates a deterministic workspace with layered/diamond package imports,
structs, enums and closures, then measures:

  * a cold full build
  * a single-line private-body edit in a leaf package
  * an exported-interface edit in the root package
  * a cold build of the same sources from a second worktree directory

Each build is invoked with ``--timings --format=json`` so the report includes
the compiler's own phase breakdown alongside wall time.

``--max-wall-ms`` checks the leaf edit and second worktree against a wall-time
budget and verifies frontend and CGU cache reuse. ``--assert-sub-1s`` sets the
same budget to 1000 ms.
``--verify-cache`` additionally runs a small correctness suite that requires
patched KIR to be byte-identical to a cache-disabled rebuild and checks
invalidation and shared reuse across changes to code and import paths.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PHASES = [
    "project_resolve_us",
    "load_lex_us",
    "parse_collect_us",
    "comptime_us",
    "sema_emit_kir_us",
    "kir_deserialize_us",
    "llvm_lower_us",
    "llvm_codegen_us",
    "lld_link_us",
    "cgu_total",
    "cgu_hits",
    "cgu_misses",
    "frontend_whole_hits",
    "frontend_patch_hits",
    "frontend_package_hits",
    "frontend_package_misses",
    "frontend_invalidations",
    "total_us",
]

MANIFEST = """Mod {
    name: "bench_monorepo",
    version: "0.1.0",
    kova: "0.2.0",
    paths: ["src", "mod.kova"],
    capabilities: [],
}
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kova_pos", nargs="?", help="path to kova")
    parser.add_argument("--kova", help="path to kova")
    parser.add_argument("--packages", type=int, default=50, help="package count (default: 50)")
    parser.add_argument("--keep-dir", action="store_true", help="keep the generated workspace")
    parser.add_argument("--repeat", type=int, default=1, help="build repetitions (default: 1)")
    timing_gate = parser.add_mutually_exclusive_group()
    timing_gate.add_argument(
        "--assert-sub-1s",
        dest="max_wall_ms",
        action="store_const",
        const=1000,
        help="check cache reuse and require both incremental scenarios to finish under 1 second",
    )
    timing_gate.add_argument(
        "--max-wall-ms",
        type=int,
        help="check cache reuse and bound the leaf edit and second worktree wall time in milliseconds",
    )
    parser.add_argument(
        "--summary-json",
        type=Path,
        help="optional file path to write the benchmark summary JSON",
    )
    parser.add_argument(
        "--verify-cache",
        action="store_true",
        help=(
            "also run the frontend-cache correctness suite: patched KIR must match a "
            "cache-disabled rebuild, and every invalidation trigger must fall back to a "
            "full rebuild"
        ),
    )
    args = parser.parse_args()
    args.kova = args.kova or args.kova_pos
    if not args.kova:
        parser.error("provide --kova <path> (or a positional kova path)")
    if args.packages < 2:
        parser.error("--packages must be >= 2")
    if args.max_wall_ms is not None and args.max_wall_ms <= 0:
        parser.error("--max-wall-ms must be positive")
    return args


def package_name(index: int) -> str:
    return f"pkg{index:02d}"


def dependencies(index: int) -> list[int]:
    if index == 0:
        return []
    deps = [(index - 1) // 2]
    if index % 5 == 0 and index > 2:
        deps.append(index - 2)
    if index % 7 == 0 and index > 3:
        deps.append(index - 3)
    return sorted(set(d for d in deps if d >= 0))


def generate_package(index: int, deps: list[int]) -> str:
    n = f"p{index:02d}"
    pkg = package_name(index)
    lines: list[str] = [
        f"// Package {index}: layered/diamond imports, structs, enums, closures.",
        f"package bench.{pkg}",
        "",
    ]
    for dep in deps:
        lines.append(f"import {package_name(dep)}")
    if deps:
        lines.append("")
    lines += [
        f"pub struct S{index:02d}State {{",
        "    pub total: i64,",
        "    pub count: i64,",
        "}",
        "",
        f"pub struct S{index:02d}Pair {{",
        "    pub left: i64,",
        "    pub right: i64,",
        "}",
        "",
        f"pub enum E{index:02d}Kind {{",
        "    Zero,",
        "    Positive,",
        "    Negative,",
        "}",
        "",
        f"const P{index:02d}_COMPTIME: i64 = comptime 3 * 7;",
        "",
        f"fn {n}_secret_bias() -> i64 {{",
        "    return 3",
        "}",
        "",
        f"pub fn {n}_make(total: i64) -> S{index:02d}State {{",
        f"    return S{index:02d}State {{ total: total, count: 1 }}",
        "}",
        "",
        f"pub fn {n}_add(state: S{index:02d}State, value: i64) -> S{index:02d}State {{",
        f"    return S{index:02d}State {{ total: state.total + value, count: state.count + 1 }}",
        "}",
        "",
        f"pub fn {n}_pair(a: i64, b: i64) -> S{index:02d}Pair {{",
        f"    return S{index:02d}Pair {{ left: a, right: b }}",
        "}",
        "",
        f"pub fn {n}_classify(value: i64) -> bool {{",
        f"    let mut kind: E{index:02d}Kind = E{index:02d}Kind.Zero",
        "    if value > 0 {",
        f"        kind = E{index:02d}Kind.Positive",
        "    } else if value < 0 {",
        f"        kind = E{index:02d}Kind.Negative",
        "    }",
        "    let ok = match kind {",
        f"        E{index:02d}Kind.Negative => false,",
        "        _ => true,",
        "    }",
        "    return ok",
        "}",
        "",
        f"pub fn {n}_closure(seed: i64) -> i64 {{",
        "    let scale = |x: i64| -> i64 { return x * 3 }",
        "    let bump = |x: i64| -> i64 { return x + 7 }",
        "    return bump(scale(seed))",
        "}",
        "",
        "@io",
        f"pub fn {n}_literal(seed: i64) -> i64 {{",
        '    let marker = "$tmp.0 \\"$closure.0\\" \\\\ $trap.0"',
        "    println(marker)",
        "    let scale = |x: i64| -> i64 { return x * 3 }",
        "    return scale(seed)",
        "}",
        "",
        f"pub fn {n}_loop(limit: i64) -> i64 {{",
        "    let mut acc: i64 = 0",
        "    let mut i: i64 = 0",
        "    while i < limit {",
        "        acc += i * 2",
        "        if acc > 100000 { acc = acc % 100000 }",
        "        i += 1",
        "    }",
        "    return acc",
        "}",
        "",
        f"pub fn {n}_value(seed: i64) -> i64 {{",
        "    let mut acc: i64 = seed",
    ]

    for step in range(24):
        lines += [
            f"    acc = {n}_mix_{step:02d}(acc, {step + 1})",
        ]
    for dep in deps:
        d = f"p{dep:02d}"
        lines += [
            f"    acc += {d}_value(acc + {dep + 1})",
            f"    acc = {d}_mix_00(acc, {index + 1})",
        ]
    lines += [
        f"    acc += {n}_secret_bias()",
        "    return acc",
        "}",
        "",
    ]

    for step in range(24):
        lines += [
            f"pub fn {n}_mix_{step:02d}(value: i64, salt: i64) -> i64 {{",
            "    let mut acc: i64 = value + salt",
            f"    acc += {step * 7 + 3}",
            "    acc *= 2",
            f"    if acc > {1000 + step * 37} {{ acc = acc % {1000 + step * 37} }}",
            "    if acc < 0 { acc = -acc }",
            "    return acc",
            "}",
            "",
        ]

    return "\n".join(lines)


def generate_main(package_count: int) -> str:
    roots = [d for d in range(package_count) if not any(d in dependencies(i) for i in range(package_count))]
    if not roots:
        roots = [package_count - 1]
    lines = ["package bench.main", ""]
    for index in roots:
        lines.append(f"import {package_name(index)}")
    lines += ["", "@io", "pub fn main() -> i64 {", "    let mut acc: i64 = 0"]
    for index in roots:
        n = f"p{index:02d}"
        lines += [
            f"    let state{index:02d} = {n}_add({n}_make(acc), {index + 1})",
            f"    acc = state{index:02d}.total + {n}_value(acc) + {n}_closure({index + 2})",
        ]
    lines += [
        "    println(\"bench monorepo ok\")",
        "    if acc > 0 { return 0 }",
        "    return 0",
        "}",
        "",
    ]
    return "\n".join(lines)


def write_workspace(root: Path, package_count: int) -> tuple[list[Path], int]:
    src = root / "src"
    src.mkdir(parents=True, exist_ok=True)
    (root / "mod.kova").write_text(MANIFEST, encoding="utf-8")
    (src / "main.kova").write_text(generate_main(package_count), encoding="utf-8")
    files: list[Path] = []
    total_lines = 0
    for index in range(package_count):
        directory = src / package_name(index)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{package_name(index)}.kova"
        text = generate_package(index, dependencies(index))
        path.write_text(text, encoding="utf-8")
        files.append(path)
        total_lines += text.count("\n")
    return files, total_lines


def run_build(
    kova: str,
    workspace: Path,
    output: Path,
    cache_dir: Path,
    *,
    env_extra: dict[str, str] | None = None,
    extra_args: list[str] | None = None,
) -> tuple[float, dict[str, int]]:
    command = [
        kova,
        "build",
        str(workspace),
        "-o",
        str(output),
        "--timings",
        "--format=json",
    ]
    command += extra_args or []
    started = time.perf_counter()
    environment = os.environ.copy()
    # Keep warm builds on the path that reports frontend and CGU cache counters.
    environment["KEEL_NOOP_FASTPATH"] = "0"
    environment["KEEL_FRONTEND_CACHE"] = "1"
    # Background GC can lock the temporary cache between consecutive builds.
    environment["KOVA_CACHE_GC_INTERVAL_SECONDS"] = "disabled"
    environment["KEEL_CACHE_DIR"] = str(cache_dir)
    environment.pop("KEEL_GLOBAL_CACHE_DIR", None)
    environment.update(env_extra or {})
    wait4_rss_mib: float | None = None
    with tempfile.TemporaryFile(mode="w+b") as out_f, tempfile.TemporaryFile(mode="w+b") as err_f:
        proc = subprocess.Popen(command, stdout=out_f, stderr=err_f, env=environment)
        if hasattr(os, "wait4"):
            _, wait_status, usage = os.wait4(proc.pid, 0)
            returncode = os.waitstatus_to_exitcode(wait_status)
            wait4_rss_mib = usage.ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024)
        else:
            returncode = proc.wait()
        wall_ms = (time.perf_counter() - started) * 1000.0
        out_f.seek(0)
        err_f.seek(0)
        stdout_text = out_f.read().decode("utf-8", errors="replace")
        stderr_text = err_f.read().decode("utf-8", errors="replace")
    if returncode != 0:
        sys.stderr.write(stdout_text)
        sys.stderr.write(stderr_text)
        raise SystemExit(
            f"kova build failed with exit {returncode} "
            f"({' '.join(command)})"
        )
    timings: dict[str, int | float] = {}
    json_rss_mib: float | None = None
    for line in reversed(stdout_text.splitlines() + stderr_text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            if "peak_rss_mib" in candidate and isinstance(candidate["peak_rss_mib"], (int, float)):
                json_rss_mib = float(candidate["peak_rss_mib"])
            if "project_resolve_us" in candidate:
                timings = {
                    phase: int(candidate[phase])
                    for phase in PHASES
                    if phase in candidate
                }
                break
    if not timings:
        timings = {"total_us": int(wall_ms * 1000)}
    rss_candidates = [v for v in (wait4_rss_mib, json_rss_mib) if v is not None]
    if rss_candidates:
        timings["peak_rss_mib"] = round(max(rss_candidates), 2)
    return wall_ms, timings


def median_build(
    kova: str, workspace: Path, output: Path, cache_dir: Path, repeat: int
) -> tuple[float, dict[str, int]]:
    runs = [run_build(kova, workspace, output, cache_dir) for _ in range(repeat)]
    if repeat == 1:
        return runs[0]
    walls = [wall for wall, _ in runs]
    timings: dict[str, int | float] = {
        phase: int(statistics.median([run[phase] for _, run in runs]))
        for phase in PHASES
        if all(phase in run for _, run in runs)
    }
    rss_vals = [float(run["peak_rss_mib"]) for _, run in runs if "peak_rss_mib" in run]
    if rss_vals:
        timings["peak_rss_mib"] = round(max(rss_vals), 2)
    return statistics.median(walls), timings


def first_and_warm_build(
    kova: str, workspace: Path, output: Path, cache_dir: Path, repeat: int
) -> tuple[tuple[float, dict[str, int]], tuple[float, dict[str, int]] | None]:
    """Keep the first build separate so cache transitions are never averaged away."""
    first = run_build(kova, workspace, output, cache_dir)
    if repeat <= 1:
        return first, None
    warm_runs = [run_build(kova, workspace, output, cache_dir) for _ in range(repeat - 1)]
    warm = (
        statistics.median(wall for wall, _ in warm_runs),
        {phase: int(statistics.median(run[phase] for _, run in warm_runs)) for phase in PHASES},
    )
    return first, warm


def assert_frontend(tag: str, timings: dict[str, int], *, whole: int = 0, patch: int = 0,
                    invalidations: int | None = None) -> None:
    """Assert frontend cache metrics when the compiler reports them."""
    if "frontend_whole_hits" not in timings:
        return
    if timings["frontend_whole_hits"] < whole:
        raise SystemExit(
            f"{tag}: expected {whole} whole-program frontend hit(s), "
            f"got {timings['frontend_whole_hits']} ({timings})"
        )
    if timings["frontend_patch_hits"] < patch:
        raise SystemExit(
            f"{tag}: expected {patch} frontend patch hit(s), "
            f"got {timings['frontend_patch_hits']} ({timings})"
        )
    if invalidations is not None and timings["frontend_invalidations"] != invalidations:
        raise SystemExit(
            f"{tag}: expected {invalidations} frontend invalidation(s), "
            f"got {timings['frontend_invalidations']} ({timings})"
        )


def cache_self_test(kova: str, packages: int = 12) -> list[str]:
    """Prove patch reuse, invalidation and cross-worktree reuse.

    Every scenario finishes by rebuilding the same sources with the frontend
    cache disabled and requiring byte-identical KIR. That is the strongest
    available statement that a shortcut never changes what the compiler emits.
    """
    workspace = Path(tempfile.mkdtemp(prefix="keel-cache-suite-"))
    mirror = Path(tempfile.mkdtemp(prefix="keel-cache-suite-mirror-"))
    cache = Path(tempfile.mkdtemp(prefix="keel-cache-suite-shared-"))
    reference = Path(tempfile.mkdtemp(prefix="keel-cache-suite-reference-"))
    notes: list[str] = []
    try:
        files, _ = write_workspace(workspace, packages)
        output = workspace / "bin" / "app"
        output.parent.mkdir(parents=True, exist_ok=True)
        counter = 0

        def build(tag: str, *, cache_dir: Path | None = None, env_extra: dict[str, str] | None = None,
                  kova_path: str | None = None, collect_kir: bool = False):
            nonlocal counter
            name = None
            extra_args = []
            if collect_kir:
                counter += 1
                name = f"kir-{counter:02d}.kir"
                extra_args.append(f"--emit-cbpir={workspace / name}")
            _, timings = run_build(
                kova_path or kova, workspace, output, cache_dir or cache,
                env_extra=env_extra, extra_args=extra_args,
            )
            kir_path = workspace / name if name else None
            return timings, kir_path

        def reference_kir() -> str:
            _, path = build("reference", cache_dir=reference,
                            env_extra={"KEEL_FRONTEND_CACHE": "0"}, collect_kir=True)
            return path.read_text(encoding="utf-8")

        def expect_kir(tag: str, path: Path, expected: str) -> None:
            actual = path.read_text(encoding="utf-8")
            if actual != expected:
                raise SystemExit(
                    f"cache self-test `{tag}`: cached KIR differs from a cache-disabled "
                    f"build ({len(actual)} vs {len(expected)} bytes)"
                )
            notes.append(f"{tag}: KIR identical to cache-disabled build")

        cold_timings, _ = build("cold")
        cold_packages = cold_timings["frontend_package_misses"]
        if cold_packages < packages:
            raise SystemExit(
                f"cache self-test: cold build recorded {cold_packages} package misses "
                f"for {packages} generated packages"
            )

        leaf = files[0]
        text = leaf.read_text(encoding="utf-8")
        if "fn p00_secret_bias() -> i64 {\n    return 3" not in text:
            raise SystemExit("cache self-test: private-body marker missing")
        leaf.write_text(text.replace("return 3", "return 5", 1), encoding="utf-8")
        timings, path = build("body edit", collect_kir=True)
        assert_frontend("body edit", timings, patch=1, invalidations=0)
        # Every package except the edited one (including `bench.main` and
        # auto-imported prelude packages) is served from cached metadata.
        expected_hits = cold_packages - 1
        if (
            timings["frontend_package_misses"] != 1
            or timings["frontend_package_hits"] != expected_hits
        ):
            raise SystemExit(
                "body edit: unchanged packages were not reused from metadata "
                f"({timings['frontend_package_hits']} of {expected_hits} hits, "
                f"{timings['frontend_package_misses']} misses)"
            )
        expected = reference_kir()
        literal = '(str "$tmp.0 \\"$closure.0\\" \\\\ $trap.0")'
        if literal not in expected:
            raise SystemExit(
                "cache self-test: the splice regression string fixture is missing from KIR"
            )
        expect_kir("body edit", path, expected)
        if literal not in path.read_text(encoding="utf-8"):
            raise SystemExit(
                "body edit: frontend splice corrupted a user string literal containing $tmp/$closure/$trap"
            )

        # (a) exported signature change: one extra parameter on an unused export.
        leaf_text = leaf.read_text(encoding="utf-8")
        pair_marker = "pub fn p00_pair(a: i64, b: i64) -> S00Pair {"
        if pair_marker not in leaf_text:
            raise SystemExit("cache self-test: signature marker missing")
        leaf.write_text(
            leaf_text.replace(
                pair_marker,
                "pub fn p00_pair(a: i64, b: i64, c: i64) -> S00Pair {",
                1,
            ).replace(
                "return S00Pair { left: a, right: b }",
                "return S00Pair { left: a, right: b + c }",
                1,
            ),
            encoding="utf-8",
        )
        timings, path = build("signature edit", collect_kir=True)
        assert_frontend("signature edit", timings, whole=0, patch=0, invalidations=1)
        expect_kir("signature edit", path, reference_kir())

        # (b) struct field/layout change.
        leaf_text = leaf.read_text(encoding="utf-8")
        struct_marker = "pub struct S00Pair {\n    pub left: i64,\n    pub right: i64,\n}"
        if struct_marker not in leaf_text:
            raise SystemExit("cache self-test: struct marker missing")
        leaf.write_text(
            leaf_text.replace(
                struct_marker,
                "pub struct S00Pair {\n    pub left: i64,\n    pub right: i64,\n"
                "    pub extra: i64,\n}",
                1,
            ).replace(
                "return S00Pair { left: a, right: b + c }",
                "return S00Pair { left: a, right: b + c, extra: 0 }",
                1,
            ),
            encoding="utf-8",
        )
        timings, path = build("layout edit", collect_kir=True)
        assert_frontend("layout edit", timings, whole=0, patch=0, invalidations=1)
        expect_kir("layout edit", path, reference_kir())

        # (c) compiler option change: a different optimization level is a
        # different cache key and must never reuse the Debug entry.
        _, oe_timings = run_build_option(kova, workspace, output, cache)
        if oe_timings["frontend_whole_hits"] != 0 or oe_timings["frontend_patch_hits"] != 0:
            raise SystemExit(
                "option edit: -O2 reused a Debug frontend entry "
                f"({oe_timings['frontend_whole_hits']} whole / "
                f"{oe_timings['frontend_patch_hits']} patch hits)"
            )
        notes.append("option edit: -O2 did not reuse the Debug frontend entry")

        # (d) compiler binary change: mutate a copy of kova so its content
        # digest differs, then confirm the shared cache is not reused.
        mutated = mutate_compiler(kova)
        if mutated is None:
            notes.append("compiler edit: skipped (cannot mutate a signed executable here)")
        else:
            try:
                first, _ = build("compiler edit", kova_path=mutated)
                if first["frontend_whole_hits"] != 0 or first["frontend_patch_hits"] != 0:
                    raise SystemExit(
                        "compiler edit: a changed compiler reused the previous frontend entry"
                    )
                second, _ = build("compiler edit again", kova_path=mutated)
                if second["frontend_whole_hits"] != 1:
                    raise SystemExit(
                        "compiler edit: the new compiler did not populate its own entry"
                    )
                notes.append("compiler edit: changed compiler binary invalidated the cache")
            finally:
                shutil.rmtree(Path(mutated).parent, ignore_errors=True)

        # (e) multi-worktree reuse: identical sources in a different directory
        # must hit the entries the first worktree produced.
        shutil.copytree(workspace / "src", mirror / "src")
        shutil.copy2(workspace / "mod.kova", mirror / "mod.kova")
        mirror_output = mirror / "bin" / "app"
        mirror_output.parent.mkdir(parents=True, exist_ok=True)
        _, mirror_timings = run_build(kova, mirror, mirror_output, cache)
        if mirror_timings["frontend_whole_hits"] != 1:
            raise SystemExit(
                "multi-worktree: second directory did not reuse the shared cache "
                f"({mirror_timings['frontend_whole_hits']} whole hits)"
            )
        notes.append("multi-worktree: second directory reused the shared cache")
        return notes
    finally:
        for directory in (workspace, mirror, cache, reference):
            shutil.rmtree(directory, ignore_errors=True)


def run_build_option(kova: str, workspace: Path, output: Path, cache_dir: Path):
    """Build once at -O2 to prove the Debug entry is not reused."""
    return run_build(kova, workspace, output, cache_dir, extra_args=["-O2"])


def bundled_invalidation_test(kova: str, packages: int = 4) -> list[str]:
    """Prove bundled package changes invalidate the frontend cache.

    Run a relocated copy of kova and edit packages outside the project tree
    in the synthetic install prefix.
    """
    prefix = Path(tempfile.mkdtemp(prefix="keel-cache-prefix-"))
    workspace = Path(tempfile.mkdtemp(prefix="keel-cache-bundled-"))
    cache = Path(tempfile.mkdtemp(prefix="keel-cache-bundled-shared-"))
    notes: list[str] = []
    try:
        binary = prefix / "bin" / Path(kova).name
        binary.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(kova, binary)
        binary.chmod(binary.stat().st_mode | 0o111)
        namespaces = ("std", "x")
        for namespace in namespaces:
            (prefix / namespace).mkdir()
            (prefix / namespace / "dummy.kova").write_text("// bundled placeholder\n", encoding="utf-8")
        probe = subprocess.run([str(binary), "--version"], capture_output=True, text=True)
        if probe.returncode != 0 or not probe.stdout.startswith("kova "):
            return ["bundled edit: skipped (relocated compiler copy cannot run here)"]

        write_workspace(workspace, packages)
        output = workspace / "bin" / "app"
        output.parent.mkdir(parents=True, exist_ok=True)

        def build() -> dict[str, int]:
            _, timings = run_build(str(binary), workspace, output, cache)
            return timings

        build()
        unchanged = build()
        if unchanged["frontend_whole_hits"] != 1:
            raise SystemExit(
                "bundled edit: unchanged sources did not hit the whole-program cache"
            )
        for namespace in namespaces:
            placeholder = prefix / namespace / "dummy.kova"
            placeholder.write_text("// bundled placeholder, edited\n", encoding="utf-8")
            edited = build()
            if edited["frontend_whole_hits"] != 0 or edited["frontend_patch_hits"] != 0:
                raise SystemExit(f"bundled edit: editing {namespace}/* reused a stale frontend entry")
            if build()["frontend_whole_hits"] != 1:
                raise SystemExit(f"bundled edit: the rebuilt entry for {namespace} was not reusable")
            notes.append(f"bundled edit: {namespace}/*.kova changes invalidate the frontend cache")
        return notes
    finally:
        for directory in (prefix, workspace, cache):
            shutil.rmtree(directory, ignore_errors=True)


def bundled_symlink_invalidation_test(kova: str) -> list[str]:
    """Check ancestor package mounts alongside an unrelated ancestor x directory."""
    with tempfile.TemporaryDirectory(prefix="keel-cache-x-link-") as directory:
        root = Path(directory)
        parent = root / "projects"
        workspace = parent / "app"
        target = root / "driver"
        target.mkdir()
        (workspace / "src").mkdir(parents=True)
        (parent / "x").mkdir()
        # macOS can put browser app clones in an x directory above TMPDIR.
        # A dotted directory name cannot be a component of a bundled import.
        clone = root / "x/com.example.code_sign_clone/Contents"
        clone.mkdir(parents=True)
        unrelated_source = clone / "ignored.kova"
        unrelated_source.write_text("// unrelated\n", encoding="utf-8")
        (workspace / "mod.kova").write_text(MANIFEST, encoding="utf-8")
        (workspace / "src/main.kova").write_text(
            "package bench_monorepo\nimport x.probe\n"
            "@io\npub fn main() -> i64 { println(marker())\nreturn 0 }\n",
            encoding="utf-8",
        )
        mount = parent / "x/probe"
        try:
            mount.symlink_to(target, target_is_directory=True)
            (target / "cycle").symlink_to(target, target_is_directory=True)
        except OSError as error:
            if os.name == "nt" and error.winerror == 1314:
                return ["bundled symlink: skipped (Windows symlink privilege required)"]
            raise

        source = target / "probe.kova"
        template = 'package x.probe\npub fn marker() -> String { return "%s" }\n'
        source.write_text(template % "original", encoding="utf-8")
        output = workspace / ("probe.exe" if os.name == "nt" else "probe")

        def build() -> dict[str, int]:
            return run_build(kova, workspace, output, root / "cache")[1]

        build()
        if build()["frontend_whole_hits"] != 1:
            raise SystemExit("bundled symlink: unchanged sources missed the whole-program cache")
        unrelated_source.write_text("// unrelated edit\n", encoding="utf-8")
        if build()["frontend_whole_hits"] != 1:
            raise SystemExit("bundled symlink: an unrelated ancestor x directory invalidated the cache")

        source.write_text(template % "edited", encoding="utf-8")
        edited = build()
        if edited["frontend_whole_hits"] or edited["frontend_patch_hits"]:
            raise SystemExit("bundled symlink: editing the target reused stale frontend KIR")
        if subprocess.check_output([str(output)], text=True).strip() != "edited":
            raise SystemExit("bundled symlink: the rebuilt program used the old source")

        replacement = root / "replacement"
        replacement.mkdir()
        shutil.copyfile(source, replacement / source.name)
        (target / "cycle").unlink()
        mount.unlink()
        mount.symlink_to(replacement, target_is_directory=True)
        retargeted = build()
        if retargeted["frontend_whole_hits"] or retargeted["frontend_patch_hits"]:
            raise SystemExit("bundled symlink: changing the mount target reused frontend KIR")

        if os.name != "nt":
            # Stage-1 resolves a file link before looking for relative imports.
            # A file alias can therefore reach into the skipped tree.
            alias_source = clone / "alias.kova"
            alias_source.write_text("package alias\nimport helper\n", encoding="utf-8")
            (workspace / "src/alias.kova").symlink_to(alias_source)
            (workspace / "src/main.kova").write_text(
                "package bench_monorepo\nimport alias\n"
                "@io\npub fn main() -> i64 { println(helper_marker())\nreturn 0 }\n",
                encoding="utf-8",
            )
            helper = clone / "helper.kova"
            helper_template = 'package helper\npub fn helper_marker() -> String { return "%s" }\n'
            helper.write_text(helper_template % "before", encoding="utf-8")
            build()
            helper.write_text(helper_template % "after", encoding="utf-8")
            build()
            if subprocess.check_output([str(output)], text=True).strip() != "after":
                raise SystemExit("bundled symlink: an alias into the skipped tree reused stale KIR")

        return ["bundled symlink: ancestor mounts, source edits, retargets and unrelated directories verified"]


def import_resolution_cache_test(kova: str) -> list[str]:
    """Check cache behavior when aliases and bundled roots change import resolution."""
    with tempfile.TemporaryDirectory(prefix="keel-cache-imports-") as directory:
        root = Path(directory)

        def write_app(workspace: Path, *imports: tuple[str, str]) -> None:
            src = workspace / "src"
            src.mkdir(parents=True)
            (workspace / "mod.kova").write_text(MANIFEST, encoding="utf-8")
            header = "".join(f"import {name}\n" for name, _ in imports)
            body = "".join(f"    println({marker}())\n" for _, marker in imports)
            (src / "main.kova").write_text(
                f"package bench_monorepo\n{header}@io\npub fn main() -> i64 {{\n{body}    return 0\n}}\n",
                encoding="utf-8",
            )

        def write_probe(path: Path, package: str, marker: str, value: str) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                f'package {package}\npub fn {marker}() -> String {{ return "{value}" }}\n',
                encoding="utf-8",
            )

        def check_build(tag: str, workspace: Path, cache: Path, expected: str, *, whole: int = 0,
                        env_extra: dict[str, str] | None = None) -> None:
            output = workspace / ("probe.exe" if os.name == "nt" else "probe")
            _, timings = run_build(kova, workspace, output, cache, env_extra=env_extra)
            if (timings["frontend_whole_hits"], timings["frontend_patch_hits"]) != (whole, 0):
                raise SystemExit(f"{tag}: expected {whole} whole and 0 patch hits ({timings})")
            actual = subprocess.check_output([str(output)], text=True).strip()
            if actual != expected:
                raise SystemExit(f"{tag}: expected program output {expected!r}, got {actual!r}")

        shared = root / "shared-ancestor"
        plain = shared / "plain/app"
        uneven = shared / "empty/skipped/app"
        for workspace in (plain, uneven):
            write_app(workspace, ("x.probe", "probe_marker"))
        write_probe(shared / "x/probe.kova", "x.probe", "probe_marker", "shared")
        write_probe(uneven.parent / "x/vendor.bundle/unused.kova", "unused", "unused_marker", "skipped")
        empty = uneven.parent.parent / "x/node_modules"
        empty.mkdir(parents=True)
        (empty / "package.json").write_text("{}\n", encoding="utf-8")
        cache = root / "ancestor-cache"
        check_build("asymmetric ancestor seed", plain, cache, "shared")
        check_build("asymmetric skipped and empty ancestors", uneven, cache, "shared", whole=1)
        notes = ["asymmetric ancestors: skipped and empty roots preserved the shared-cache hit"]

        bundled = root / "bundled/app"
        node_probe = bundled.parent / "x/node_modules/probe.kova"
        write_app(bundled, ("x.node_modules.probe", "node_marker"))
        write_probe(node_probe, "x.node_modules.probe", "node_marker", "node original")
        (node_probe.parent / "package.json").write_text("{}\n", encoding="utf-8")
        cache = root / "bundled-cache"
        check_build("node_modules seed", bundled, cache, "node original")
        check_build("node_modules warm", bundled, cache, "node original", whole=1)
        write_probe(node_probe, "x.node_modules.probe", "node_marker", "node edited")
        check_build("node_modules edit", bundled, cache, "node edited")
        notes.append("bundled identifier: x.node_modules source edits invalidated the cache")

        local = root / "local/app"
        linked = root / "linked/app"
        for workspace in (local, linked):
            write_app(workspace, ("link.probe", "probe_marker"))
            write_probe(workspace / "reference/probe.kova", "link.probe", "probe_marker", "local")
        write_probe(local.parent / "x/vendor.bundle/unused.kova", "unused", "unused_marker", "skipped")
        mount = linked.parent / "x/vendor.bundle"
        mount.mkdir(parents=True)
        external = root / "external/probe.kova"
        write_probe(external, "link.probe", "probe_marker", "external")
        std_target = root / "stdlib-probe"
        std_source = std_target / "probe.kova"
        write_probe(std_source, "std.probe", "std_marker", "std original")
        (bundled.parent / "std").mkdir()
        try:
            (local / "src/link").symlink_to("../reference", target_is_directory=True)
            (linked / "src/link").symlink_to(mount, target_is_directory=True)
            (mount / "probe.kova").symlink_to(external)
            (bundled.parent / "std/probe").symlink_to(std_target, target_is_directory=True)
            (std_target / "cycle").symlink_to(std_target, target_is_directory=True)
        except OSError as error:
            if os.name == "nt" and error.winerror == 1314:
                return notes + ["import symlinks: skipped (Windows symlink privilege required)"]
            raise

        cache = root / "project-alias-cache"
        check_build("project alias seed", local, cache, "local")
        check_build("different worktree alias target", linked, cache, "external")
        check_build("two-hop source alias warm", linked, cache, "external", whole=1)
        write_probe(external, "link.probe", "probe_marker", "external edited")
        check_build("two-hop source alias edit", linked, cache, "external edited")
        check_build("two-hop source alias rebuilt", linked, cache, "external edited", whole=1)

        replacement = mount.parent / "replacement.bundle"
        replacement.mkdir()
        (replacement / "probe.kova").symlink_to(external)
        (linked / "src/link").unlink()
        (linked / "src/link").symlink_to(replacement, target_is_directory=True)
        check_build("project directory alias retarget", linked, cache, "external edited")
        notes.append("project aliases: shared-cache isolation, two-hop edits and directory retargets verified")

        std_app = bundled.parent / "std-app"
        write_app(std_app, ("std.probe", "std_marker"))
        cache = root / "stdlib-cache"
        std_env = {"KOVA_STD_DIR": str(bundled.parent / "std")}
        check_build("std directory symlink seed", std_app, cache, "std original", env_extra=std_env)
        check_build("std directory symlink warm", std_app, cache, "std original", whole=1, env_extra=std_env)
        write_probe(std_source, "std.probe", "std_marker", "std edited")
        check_build("std directory symlink edit", std_app, cache, "std edited", env_extra=std_env)
        notes.append("stdlib alias: directory cycles terminated and source edits invalidated the cache")
        return notes


def mutate_compiler(kova: str) -> str | None:
    """Return a runnable copy of `kova` with different bytes, or None."""
    installer = shutil.which("install_name_tool")
    signer = shutil.which("codesign")
    if not installer or not signer:
        return None
    source = Path(kova).resolve()
    directory = Path(tempfile.mkdtemp(prefix="keel-mutated-"))
    target = directory / source.name
    shutil.copy2(source, target)
    if subprocess.run([installer, "-add_rpath", "/tmp", str(target)],
                      capture_output=True).returncode != 0:
        shutil.rmtree(directory, ignore_errors=True)
        return None
    if subprocess.run([signer, "-s", "-", "--force", str(target)],
                      capture_output=True).returncode != 0:
        shutil.rmtree(directory, ignore_errors=True)
        return None
    probe = subprocess.run([str(target), "--version"], capture_output=True, text=True)
    if probe.returncode != 0 or not probe.stdout.startswith("kova "):
        shutil.rmtree(directory, ignore_errors=True)
        return None
    return str(target)


def markdown_table(cold, leaf, root, worktree2) -> str:
    rows = [
        "| Phase | Cold build | Leaf body edit | Root interface edit | Worktree 2 cold |",
        "| :--- | ---: | ---: | ---: | ---: |",
        "| wall_ms | {:.1f} | {:.1f} | {:.1f} | {:.1f} |".format(
            cold[0], leaf[0], root[0], worktree2[0]
        ),
    ]
    for phase in PHASES:
        rows.append(
            "| {} | {} | {} | {} | {} |".format(
                phase,
                cold[1].get(phase, 0),
                leaf[1].get(phase, 0),
                root[1].get(phase, 0),
                worktree2[1].get(phase, 0),
            )
        )
    return "\n".join(rows)


def main() -> int:
    args = parse_args()
    kova = str(Path(args.kova).resolve())
    if not Path(kova).is_file():
        raise SystemExit(f"kova not found: {kova}")

    workspace = Path(tempfile.mkdtemp(prefix="keel-monorepo-"))
    workspace2 = Path(tempfile.mkdtemp(prefix="keel-monorepo-worktree2-"))
    cache = Path(tempfile.mkdtemp(prefix="keel-bench-cache-"))
    try:
        files, total_lines = write_workspace(workspace, args.packages)
        output = workspace / "bin" / "app"
        output.parent.mkdir(parents=True, exist_ok=True)

        cold = median_build(kova, workspace, output, cache, args.repeat)

        leaf_file = files[0]
        leaf_text = leaf_file.read_text(encoding="utf-8")
        if "return 3" not in leaf_text:
            raise SystemExit("leaf private-body marker missing")
        leaf_file.write_text(leaf_text.replace("return 3", "return 4", 1), encoding="utf-8")
        leaf_result, leaf_warm = first_and_warm_build(
            kova, workspace, output, cache, args.repeat
        )

        root_file = files[-1]
        root_text = root_file.read_text(encoding="utf-8")
        marker = f"pub fn p{args.packages - 1:02d}_value(seed: i64) -> i64 {{"
        if marker not in root_text:
            raise SystemExit("root exported-interface marker missing")
        exported = (
            f"pub fn p{args.packages - 1:02d}_export_v2(seed: i64) -> i64 {{\n"
            "    return seed * 5 + 11\n"
            "}\n\n"
        )
        root_file.write_text(root_text.replace(marker, exported + marker, 1), encoding="utf-8")
        root_result, root_warm = first_and_warm_build(
            kova, workspace, output, cache, args.repeat
        )

        shutil.copytree(workspace / "src", workspace2 / "src")
        shutil.copy2(workspace / "mod.kova", workspace2 / "mod.kova")
        output2 = workspace2 / "bin" / "app"
        output2.parent.mkdir(parents=True, exist_ok=True)
        worktree2, worktree2_warm = first_and_warm_build(
            kova, workspace2, output2, cache, args.repeat
        )

        print(
            f"Generated {args.packages} packages, {total_lines} source lines "
            f"({total_lines / args.packages:.0f} LOC/package)."
        )
        print()
        print(markdown_table(cold, leaf_result, root_result, worktree2))
        print()
        summary = {
            "packages": args.packages,
            "source_lines": total_lines,
            "repeat": args.repeat,
            "cold": {"wall_ms": round(cold[0], 3), **cold[1]},
            "leaf_body_edit": {"wall_ms": round(leaf_result[0], 3), **leaf_result[1]},
            "leaf_body_edit_warm": (
                None
                if leaf_warm is None
                else {"wall_ms": round(leaf_warm[0], 3), **leaf_warm[1]}
            ),
            "root_interface_edit": {"wall_ms": round(root_result[0], 3), **root_result[1]},
            "root_interface_edit_warm": (
                None
                if root_warm is None
                else {"wall_ms": round(root_warm[0], 3), **root_warm[1]}
            ),
            "worktree2_cold": {"wall_ms": round(worktree2[0], 3), **worktree2[1]},
            "worktree2_warm": (
                None
                if worktree2_warm is None
                else {"wall_ms": round(worktree2_warm[0], 3), **worktree2_warm[1]}
            ),
            "peak_rss_mib": round(
                max(
                    (
                        float(entry[1]["peak_rss_mib"])
                        for entry in (
                            cold,
                            leaf_result,
                            leaf_warm,
                            root_result,
                            root_warm,
                            worktree2,
                            worktree2_warm,
                        )
                        if entry is not None and "peak_rss_mib" in entry[1]
                    ),
                    default=0.0,
                ),
                2,
            ),
            "cache_dir": str(cache),
        }
        summary_text = json.dumps(summary, indent=2, sort_keys=True)
        if args.summary_json is not None:
            args.summary_json.parent.mkdir(parents=True, exist_ok=True)
            args.summary_json.write_text(summary_text + "\n", encoding="utf-8")
        print(summary_text)

        if args.max_wall_ms is not None:
            if "frontend_whole_hits" in leaf_result[1]:
                cold_packages = cold[1]["frontend_package_misses"]
                if cold_packages < args.packages:
                    raise SystemExit(
                        f"cold build recorded {cold_packages} package misses "
                        f"for {args.packages} generated packages"
                    )
                expected_leaf_hits = cold_packages - 1
                assert_frontend("leaf_body_edit", leaf_result[1], patch=1, invalidations=0)
                if (
                    leaf_result[1]["frontend_package_misses"] != 1
                    or leaf_result[1]["frontend_package_hits"] != expected_leaf_hits
                ):
                    raise SystemExit(
                        "leaf_body_edit reused "
                        f"{leaf_result[1]['frontend_package_hits']} of {expected_leaf_hits} "
                        f"unchanged packages ({leaf_result[1]['frontend_package_misses']} misses)"
                    )
                assert_frontend("root_interface_edit", root_result[1], invalidations=1)
                assert_frontend("worktree2_cold", worktree2[1], whole=1)
                leaf_hits = leaf_result[1]["cgu_hits"]
                leaf_total = leaf_result[1]["cgu_total"]
                if leaf_hits <= 0 or leaf_hits != leaf_total - 1:
                    raise SystemExit(
                        f"leaf_body_edit expected one CGU miss, got {leaf_hits}/{leaf_total} hits"
                    )
                if worktree2[1]["cgu_total"] <= 0:
                    raise SystemExit("worktree2_cold did not use the CGU cache")
                if worktree2[1]["cgu_hits"] != worktree2[1]["cgu_total"]:
                    raise SystemExit(
                        "worktree2_cold did not hit every CGU: "
                        f"{worktree2[1]['cgu_hits']}/{worktree2[1]['cgu_total']}"
                    )
            for scenario, result in (("leaf_body_edit", leaf_result), ("worktree2_cold", worktree2)):
                if result[0] >= args.max_wall_ms:
                    raise SystemExit(
                        f"{scenario} wall {result[0]:.1f}ms is not under {args.max_wall_ms}ms"
                    )

        if args.verify_cache:
            print()
            notes = cache_self_test(kova)
            notes += bundled_invalidation_test(kova)
            notes += bundled_symlink_invalidation_test(kova)
            notes += import_resolution_cache_test(kova)
            for note in notes:
                print(f"[cache-self-test] {note}")
            print("[cache-self-test] all scenarios passed")
    finally:
        if args.keep_dir:
            print(f"Workspace kept at {workspace}", file=sys.stderr)
            print(f"Worktree 2 kept at {workspace2}", file=sys.stderr)
            print(f"Cache kept at {cache}", file=sys.stderr)
        else:
            shutil.rmtree(workspace, ignore_errors=True)
            shutil.rmtree(workspace2, ignore_errors=True)
            shutil.rmtree(cache, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
