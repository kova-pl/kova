#!/usr/bin/env python3
"""Synthetic multi-package Keel monorepo incremental-build benchmark.

Generates a deterministic workspace with layered/diamond package imports,
structs, enums and closures, then measures:

  * a cold full build
  * a single-line private-body edit in a leaf package
  * an exported-interface edit in the root package

Each build is invoked with ``--timings --format=json`` so the report includes
the compiler's own phase breakdown alongside wall time.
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
    "total_us",
]

MANIFEST = """{
    name: "bench_monorepo",
    version: "0.1.0",
    keel: "0.2.0",
    paths: ["src", "keel.mod"],
    capabilities: [],
}
"""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("keelc_pos", nargs="?", help="path to keelc")
    parser.add_argument("--keelc", help="path to keelc")
    parser.add_argument("--packages", type=int, default=50, help="package count (default: 50)")
    parser.add_argument("--keep-dir", action="store_true", help="keep the generated workspace")
    parser.add_argument("--repeat", type=int, default=1, help="build repetitions (default: 1)")
    parser.add_argument(
        "--assert-sub-1s",
        action="store_true",
        help="fail unless the leaf-body edit and worktree-2 cold build are under 1 second",
    )
    args = parser.parse_args()
    args.keelc = args.keelc or args.keelc_pos
    if not args.keelc:
        parser.error("provide --keelc <path> (or a positional keelc path)")
    if args.packages < 2:
        parser.error("--packages must be >= 2")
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
    lines += ["", "pub fn main() -> i64 {", "    let mut acc: i64 = 0"]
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
    (root / "keel.mod").write_text(MANIFEST, encoding="utf-8")
    (src / "main.keel").write_text(generate_main(package_count), encoding="utf-8")
    files: list[Path] = []
    total_lines = 0
    for index in range(package_count):
        directory = src / package_name(index)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{package_name(index)}.keel"
        text = generate_package(index, dependencies(index))
        path.write_text(text, encoding="utf-8")
        files.append(path)
        total_lines += text.count("\n")
    return files, total_lines


def run_build(
    keelc: str, workspace: Path, output: Path, cache_dir: Path
) -> tuple[float, dict[str, int]]:
    command = [
        keelc,
        "build",
        str(workspace),
        "-o",
        str(output),
        "--timings",
        "--format=json",
    ]
    started = time.perf_counter()
    environment = os.environ.copy()
    environment["KEEL_CACHE_DIR"] = str(cache_dir)
    environment.pop("KEEL_GLOBAL_CACHE_DIR", None)
    completed = subprocess.run(command, capture_output=True, text=True, env=environment)
    wall_ms = (time.perf_counter() - started) * 1000.0
    if completed.returncode != 0:
        sys.stderr.write(completed.stdout)
        sys.stderr.write(completed.stderr)
        raise SystemExit(f"keelc build failed with exit {completed.returncode}")
    timings: dict[str, int] = {}
    for line in reversed(completed.stdout.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict) and "project_resolve_us" in candidate:
            timings = {phase: int(candidate.get(phase, 0)) for phase in PHASES}
            break
    if not timings:
        raise SystemExit("keelc did not emit --timings JSON")
    return wall_ms, timings


def median_build(
    keelc: str, workspace: Path, output: Path, cache_dir: Path, repeat: int
) -> tuple[float, dict[str, int]]:
    runs = [run_build(keelc, workspace, output, cache_dir) for _ in range(repeat)]
    if repeat == 1:
        return runs[0]
    walls = [wall for wall, _ in runs]
    timings = {
        phase: int(statistics.median([run[phase] for _, run in runs])) for phase in PHASES
    }
    return statistics.median(walls), timings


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
                phase, cold[1][phase], leaf[1][phase], root[1][phase], worktree2[1][phase]
            )
        )
    return "\n".join(rows)


def main() -> int:
    args = parse_args()
    keelc = str(Path(args.keelc).resolve())
    if not Path(keelc).is_file():
        raise SystemExit(f"keelc not found: {keelc}")

    workspace = Path(tempfile.mkdtemp(prefix="keel-monorepo-"))
    workspace2 = Path(tempfile.mkdtemp(prefix="keel-monorepo-worktree2-"))
    cache = Path(tempfile.mkdtemp(prefix="keel-bench-cache-"))
    try:
        files, total_lines = write_workspace(workspace, args.packages)
        output = workspace / "bin" / "app"
        output.parent.mkdir(parents=True, exist_ok=True)

        cold = median_build(keelc, workspace, output, cache, args.repeat)

        leaf_file = files[0]
        leaf_text = leaf_file.read_text(encoding="utf-8")
        if "return 3" not in leaf_text:
            raise SystemExit("leaf private-body marker missing")
        leaf_file.write_text(leaf_text.replace("return 3", "return 4", 1), encoding="utf-8")
        leaf_result = median_build(keelc, workspace, output, cache, args.repeat)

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
        root_result = median_build(keelc, workspace, output, cache, args.repeat)

        shutil.copytree(workspace / "src", workspace2 / "src")
        shutil.copy2(workspace / "keel.mod", workspace2 / "keel.mod")
        output2 = workspace2 / "bin" / "app"
        output2.parent.mkdir(parents=True, exist_ok=True)
        worktree2 = median_build(keelc, workspace2, output2, cache, args.repeat)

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
            "root_interface_edit": {"wall_ms": round(root_result[0], 3), **root_result[1]},
            "worktree2_cold": {"wall_ms": round(worktree2[0], 3), **worktree2[1]},
            "cache_dir": str(cache),
        }
        print(json.dumps(summary, indent=2, sort_keys=True))

        if args.assert_sub_1s:
            if leaf_result[0] >= 1000.0:
                raise SystemExit(
                    f"leaf_body_edit wall {leaf_result[0]:.1f}ms is not under 1000ms"
                )
            if worktree2[0] >= 1000.0:
                raise SystemExit(
                    f"worktree2_cold wall {worktree2[0]:.1f}ms is not under 1000ms"
                )
            if worktree2[1]["cgu_total"] <= 0:
                raise SystemExit("worktree2_cold did not use the CGU cache")
            if worktree2[1]["cgu_hits"] != worktree2[1]["cgu_total"]:
                raise SystemExit(
                    "worktree2_cold did not hit every CGU: "
                    f"{worktree2[1]['cgu_hits']}/{worktree2[1]['cgu_total']}"
                )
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
