#!/usr/bin/env python3
"""Measure Stage-1 self-hosting throughput and 500-package LSP latency."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

SUITE = Path(__file__).resolve().parent
ROOT = SUITE.parent.parent
SUITE_NAME = "b13_compiler_lsp"
LSP_BENCH = SUITE / "lsp_bench.mjs"
DARWIN_TIME = Path("/usr/bin/time")
BACKEND_RSP_NAME = "keel_backend_libs.rsp"
REPORT_LOCK_NAME = ".b13-results.lock"

FULL_PACKAGES = 500
SMOKE_PACKAGES = 30
FULL_LSP_ITERATIONS = 50
SMOKE_LSP_ITERATIONS = 10
SECRET_BIAS_SYMBOLS_PER_PACKAGE = 10
LOW_HIT_SYMBOL_QUERY = "qzxqzx_b13_no_such_symbol_9377"
LOW_HIT_BUDGET_MS = 5000
FULL_STAGE1_ENTRY = ROOT / "stage1" / "keelc_s1.keel"
SMOKE_STAGE1_ENTRY = ROOT / "stage1" / "tests" / "struct_handle_mutation.keel"

PHASES = (
    "project_resolve_us",
    "load_lex_us",
    "parse_collect_us",
    "comptime_us",
    "sema_emit_kir_us",
    "kir_deserialize_us",
    "llvm_lower_us",
    "llvm_codegen_us",
    "lld_link_us",
    "total_us",
)
REPORTED_PHASES = (
    "load_lex_us",
    "parse_collect_us",
    "sema_emit_kir_us",
    "llvm_lower_us",
    "llvm_codegen_us",
    "lld_link_us",
)

MANIFEST = """{
    name: "bench_monorepo",
    version: "0.1.0",
    keel: "0.2.0",
    paths: ["src", "keel.mod"],
    capabilities: [],
}
"""

PROVENANCE_TRAILER = (
    r"^## Provenance\n\n```json\n(.*?)\n```\n\n"
    r"Report JSON SHA-256 `([0-9a-f]{64})`\n\Z"
)
IMPORT_RE = re.compile(
    r"^\s*import\s+([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)"
)
VIRTUAL_IMPORTS = {"std.io", "std.build", "std.meta"}


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def sha256_file(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git_value(*args: str) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(ROOT), *args],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return completed.stdout.strip() if completed.returncode == 0 else ""


def default_keelc() -> Path:
    candidates = (
        ROOT / "build" / "keelc",
        ROOT / "build" / "macos-arm64-release" / "keelc",
        Path("/Users/jihuayu/code/keel/build/keelc"),
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    raise FileNotFoundError(
        "keelc not found; pass --keelc or build it under build/keelc, "
        "build/macos-arm64-release/keelc, or /Users/jihuayu/code/keel/build/keelc"
    )


def runtime_archive(keelc: Path) -> Path:
    compiler_dir = keelc.resolve().parent
    candidates = (
        compiler_dir / "lib" / "libkeel_rt.a",
        compiler_dir / "libkeel_rt.a",
        compiler_dir.parent / "libkeel_rt.a",
        compiler_dir.parent / "lib" / "libkeel_rt.a",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"libkeel_rt.a not found beside {keelc}, in its build parent, "
        "or in the packaged lib/ directory"
    )


def backend_response_file(keelc: Path, runtime: Path | None = None) -> Path:
    configured = os.environ.get("KEEL_BACKEND_RSP")
    if configured:
        path = Path(configured).expanduser().resolve()
        require(path.is_file(), f"KEEL_BACKEND_RSP is not a file: {path}")
        require(path.stat().st_size > 0, f"KEEL_BACKEND_RSP is empty: {path}")
        return path

    runtime = runtime or runtime_archive(keelc)
    compiler_dir = keelc.resolve().parent
    candidates = (
        compiler_dir / BACKEND_RSP_NAME,
        compiler_dir.parent / BACKEND_RSP_NAME,
        runtime.parent / BACKEND_RSP_NAME,
    )
    for candidate in candidates:
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate.resolve()
    raise FileNotFoundError(
        f"self-link preflight failed: {BACKEND_RSP_NAME} was not found. "
        "This benchmark requires a source build of keelc or KEEL_BACKEND_RSP "
        "pointing at the matching response file; standalone release tarballs "
        "omit the self-link inputs."
    )


def cpu_name() -> str:
    if platform.system() == "Darwin":
        try:
            completed = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if completed.returncode == 0 and completed.stdout.strip():
                return completed.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return platform.processor() or platform.machine() or "unknown"


def memory_bytes() -> int:
    if platform.system() == "Darwin":
        try:
            completed = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if completed.returncode == 0:
                return int(completed.stdout.strip())
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (AttributeError, OSError, ValueError):
        return 0


def command_text(args: list[str], timeout: int = 30) -> str:
    completed = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    require(completed.returncode == 0, f"{' '.join(args)} exited {completed.returncode}")
    return completed.stdout.strip()


def _signal_process_group(process: subprocess.Popen, sig: signal.Signals) -> None:
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass


def _process_group_exists(process: subprocess.Popen) -> bool:
    try:
        os.killpg(process.pid, 0)
    except ProcessLookupError:
        return False
    return True


def terminate_process_group(process: subprocess.Popen) -> None:
    _signal_process_group(process, signal.SIGTERM)
    deadline = time.monotonic() + 5.0
    while _process_group_exists(process) and time.monotonic() < deadline:
        process.poll()
        time.sleep(0.05)
    if _process_group_exists(process):
        _signal_process_group(process, signal.SIGKILL)
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        _signal_process_group(process, signal.SIGKILL)
        process.communicate()


def run_process_group(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: int,
    failure_label: str,
) -> subprocess.CompletedProcess:
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as error:
        terminate_process_group(process)
        raise ValueError(f"{failure_label} timed out after {timeout}s") from error
    except BaseException:
        terminate_process_group(process)
        raise
    if process.returncode != 0:
        terminate_process_group(process)
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def toolchain_provenance(keelc: Path) -> tuple[dict, Path]:
    runtime = runtime_archive(keelc)
    node = shutil.which("node")
    require(node is not None, "node is required to run lsp_bench.mjs")
    try:
        keelc_version = command_text([str(keelc), "--version"])
    except (OSError, subprocess.SubprocessError, ValueError):
        keelc_version = "version command unavailable"
    try:
        node_version = command_text([node, "--version"])
    except (OSError, subprocess.SubprocessError, ValueError):
        node_version = "version command unavailable"
    return {
        "keelc": {
            "path": str(keelc),
            "sha256": sha256_file(keelc),
            "version": keelc_version,
        },
        "libkeel_rt": {
            "path": str(runtime),
            "sha256": sha256_file(runtime),
        },
        "node": {
            "path": node,
            "version": node_version,
        },
        "python": {
            "version": platform.python_version(),
            "executable": sys.executable,
        },
        "time": {
            "path": str(DARWIN_TIME),
            "exists": DARWIN_TIME.is_file(),
        },
    }, runtime


def package_name(index: int) -> str:
    return f"pkg{index:02d}"


def symbol_prefix(index: int) -> str:
    return f"p{index:02d}"


def dependencies(index: int) -> list[int]:
    if index == 0:
        return []
    deps = [(index - 1) // 2]
    if index % 5 == 0 and index > 2:
        deps.append(index - 2)
    if index % 7 == 0 and index > 3:
        deps.append(index - 3)
    return sorted(set(dependency for dependency in deps if dependency >= 0))


def generate_package(index: int, deps: list[int]) -> str:
    n = symbol_prefix(index)
    pkg = package_name(index)
    lines = [
        f"// Package {index}: layered/diamond imports, structs, enums, closures.",
        f"package bench.{pkg}",
        "",
    ]
    for dependency in deps:
        lines.append(f"import {package_name(dependency)}")
    if deps:
        lines.append("")
    lines += [
        f"pub struct S{index:02d}State {{",
        "    pub total: i64,",
        "    pub count: i64,",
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
    ]
    for probe in range(1, SECRET_BIAS_SYMBOLS_PER_PACKAGE):
        lines.append(f"pub fn {n}_secret_bias_{probe}() -> i64 {{ return {probe} }}")
    lines += [
        "",
        f"pub fn {n}_make(total: i64) -> S{index:02d}State {{",
        f"    return S{index:02d}State {{ total: total, count: 1 }}",
        "}",
        "",
        f"pub fn {n}_classify(value: i64) -> bool {{",
        f"    let mut kind: E{index:02d}Kind = E{index:02d}Kind.Zero",
        "    if value > 0 {",
        f"        kind = E{index:02d}Kind.Positive",
        "    } else if value < 0 {",
        f"        kind = E{index:02d}Kind.Negative",
        "    }",
        "    return match kind {",
        f"        E{index:02d}Kind.Negative => false,",
        "        _ => true,",
        "    }",
        "}",
        "",
        f"pub fn {n}_closure(seed: i64) -> i64 {{",
        "    let scale = |x: i64| -> i64 { return x * 3 }",
        "    let bump = |x: i64| -> i64 { return x + 7 }",
        "    return bump(scale(seed))",
        "}",
        "",
        f"pub fn {n}_mix(value: i64, salt: i64) -> i64 {{",
        "    let mut acc: i64 = value + salt",
        "    acc *= 2",
        "    if acc > 100000 { acc = acc % 100000 }",
        "    if acc < 0 { acc = -acc }",
        "    return acc",
        "}",
        "",
        f"pub fn {n}_value(seed: i64) -> i64 {{",
        "    let mut acc: i64 = seed",
        f"    acc = {n}_mix(acc, {index + 1})",
    ]
    for dependency in deps:
        dependency_prefix = symbol_prefix(dependency)
        lines.append(f"    acc += {dependency_prefix}_value(acc + {dependency + 1})")
    lines += [
        f"    acc += {n}_secret_bias() + P{index:02d}_COMPTIME",
        "    return acc",
        "}",
        "",
        f"pub fn {n}_lsp_probe(seed: i64) -> i64 {{",
        f"    let lsp_state = {n}_make(seed)",
        "    let total = lsp_state.total",
        f"    let doubled = {n}_value(total)",
        "    return doubled + lsp_state.count",
        "}",
        "",
    ]
    return "\n".join(lines)


def generate_main(package_count: int) -> str:
    roots = [
        index
        for index in range(package_count)
        if not any(index in dependencies(candidate) for candidate in range(package_count))
    ]
    if not roots:
        roots = [package_count - 1]
    probe = roots[-1]
    probe_prefix = symbol_prefix(probe)
    lines = ["package bench.main", ""]
    for index in roots:
        lines.append(f"import {package_name(index)}")
    lines += [
        "",
        "pub fn main() -> i64 {",
        "    let mut acc: i64 = 0",
        "    let seed: i64 = 0",
        f"    let lsp_state = {probe_prefix}_make(seed)",
        "    let total = lsp_state.total",
        f"    let doubled = {probe_prefix}_value(total)",
        "    acc = doubled",
    ]
    for index in roots:
        prefix = symbol_prefix(index)
        lines += [
            f"    let state{index:02d} = {prefix}_make(acc)",
            f"    acc = state{index:02d}.total + {prefix}_value(acc) + {prefix}_closure({index + 2})",
        ]
    lines += [
        '    println("bench b13 ok")',
        "    if acc > 0 { return 0 }",
        "    return 0",
        "}",
        "",
    ]
    return "\n".join(lines)


def write_workspace(root: Path, package_count: int) -> tuple[list[Path], Path]:
    source = root / "src"
    source.mkdir(parents=True, exist_ok=True)
    (root / "keel.mod").write_text(MANIFEST, encoding="utf-8")
    main = source / "main.keel"
    main.write_text(generate_main(package_count), encoding="utf-8")
    files: list[Path] = []
    for index in range(package_count):
        target = source / f"{package_name(index)}.keel"
        target.write_text(generate_package(index, dependencies(index)), encoding="utf-8")
        files.append(target)
    return files, main


def source_sloc(paths: list[Path]) -> int:
    return sum(
        bool(line.strip()) and not line.lstrip().startswith("//")
        for path in paths
        for line in path.read_text(encoding="utf-8").splitlines()
    )


def imported_modules(path: Path) -> list[str]:
    modules = []
    for line in path.read_text(encoding="utf-8").splitlines():
        match = IMPORT_RE.match(line)
        if match is not None:
            modules.append(match.group(1))
    return modules


def resolve_source_import(
    importer: Path,
    module: str,
    *,
    project_root: Path,
    bundled_root: Path,
) -> Path | None:
    parts = module.split(".")
    leaf = parts[-1]
    relative = Path(*parts)
    nested = relative / f"{leaf}.keel"
    if parts[0] in {"std", "x"}:
        candidates = (
            bundled_root / nested,
            bundled_root / f"{relative}.keel",
        )
    else:
        candidates = (
            importer.parent / f"{relative}.keel",
            project_root / f"{relative}.keel",
            project_root / f"{leaf}.keel",
            importer.parent / nested,
            project_root / nested,
        )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def reachable_source_files(entry: Path) -> list[Path]:
    entry = entry.resolve()
    require(entry.is_file(), f"Stage-1 entry not found: {entry}")
    project_root = entry.parent
    seen: set[Path] = set()
    pending = [entry]
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        for module in imported_modules(path):
            resolved = resolve_source_import(
                path,
                module,
                project_root=project_root,
                bundled_root=ROOT,
            )
            if resolved is None:
                require(
                    module in VIRTUAL_IMPORTS,
                    f"cannot resolve imported module `{module}` from {path}",
                )
                continue
            if resolved not in seen:
                pending.append(resolved)
    return sorted(seen)


def metric(values: list[float | int]) -> dict:
    require(values, "metric requires at least one sample")
    return {
        "median": statistics.median(values),
        "min": min(values),
        "max": max(values),
        "rounds": values,
    }


def benchmark_environment(work: Path, cache: Path | None = None) -> dict[str, str]:
    environment = {
        **os.environ,
        "LC_ALL": "C",
        "TMPDIR": str(work),
        "TMP": str(work),
        "TEMP": str(work),
    }
    if cache is not None:
        environment["KEEL_GLOBAL_CACHE_DIR"] = str(cache / "global")
        environment["KEEL_LOCAL_CACHE_DIR"] = str(cache / "local")
        environment["KEEL_CACHE_DIR"] = str(cache / "frontend")
    return environment


def parse_timings(stdout: str) -> dict[str, int]:
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(candidate, dict) or "project_resolve_us" not in candidate:
            continue
        timings = {}
        for phase in PHASES:
            require(phase in candidate, f"keelc timing JSON omitted {phase}")
            timings[phase] = int(candidate[phase])
        return timings
    raise ValueError("keelc did not emit --timings JSON")


def parse_peak_rss(stderr: str) -> int:
    match = re.search(r"^\s*(\d+)\s+maximum resident set size\s*$", stderr, re.MULTILINE)
    require(match is not None, "Darwin time -l did not report maximum resident set size")
    return int(match.group(1))


def compile_stage1_once(
    keelc: Path,
    work: Path,
    source: Path,
    round_dir: Path,
    backend_rsp: Path,
) -> dict:
    round_dir.mkdir(parents=True, exist_ok=True)
    executable = round_dir / "keelc-stage1"
    kir = round_dir / "stage1.kir"
    object_file = round_dir / "stage1.o"
    command = [
        str(DARWIN_TIME),
        "-l",
        str(keelc),
        "build",
        str(source),
        "-o",
        str(executable),
        f"--emit-kir={kir}",
        f"--keep-obj={object_file}",
        "--release",
        "--self-link",
        "--timings",
        "--format=json",
    ]
    environment = benchmark_environment(work, round_dir / "cache")
    environment["KEEL_FRONTEND_CACHE"] = "0"
    environment["KEEL_BACKEND_RSP"] = str(backend_rsp)
    started = time.perf_counter()
    completed = run_process_group(
        command,
        cwd=round_dir,
        env=environment,
        timeout=1800,
        failure_label="Stage-1 compile",
    )
    wall_ms = (time.perf_counter() - started) * 1000.0
    if completed.returncode != 0:
        raise ValueError(
            f"Stage-1 compile exited {completed.returncode}\n"
            f"{completed.stdout[-4000:]}{completed.stderr[-8000:]}"
        )
    for artifact in (executable, kir, object_file):
        require(artifact.is_file() and artifact.stat().st_size > 0,
                f"Stage-1 compile did not produce {artifact}")
    return {
        "wall_ms": wall_ms,
        "peak_rss_bytes": parse_peak_rss(completed.stderr),
        "phases_us": parse_timings(completed.stdout),
        "artifacts": {
            "kir_bytes": kir.stat().st_size,
            "kir_sha256": sha256_file(kir),
            "object_bytes": object_file.stat().st_size,
            "object_sha256": sha256_file(object_file),
            "binary_bytes": executable.stat().st_size,
            "binary_sha256": sha256_file(executable),
        },
    }


def measure_stage1(
    keelc: Path,
    work: Path,
    *,
    smoke: bool,
    rounds: int,
    warmup: int,
    backend_rsp: Path,
) -> tuple[dict, dict]:
    all_stage1 = sorted((ROOT / "stage1").rglob("*.keel"))
    stage1_sloc = source_sloc(all_stage1)
    require(stage1_sloc > 0, "stage1 contains no SLOC")
    source = SMOKE_STAGE1_ENTRY if smoke else FULL_STAGE1_ENTRY
    require(source.is_file(), f"Stage-1 entry not found: {source}")
    compiled_sloc = source_sloc(reachable_source_files(source))
    compile_root = work / "stage1-compile"
    measured = []
    for index in range(-warmup, rounds):
        label = "warmup" if index < 0 else f"round {index + 1}"
        print(f"A self-hosted compile {label}", file=sys.stderr, flush=True)
        sample = compile_stage1_once(
            keelc,
            work,
            source,
            compile_root / f"{'warmup' if index < 0 else f'round-{index + 1}'}",
            backend_rsp,
        )
        if index >= 0:
            measured.append(sample)

    walls = [sample["wall_ms"] for sample in measured]
    rss = [sample["peak_rss_bytes"] for sample in measured]
    throughput = [
        compiled_sloc / (sample["wall_ms"] / 1000.0) for sample in measured
    ]
    artifacts = measured[0]["artifacts"]
    deterministic = all(
        sample["artifacts"] == artifacts for sample in measured
    )
    require(deterministic, "Stage-1 KIR/object/binary checksums changed between rounds")
    row = {
        "profile": "release-self-link",
        "source": str(source.relative_to(ROOT)),
        "smoke_source": smoke,
        "stage1_sloc": stage1_sloc,
        "stage1_file_count": len(all_stage1),
        "compiled_sloc": compiled_sloc,
        "compile_wall_ms": metric(walls),
        "throughput_loc_per_sec": metric(throughput),
        "peak_rss_bytes": metric(rss),
        "phases_us": {
            phase: metric([sample["phases_us"][phase] for sample in measured])
            for phase in REPORTED_PHASES
        },
        "artifacts": artifacts,
        "deterministic_artifacts": deterministic,
    }
    verification = {
        "stage1_sloc": stage1_sloc,
        "stage1_file_count": len(all_stage1),
        "compiled_sloc": compiled_sloc,
        "smoke_source": smoke,
        "artifact_checksums_deterministic": deterministic,
    }
    return row, verification


def run_lsp_bench(
    keelc: Path,
    workspace: Path,
    target: Path,
    definition_target: Path,
    prefix: str,
    expected_workspace_files: int,
    work: Path,
    *,
    rounds: int,
    warmup: int,
    iterations: int,
) -> dict:
    node = shutil.which("node")
    require(node is not None, "node is required to run lsp_bench.mjs")
    command = [
        node,
        str(LSP_BENCH),
        "--keelc",
        str(keelc),
        "--workspace",
        str(workspace),
        "--file",
        str(target),
        "--definition-file",
        str(definition_target),
        "--prefix",
        prefix,
        "--low-hit-query",
        LOW_HIT_SYMBOL_QUERY,
        "--low-hit-budget-ms",
        str(LOW_HIT_BUDGET_MS),
        "--expected-workspace-files",
        str(expected_workspace_files),
        "--sessions",
        str(rounds),
        "--warmup-sessions",
        str(warmup),
        "--iterations",
        str(iterations),
        "--timeout-ms",
        "300000",
    ]
    print(
        f"B persistent LSP sessions={rounds} warmup={warmup} iterations={iterations}",
        file=sys.stderr,
        flush=True,
    )
    environment = benchmark_environment(work, work / "lsp-cache")
    completed = run_process_group(
        command,
        cwd=work,
        env=environment,
        timeout=1800,
        failure_label="LSP benchmark",
    )
    if completed.returncode != 0:
        raise ValueError(
            f"lsp_bench.mjs exited {completed.returncode}\n"
            f"{completed.stdout[-4000:]}{completed.stderr[-8000:]}"
        )
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise ValueError(f"lsp_bench.mjs emitted invalid JSON: {completed.stdout[-2000:]}") from error
    require(isinstance(result, dict), "lsp_bench.mjs result is not an object")
    require(result.get("sessions") == rounds, "LSP benchmark ran the wrong number of sessions")
    require(result.get("low_hit_query") == LOW_HIT_SYMBOL_QUERY,
            "LSP benchmark did not run the configured low-hit query")
    require(result.get("low_hit_budget_ms") == LOW_HIT_BUDGET_MS,
            "LSP benchmark did not report the low-hit latency budget")
    require(result.get("workspace_file_count") == expected_workspace_files,
            "LSP benchmark did not scan the generated workspace file set")
    require(result.get("workspace_symbol_low_hit_count") == 0,
            "LSP low-hit workspace/symbol query unexpectedly returned symbols")
    assertions = result.get("assertions")
    require(isinstance(assertions, dict), "LSP benchmark result lacks assertions")
    for name in (
        "initialize_capabilities",
        "workspace_symbol_low_hit_empty",
        "workspace_symbol_low_hit_within_budget",
        "workspace_symbol_package_coverage",
        "workspace_symbol_non_empty",
        "diagnostics_empty",
        "completion_non_empty_with_members",
        "definition_exact_declaration",
        "hover_non_empty",
        "clean_shutdown",
    ):
        require(assertions.get(name) is True, f"LSP assertion failed: {name}")
    coverage = result.get("workspace_symbol_package_coverage")
    require(isinstance(coverage, list) and len(coverage) >= 2,
            "LSP benchmark did not verify first and subsequent package coverage")
    require(result.get("workspace_symbol_package_coverage_count") == len(coverage),
            "LSP benchmark package coverage count is inconsistent")
    return result


def lsp_metric_rows(result: dict) -> list[dict]:
    rows = []
    expected = (
        "initialize",
        "workspace_symbol_low_hit",
        "workspace_symbol",
        "startup",
        "did_open_diagnostics",
        "completion",
        "definition",
        "hover",
    )
    metrics = result.get("metrics")
    require(isinstance(metrics, dict), "LSP result lacks metrics")
    for name in expected:
        data = metrics.get(name)
        require(isinstance(data, dict), f"LSP result lacks {name} metrics")
        samples = data.get("samples_ms")
        require(isinstance(samples, list) and samples, f"LSP {name} has no samples")
        require(all(isinstance(value, (int, float)) and value >= 0 for value in samples),
                f"LSP {name} contains invalid latency samples")
        rows.append(
            {
                "profile": "persistent-stdio",
                "query": name,
                "samples": len(samples),
                "latency_ms": metric(samples),
                "p50_ms": float(data["p50_ms"]),
                "p95_ms": float(data["p95_ms"]),
                "p99_ms": float(data["p99_ms"]),
            }
        )
    return rows


def run_agent_query(
    keelc: Path,
    workspace: Path,
    work: Path,
    args: list[str],
    *,
    rounds: int,
    warmup: int,
    validator,
) -> dict:
    command = [str(keelc), "check", str(workspace), *args]
    environment = benchmark_environment(work, work / "agent-query-cache")
    samples: list[dict] = []
    for index in range(-warmup, rounds):
        print(
            f"B agent query {' '.join(args)} "
            f"{'warmup' if index < 0 else f'round {index + 1}'}",
            file=sys.stderr,
            flush=True,
        )
        started = time.perf_counter()
        try:
            completed = subprocess.run(
                command,
                cwd=work,
                env=environment,
                capture_output=True,
                timeout=1800,
            )
        except subprocess.TimeoutExpired as error:
            raise ValueError(f"{' '.join(command)} timed out after {error.timeout}s") from error
        wall_ms = (time.perf_counter() - started) * 1000.0
        if completed.returncode != 0:
            raise ValueError(
                f"{' '.join(command)} exited {completed.returncode}\n"
                f"{completed.stdout[-4000:]}{completed.stderr[-8000:]}"
            )
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise ValueError(
                f"{' '.join(command)} emitted invalid JSON: {completed.stdout[-2000:]}"
            ) from error
        validator(payload)
        if index >= 0:
            samples.append(
                {
                    "wall_ms": wall_ms,
                    "json_bytes": len(completed.stdout),
                    "json_sha256": sha256_bytes(completed.stdout),
                }
            )
    require(samples, "agent query requires at least one measured sample")
    digests = {sample["json_sha256"] for sample in samples}
    deterministic = len(digests) == 1
    require(deterministic, f"{' '.join(command)} JSON changed between rounds")
    return {
        "profile": "cli",
        "query": "check " + " ".join(args),
        "wall_ms": metric([sample["wall_ms"] for sample in samples]),
        "json_bytes": metric([sample["json_bytes"] for sample in samples]),
        "json_sha256": samples[0]["json_sha256"],
        "deterministic_json": deterministic,
    }


def validate_check_json(payload: object) -> None:
    require(isinstance(payload, dict), "check --json did not return an object")
    require(payload.get("error_count") == 0, f"check --json reported errors: {payload}")
    require(payload.get("diagnostics") == [], f"check --json reported diagnostics: {payload}")


def validate_sema_json(payload: object) -> None:
    require(isinstance(payload, dict), "check --emit-sema-json did not return an object")
    require(payload.get("schema_version") == 1, "semantic JSON has an unexpected schema_version")
    require(payload.get("diagnostics") == [], f"semantic JSON reported diagnostics: {payload}")
    symbols = payload.get("symbols")
    require(isinstance(symbols, list) and symbols, "semantic JSON contains no symbols")


def measure_workspace_queries(
    keelc: Path,
    work: Path,
    *,
    packages: int,
    rounds: int,
    warmup: int,
    iterations: int,
) -> tuple[list[dict], list[dict], dict]:
    workspace = work / "workspace"
    files, main = write_workspace(workspace, packages)
    all_files = [*files, main]
    workspace_sloc = source_sloc(all_files)
    target = main
    definition_target = files[-1]
    prefix = symbol_prefix(packages - 1)
    require(definition_target.name == f"{package_name(packages - 1)}.keel",
            "LSP definition package mismatch")
    require("lsp_state.total" in target.read_text(encoding="utf-8"), "LSP completion marker missing")
    require(f"{prefix}_value" in target.read_text(encoding="utf-8"), "LSP definition marker missing")
    require(f"pub fn {prefix}_value" in definition_target.read_text(encoding="utf-8"),
            "LSP probe function missing from definition package")

    lsp_result = run_lsp_bench(
        keelc,
        workspace,
        target,
        definition_target,
        prefix,
        len(all_files),
        work,
        rounds=rounds,
        warmup=warmup,
        iterations=iterations,
    )
    lsp_rows = lsp_metric_rows(lsp_result)
    agent_rows = [
        run_agent_query(
            keelc,
            workspace,
            work,
            ["--json"],
            rounds=rounds,
            warmup=warmup,
            validator=validate_check_json,
        ),
        run_agent_query(
            keelc,
            workspace,
            work,
            ["--emit-sema-json"],
            rounds=rounds,
            warmup=warmup,
            validator=validate_sema_json,
        ),
    ]
    details = {
        "packages": packages,
        "workspace_files": len(all_files),
        "workspace_sloc": workspace_sloc,
        "target_file": str(target.relative_to(workspace)),
        "definition_file": str(definition_target.relative_to(workspace)),
        "target_prefix": prefix,
        "lsp_iterations": iterations,
        "lsp_sessions": rounds,
        "lsp_warmup_sessions": warmup,
        "low_hit_query": LOW_HIT_SYMBOL_QUERY,
        "low_hit_budget_ms": LOW_HIT_BUDGET_MS,
        "workspace_symbol_low_hit_count": lsp_result.get("workspace_symbol_low_hit_count"),
        "workspace_symbol_count": lsp_result.get("workspace_symbol_count"),
        "workspace_symbol_package_coverage_count":
            lsp_result.get("workspace_symbol_package_coverage_count"),
        "lsp_assertions": lsp_result.get("assertions"),
    }
    return lsp_rows, agent_rows, details


def provenance(
    keelc: Path,
    runtime: Path,
    toolchains: dict,
    *,
    rounds: int,
    warmup: int,
    smoke: bool,
) -> dict:
    return {
        "git_head_sha": git_value("rev-parse", "HEAD"),
        "git_dirty": bool(git_value("status", "--porcelain", "--untracked-files=normal")),
        "keelc_sha256": sha256_file(keelc),
        "libkeel_rt_sha256": sha256_file(runtime),
        "platform": platform.platform(),
        "cpu": cpu_name(),
        "logical_cpus": os.cpu_count() or 1,
        "memory_bytes": memory_bytes(),
        "rounds": rounds,
        "warmup": warmup,
        "smoke": smoke,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        "toolchains": toolchains,
    }


def execution_report(
    keelc: Path,
    *,
    packages: int,
    rounds: int,
    warmup: int,
    smoke: bool,
) -> dict:
    require(DARWIN_TIME.is_file(), f"missing Darwin time(1): {DARWIN_TIME}")
    toolchains, runtime = toolchain_provenance(keelc)
    backend_rsp = backend_response_file(keelc, runtime)
    lsp_iterations = SMOKE_LSP_ITERATIONS if smoke else FULL_LSP_ITERATIONS
    with tempfile.TemporaryDirectory(prefix="b13-compiler-lsp-") as temporary:
        work = Path(temporary)
        stage1_row, stage1_verification = measure_stage1(
            keelc,
            work,
            smoke=smoke,
            rounds=rounds,
            warmup=warmup,
            backend_rsp=backend_rsp,
        )
        lsp_rows, agent_rows, workspace_details = measure_workspace_queries(
            keelc,
            work,
            packages=packages,
            rounds=rounds,
            warmup=warmup,
            iterations=lsp_iterations,
        )
    return {
        "schema_version": "1.0",
        "suite": SUITE_NAME,
        "provenance": provenance(
            keelc,
            runtime,
            toolchains,
            rounds=rounds,
            warmup=warmup,
            smoke=smoke,
        ),
        "workloads": {
            "a_self_hosted_compile": {
                "description": "Stage-1 compiler self-host compile with KIR, object, "
                "self-link, compiler timings, and Darwin Peak RSS",
                "full_entry": str(FULL_STAGE1_ENTRY.relative_to(ROOT)),
                "smoke_entry": str(SMOKE_STAGE1_ENTRY.relative_to(ROOT)),
            },
            "b_workspace_queries": {
                "description": "Persistent keelc lsp stdio latency and CLI agent JSON queries",
                **workspace_details,
            },
        },
        "metrics": {
            "a_self_hosted_compile": [stage1_row],
            "b_lsp_latency": lsp_rows,
            "b_agent_query": agent_rows,
        },
        "verification": {
            "stage1": stage1_verification,
            "lsp_assertions": workspace_details["lsp_assertions"],
            "agent_query_json_deterministic": all(
                row["deterministic_json"] for row in agent_rows
            ),
        },
    }


def format_number(value: float, digits: int = 3) -> str:
    return f"{value:,.{digits}f}"


def render_markdown(report: dict, json_sha256: str) -> str:
    meta = report["provenance"]
    metrics = report["metrics"]
    stage1 = metrics["a_self_hosted_compile"][0]
    workspace = report["workloads"]["b_workspace_queries"]
    lines = [
        "# B13 · Self-hosted compiler throughput and workspace LSP latency",
        "",
        f"{meta['cpu']} · {meta['logical_cpus']} logical CPUs · "
        f"{meta['memory_bytes'] // 1024**3} GiB RAM · {meta['platform']}",
        f"{meta['warmup']} warmup and {meta['rounds']} measured rounds. "
        "Tables show medians of per-round measurements unless noted.",
        "",
        f"- Compiler: `{meta['toolchains']['keelc']['version']}`",
        f"- LSP/CLI workspace: `{workspace['packages']}` packages · "
        f"`{workspace['workspace_files']}` files · `{workspace['workspace_sloc']:,}` SLOC",
        "",
        "## Workload A · Self-hosted Stage-1 compile",
        "",
        f"`stage1_sloc` is the exact non-blank, non-comment inventory of all "
        f"`stage1/**/*.keel` files: **{stage1['stage1_sloc']:,}** across "
        f"{stage1['stage1_file_count']} files. Measured entry "
        f"`{stage1['source']}` compiles a **{stage1['compiled_sloc']:,}** SLOC "
        "source closure, including reachable bundled imports.",
        "",
        "| Metric | Median | Min | Max |",
        "| --- | ---: | ---: | ---: |",
        f"| Compile wall ms | {format_number(stage1['compile_wall_ms']['median'])} | "
        f"{format_number(stage1['compile_wall_ms']['min'])} | "
        f"{format_number(stage1['compile_wall_ms']['max'])} |",
        f"| Throughput LOC/s | {format_number(stage1['throughput_loc_per_sec']['median'])} | "
        f"{format_number(stage1['throughput_loc_per_sec']['min'])} | "
        f"{format_number(stage1['throughput_loc_per_sec']['max'])} |",
        f"| Peak RSS MiB | {format_number(stage1['peak_rss_bytes']['median'] / 1024**2)} | "
        f"{format_number(stage1['peak_rss_bytes']['min'] / 1024**2)} | "
        f"{format_number(stage1['peak_rss_bytes']['max'] / 1024**2)} |",
        "",
        "| Compiler phase | Median ms |",
        "| --- | ---: |",
    ]
    for phase in REPORTED_PHASES:
        lines.append(
            f"| `{phase}` | {format_number(stage1['phases_us'][phase]['median'] / 1000.0)} |"
        )
    artifacts = stage1["artifacts"]
    lines += [
        "",
        f"Artifacts: KIR {artifacts['kir_bytes']:,} B `{artifacts['kir_sha256'][:16]}…` · "
        f"object {artifacts['object_bytes']:,} B `{artifacts['object_sha256'][:16]}…` · "
        f"binary {artifacts['binary_bytes']:,} B `{artifacts['binary_sha256'][:16]}…`",
        "",
        "## Workload B · Persistent LSP latency",
        "",
        "P50/P95/P99 are computed from the measured samples across persistent "
        "stdio sessions. Each cold session first performs a zero-hit full-repo "
        "`workspace/symbol` query, exact declaration probes for the first, middle, "
        "and last generated packages, then a capped high-hit query. `startup` spans "
        "process spawn through those responses.",
        "",
        "| Query | Samples | P50 ms | P95 ms | P99 ms |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for row in metrics["b_lsp_latency"]:
        lines.append(
            f"| `{row['query']}` | {row['samples']} | {format_number(row['p50_ms'])} | "
            f"{format_number(row['p95_ms'])} | {format_number(row['p99_ms'])} |"
        )
    lines += [
        "",
        "## Workload B · CLI agent queries",
        "",
        "| Query | Median wall ms | JSON bytes | SHA-256 |",
        "| --- | ---: | ---: | --- |",
    ]
    for row in metrics["b_agent_query"]:
        lines.append(
            f"| `{row['query']}` | {format_number(row['wall_ms']['median'])} | "
            f"{row['json_bytes']['median']:,} | `{row['json_sha256'][:16]}…` |"
        )
    assertions = json.dumps(report["verification"]["lsp_assertions"], sort_keys=True)
    lines += [
        "",
        "## Verification",
        "",
        f"- Stage-1 artifacts byte-identical across measured rounds: "
        f"`{str(stage1['deterministic_artifacts']).lower()}`",
        f"- Agent-query JSON deterministic across measured rounds: "
        f"`{str(report['verification']['agent_query_json_deterministic']).lower()}`",
        f"- LSP assertions: `{assertions}`",
        f"- The cold zero-hit `workspace/symbol` query `{workspace['low_hit_query']}` "
        f"returned no matches within its `{workspace['low_hit_budget_ms']} ms` budget.",
        f"- Exact `workspace/symbol` probes resolved declarations in "
        f"{workspace['workspace_symbol_package_coverage_count']} packages spanning the "
        "first, middle, and last generated package files, with matching URIs.",
        "- A clean `textDocument/didOpen` produced an empty diagnostics array.",
        "- Completion contained `total` and `count`; definition resolved to the "
        "exact declaration; hover returned non-empty contents.",
        "",
        "## Provenance",
        "",
        "```json",
        json.dumps(meta, indent=2, sort_keys=True),
        "```",
        "",
        f"Report JSON SHA-256 `{json_sha256}`",
        "",
    ]
    return "\n".join(lines)


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


@contextmanager
def report_lock(out_dir: Path, *, create: bool = False):
    if create:
        out_dir.mkdir(parents=True, exist_ok=True)
    require(out_dir.is_dir(), f"output directory not found: {out_dir}")
    lock_path = out_dir / REPORT_LOCK_NAME
    with lock_path.open("a+b") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_optional(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _restore_optional(path: Path, data: bytes | None) -> None:
    if data is None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    else:
        atomic_write(path, data)


def publish(report: dict, out_dir: Path) -> tuple[Path, Path]:
    require(report.get("schema_version") == "1.0", "unsupported report schema")
    require(report.get("suite") == SUITE_NAME, "report belongs to another suite")
    json_data = (json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    json_sha256 = sha256_bytes(json_data)
    markdown = render_markdown(report, json_sha256).encode()
    json_path = out_dir / "results.json"
    markdown_path = out_dir / "results.md"
    with report_lock(out_dir, create=True):
        previous_json = _read_optional(json_path)
        previous_markdown = _read_optional(markdown_path)
        try:
            atomic_write(json_path, json_data)
            atomic_write(markdown_path, markdown)
        except BaseException:
            try:
                _restore_optional(markdown_path, previous_markdown)
            except BaseException:
                pass
            try:
                _restore_optional(json_path, previous_json)
            except BaseException:
                pass
            raise
    return json_path, markdown_path


def verify_sync(directory: Path) -> None:
    json_path = directory / "results.json"
    markdown_path = directory / "results.md"
    with report_lock(directory):
        require(json_path.is_file(), f"missing {json_path}")
        require(markdown_path.is_file(), f"missing {markdown_path}")
        json_data = json_path.read_bytes()
        markdown_data = markdown_path.read_bytes()
        try:
            report = json.loads(json_data)
        except json.JSONDecodeError as error:
            raise ValueError(f"invalid results.json: {error}") from error
        require(isinstance(report, dict), "results.json must contain an object")
        require(report.get("schema_version") == "1.0",
                "results.json has an unsupported schema_version")
        require(report.get("suite") == SUITE_NAME, "results.json belongs to another suite")
        expected = render_markdown(report, sha256_bytes(json_data)).encode("utf-8")
        require(
            markdown_data == expected,
            "results.md is not the deterministic render of results.json",
        )


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive integer") from None
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def package_count(value: str) -> int:
    number = positive_int(value)
    if number < 2:
        raise argparse.ArgumentTypeError("expected at least 2 packages")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keelc", type=Path, help="path to keelc")
    parser.add_argument(
        "--packages",
        type=package_count,
        default=FULL_PACKAGES,
        help=f"generated workspace package count (default: {FULL_PACKAGES})",
    )
    parser.add_argument(
        "--rounds",
        type=positive_int,
        default=3,
        help="measured rounds (default: 3)",
    )
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="one round with a small Stage-1 entry and 30-package workspace",
    )
    parser.add_argument(
        "--verify-sync",
        action="store_true",
        help="verify results.json and results.md are in sync without running benchmarks",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        help="output directory for results.json and results.md (default: benchmark folder)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir = (args.out_dir or SUITE).resolve()
    if args.verify_sync:
        verify_sync(out_dir)
        print(f"B13 reports are in sync in {out_dir}")
        return 0
    keelc = (args.keelc or default_keelc()).resolve()
    require(keelc.is_file() and os.access(keelc, os.X_OK), f"keelc not found: {keelc}")
    rounds = 1 if args.smoke else args.rounds
    warmup = 0 if args.smoke else 1
    packages = SMOKE_PACKAGES if args.smoke else args.packages
    require(packages >= 2, "--packages must be >= 2")
    print(
        f"B13 suite: rounds={rounds} warmup={warmup} smoke={args.smoke} "
        f"packages={packages} keelc={keelc}",
        file=sys.stderr,
        flush=True,
    )
    report = execution_report(
        keelc,
        packages=packages,
        rounds=rounds,
        warmup=warmup,
        smoke=args.smoke,
    )
    json_path, markdown_path = publish(report, out_dir)
    print(f"wrote {json_path}")
    print(f"wrote {markdown_path}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, FileNotFoundError, OSError, subprocess.SubprocessError) as error:
        print(f"b13 benchmark failed: {error}", file=sys.stderr)
        sys.exit(1)
