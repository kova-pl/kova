#!/usr/bin/env python3
"""Measure WebAssembly startup and execution under Node.js V8 and Wasmtime."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

SUITE = Path(__file__).resolve().parent
ROOT = SUITE.parent.parent
HOST = SUITE / "host_v8.mjs"
JS_COMPUTE = SUITE / "js" / "compute.mjs"

KEEL_TARGET = "wasm32-wasip2"
RUST_TARGET = "wasm32-wasip1"

B_FULL_ITERATIONS = 2_000
B_SMOKE_ITERATIONS = B_FULL_ITERATIONS // 20
C_FULL_ITERATIONS = 500_000
C_SMOKE_ITERATIONS = 20_000
MATH_TOLERANCE = 1e-9

KEEL_PROFILES = (("keel-o3", "-O3"), ("keel-oz", "-Oz"))
RUST_PROFILES = (("rust-o3", "3"), ("rust-oz", "z"))
WASM_PROFILES = tuple(profile for profile, _ in KEEL_PROFILES) + tuple(
    profile for profile, _ in RUST_PROFILES
)
PROFILE_LABELS = {
    "keel-o3": "Keel -O3",
    "keel-oz": "Keel -Oz",
    "rust-o3": "Rust opt-level=3",
    "rust-oz": "Rust opt-level=z",
    "js-v8": "Native JS (V8)",
}


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def run_capture(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 300,
) -> str:
    try:
        proc = subprocess.run(
            args,
            cwd=cwd,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except OSError as error:
        raise ValueError(f"cannot execute {' '.join(args)}: {error}") from error
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"command timed out after {timeout}s: {' '.join(args)}") from error
    if proc.returncode != 0:
        raise ValueError(
            f"{' '.join(args)} exited {proc.returncode}\n"
            f"{proc.stdout[-4000:]}{proc.stderr[-8000:]}"
        )
    return proc.stdout


def parse_json_output(output: str, args: list[str]) -> dict:
    output = output.strip()
    try:
        value = json.loads(output)
    except json.JSONDecodeError as error:
        raise ValueError(f"invalid JSON from {' '.join(args)}: {output[-2000:]}") from error
    require(isinstance(value, dict), f"expected a JSON object from {' '.join(args)}")
    return value


def run_json(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 300,
) -> dict:
    return parse_json_output(run_capture(args, cwd=cwd, env=env, timeout=timeout), args)


def sha256_file(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git_value(*args: str) -> str:
    try:
        return run_capture(["git", "-C", str(ROOT), *args], timeout=30).strip()
    except ValueError:
        return ""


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


def wasm_runtime_archive(keelc: Path) -> Path:
    compiler_dir = keelc.resolve().parent
    search_dirs = (compiler_dir, compiler_dir.parent / "lib")
    for name in ("libkeel_rt_wasip2.a", "libkeel_rt.a"):
        for directory in search_dirs:
            candidate = directory / name
            if candidate.is_file():
                return candidate
    raise FileNotFoundError(
        f"no libkeel_rt_wasip2.a or libkeel_rt.a found beside {keelc} "
        f"or in {compiler_dir.parent / 'lib'}"
    )


def build_environment(work: Path) -> dict[str, str]:
    return {
        **os.environ,
        "LC_ALL": "C",
        "TMPDIR": str(work),
        "TMP": str(work),
        "TEMP": str(work),
        "KEEL_GLOBAL_CACHE_DIR": str(work / "keel-cache"),
        "KEEL_LOCAL_CACHE_DIR": str(work / "keel-local-cache"),
    }


def node_environment() -> dict[str, str]:
    environment = os.environ.copy()
    for name in ("NODE_V8_COVERAGE", "NODE_COMPILE_CACHE"):
        environment.pop(name, None)
    return environment


def cpu_name() -> str:
    if platform.system() == "Darwin":
        try:
            return run_capture(["sysctl", "-n", "machdep.cpu.brand_string"], timeout=30).strip()
        except ValueError:
            pass
    if platform.system() == "Linux":
        try:
            for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip()
        except OSError:
            pass
    return platform.processor() or platform.machine() or "unknown"


def memory_bytes() -> int:
    if platform.system() == "Darwin":
        try:
            return int(run_capture(["sysctl", "-n", "hw.memsize"], timeout=30).strip())
        except (ValueError, TypeError):
            pass
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (AttributeError, OSError, ValueError):
        return 0


def optional_tool(name: str) -> dict:
    path = shutil.which(name)
    if path is None:
        return {
            "available": False,
            "status": "skipped",
            "reason": f"{name} not found in PATH",
        }
    try:
        version = run_capture([path, "--version"], timeout=30).strip().splitlines()[0]
        return {
            "available": True,
            "status": "available",
            "path": path,
            "version": version,
        }
    except (ValueError, IndexError) as error:
        return {
            "available": True,
            "status": "probe_failed",
            "path": path,
            "reason": str(error),
        }


def toolchain_provenance(keelc: Path) -> dict:
    node_env = node_environment()
    node_version = run_capture(["node", "--version"], env=node_env, timeout=30).strip()
    v8_version = run_capture(
        ["node", "-p", "process.versions.v8"],
        env=node_env,
        timeout=30,
    ).strip()
    rustc_version = run_capture(["rustc", "--version"], timeout=30).strip()
    try:
        keelc_version = run_capture([str(keelc), "--version"], timeout=30).strip()
    except ValueError:
        keelc_version = "version command unavailable"
    return {
        "keelc": {
            "path": str(keelc),
            "sha256": sha256_file(keelc),
            "version": keelc_version,
            "target": KEEL_TARGET,
        },
        "node": {
            "path": shutil.which("node") or "node",
            "version": node_version,
            "v8": v8_version,
        },
        "rustc": {
            "path": shutil.which("rustc") or "rustc",
            "version": rustc_version,
            "target": RUST_TARGET,
        },
        "wasmtime": optional_tool("wasmtime"),
        "tinygo": optional_tool("tinygo"),
    }


def build_artifacts(keelc: Path, work: Path) -> dict[str, dict[str, Path]]:
    env = build_environment(work)
    artifacts: dict[str, dict[str, Path]] = {}
    for profile, optimization in KEEL_PROFILES:
        artifacts[profile] = {}
        for artifact in ("minimal", "compute"):
            source = SUITE / "keel" / f"{artifact}.keel"
            output = work / f"{profile}-{artifact}.wasm"
            print(f"B11 build {profile} {artifact}", file=sys.stderr, flush=True)
            run_capture(
                [
                    str(keelc),
                    "build",
                    str(source),
                    f"--target={KEEL_TARGET}",
                    "--wasm-chunks=single",
                    optimization,
                    "-o",
                    str(output),
                ],
                cwd=work,
                env=env,
                timeout=300,
            )
            require(output.is_file() and output.stat().st_size > 0, f"{profile} {artifact} produced no WASM")
            artifacts[profile][artifact] = output
    for profile, optimization in RUST_PROFILES:
        artifacts[profile] = {}
        for artifact in ("minimal", "compute"):
            source = SUITE / "rust" / f"{artifact}.rs"
            output = work / f"{profile}-{artifact}.wasm"
            print(f"B11 build {profile} {artifact}", file=sys.stderr, flush=True)
            run_capture(
                [
                    "rustc",
                    "--target",
                    RUST_TARGET,
                    "-C",
                    f"opt-level={optimization}",
                    "-C",
                    "strip=symbols",
                    "--crate-type=cdylib",
                    "-C",
                    "panic=abort",
                    "-C",
                    "link-arg=--no-entry",
                    str(source),
                    "-o",
                    str(output),
                ],
                cwd=work,
                env=env,
                timeout=300,
            )
            require(output.is_file() and output.stat().st_size > 0, f"{profile} {artifact} produced no WASM")
            artifacts[profile][artifact] = output
    return artifacts


def metric(values: list[float]) -> dict:
    require(values, "metric requires at least one sample")
    return {
        "median": statistics.median(values),
        "min": min(values),
        "max": max(values),
        "rounds": values,
    }


def cold_host_sample(path: Path, minimal: bool) -> dict:
    args = ["node", str(HOST), "--mode", "cold", "--module", str(path)]
    if minimal:
        args.extend(["--probe-export", "run"])
    started = time.perf_counter()
    output = run_capture(args, env=node_environment(), timeout=180)
    wall_ms = (time.perf_counter() - started) * 1000.0
    result = parse_json_output(output, args)
    require(result.get("imports") == [], f"{path.name} unexpectedly imports host functions")
    if minimal:
        require(result.get("probe") == "42", f"{path.name} minimal kernel did not return 42")
    return {
        "read_ms": float(result["read_ms"]),
        "compile_ms": float(result["compile_ms"]),
        "instantiate_ms": float(result["instantiate_ms"]),
        "total_ms": float(result["total_ms"]),
        "subprocess_wall_ms": wall_ms,
    }


def measure_cold(artifacts: dict[str, dict[str, Path]], rounds: int, warmup: int) -> list[dict]:
    rows = []
    for artifact in ("minimal", "compute"):
        for profile in WASM_PROFILES:
            path = artifacts[profile][artifact]
            data = path.read_bytes()
            for _ in range(warmup):
                cold_host_sample(path, artifact == "minimal")
            print(f"B11 cold {profile} {artifact}", file=sys.stderr, flush=True)
            samples = [cold_host_sample(path, artifact == "minimal") for _ in range(rounds)]
            rows.append(
                {
                    "profile": profile,
                    "artifact": artifact,
                    "raw_bytes": len(data),
                    "gzip_bytes": len(gzip.compress(data, compresslevel=9, mtime=0)),
                    "cold_compile_ms": metric([sample["compile_ms"] for sample in samples]),
                    "cold_instantiate_ms": metric([sample["instantiate_ms"] for sample in samples]),
                    "cold_compile_instantiate_ms": metric(
                        [sample["compile_ms"] + sample["instantiate_ms"] for sample in samples]
                    ),
                    "cold_total_ms": metric([sample["total_ms"] for sample in samples]),
                    "subprocess_wall_ms": metric([sample["subprocess_wall_ms"] for sample in samples]),
                }
            )
    return rows


def execution_samples(
    profile: str,
    artifacts: dict[str, dict[str, Path]],
    workload: str,
    iterations: int,
    rounds: int,
    warmup: int,
) -> dict:
    common = [
        "--workload",
        workload,
        "--iterations",
        str(iterations),
        "--rounds",
        str(rounds),
        "--warmup",
        str(warmup),
    ]
    if profile == "js-v8":
        return run_json(
            ["node", str(HOST), "--mode", "native-run", "--module", str(JS_COMPUTE), *common],
            env=node_environment(),
            timeout=300,
        )
    export = "compute" if workload == "b" else "math_kernel"
    return run_json(
        [
            "node",
            str(HOST),
            "--mode",
            "wasm-run",
            "--module",
            str(artifacts[profile]["compute"]),
            "--export",
            export,
            *common,
        ],
        env=node_environment(),
        timeout=300,
    )


def measure_execution(
    workload: str,
    iterations: int,
    rounds: int,
    warmup: int,
    artifacts: dict[str, dict[str, Path]],
) -> list[dict]:
    rows = []
    for profile in (*WASM_PROFILES, "js-v8"):
        print(f"B11 execute {workload} {profile}", file=sys.stderr, flush=True)
        result = execution_samples(profile, artifacts, workload, iterations, rounds, warmup)
        samples = result.get("samples")
        require(isinstance(samples, list) and len(samples) == rounds, f"{profile} returned wrong sample count")
        row = execution_row(profile, "node-v8", workload, iterations, samples, "execution_ms")
        if profile == "js-v8":
            script = JS_COMPUTE.read_bytes()
            row["script_raw_bytes"] = len(script)
            row["script_gzip_bytes"] = len(gzip.compress(script, compresslevel=9, mtime=0))
        rows.append(row)
    return rows


def execution_row(
    profile: str, runtime: str, workload: str, iterations: int, samples: list[dict], timing: str
) -> dict:
    label = f"{runtime} {profile}"
    values = [sample["value"] for sample in samples]
    if workload == "b":
        require(
            all(isinstance(value, str) and re.fullmatch(r"[-+]?[0-9]+", value) for value in values),
            f"{label} workload B did not return a single signed integer",
        )
        values = [str(int(value)) for value in values]
    else:
        require(
            all(isinstance(value, (int, float)) and math.isfinite(value) for value in values),
            f"{label} workload C did not return a finite binary64 value",
        )
    require(all(value == values[0] for value in values), f"{label} rounds disagree on workload {workload}")
    durations = [float(sample[timing]) for sample in samples]
    return {
        "profile": profile,
        "runtime": runtime,
        "iterations": iterations,
        timing: metric(durations),
        "iterations_per_second": metric([iterations * 1000.0 / max(ms, 1e-9) for ms in durations]),
        "checksum" if workload == "b" else "value": values[0],
    }


def verify_parity(b_rows: list[dict], c_rows: list[dict]) -> dict:
    b_checksum = b_rows[0]["checksum"]
    mismatches = [
        {"profile": row["profile"], "checksum": row["checksum"]}
        for row in b_rows
        if row["checksum"] != b_checksum
    ]
    require(not mismatches, f"workload B checksum mismatch: {mismatches}")

    reference = c_rows[0]
    reference_value = reference["value"]
    tolerance = MATH_TOLERANCE * max(1.0, abs(reference_value))
    c_results = []
    max_abs_error = 0.0
    max_relative_error = 0.0
    bit_exact = True
    reference_bits = struct.pack(">d", reference_value)
    for row in c_rows:
        difference = abs(row["value"] - reference_value)
        relative = difference / max(1.0, abs(reference_value))
        max_abs_error = max(max_abs_error, difference)
        max_relative_error = max(max_relative_error, relative)
        exact = struct.pack(">d", row["value"]) == reference_bits
        bit_exact = bit_exact and exact
        c_results.append(
            {
                "profile": row["profile"],
                "value": row["value"],
                "abs_error": difference,
                "relative_error": relative,
                "bit_exact": exact,
            }
        )
        require(
            difference <= tolerance,
            f"workload C mismatch for {row['profile']}: |{row['value']} - {reference_value}| > {tolerance}",
        )
    return {
        "workload_b": {
            "checksum": b_checksum,
            "exact_parity": True,
            "profiles": [row["profile"] for row in b_rows],
        },
        "workload_c": {
            "reference_profile": reference["profile"],
            "reference_value": reference_value,
            "tolerance_abs": tolerance,
            "tolerance_relative": MATH_TOLERANCE,
            "max_abs_error": max_abs_error,
            "max_relative_error": max_relative_error,
            "bit_exact": bit_exact,
            "profiles": c_results,
        },
    }


def wasmtime_sample(cli: str, module: Path, export: str, *arguments: str) -> dict:
    args = [cli, "run", "-C", "cache=n", "--invoke", export, str(module), *arguments]
    started = time.perf_counter()
    output = run_capture(args, timeout=180)
    wall_ms = (time.perf_counter() - started) * 1000.0
    value = output.strip()
    if export == "math_kernel":
        try:
            value = float(value)
        except ValueError as error:
            raise ValueError(f"wasmtime {module.name} returned invalid binary64 output: {value!r}") from error
        require(math.isfinite(value), f"wasmtime {module.name} returned non-finite binary64 output")
    return {"value": value, "subprocess_wall_ms": wall_ms}


def measure_wasmtime(
    tool: dict,
    artifacts: dict[str, dict[str, Path]],
    rounds: int,
    warmup: int,
    b_reference: dict,
    c_reference: dict,
) -> dict:
    if not tool["available"]:
        return {"status": "skipped", "reason": tool["reason"]}
    require(tool["status"] == "available", tool.get("reason", "Wasmtime version probe failed"))
    cli = tool["path"]
    a_rows, b_rows, c_rows = [], [], []
    timing = "subprocess_wall_ms"
    for profile in WASM_PROFILES:
        print(f"B11 Wasmtime {profile}", file=sys.stderr, flush=True)
        for artifact, export, args, expected in (
            ("minimal", "run", (), "42"),
            ("compute", "math_kernel", ("0",), 0.0),
        ):
            samples = [
                wasmtime_sample(cli, artifacts[profile][artifact], export, *args)
                for _ in range(warmup + rounds)
            ]
            require(
                all(sample["value"] == expected for sample in samples),
                f"wasmtime {profile} {artifact} cold probe did not return {expected}",
            )
            a_rows.append({
                "profile": profile,
                "artifact": artifact,
                timing: metric([sample[timing] for sample in samples[warmup:]]),
            })
        for workload, export, reference, rows in (
            ("b", "compute", b_reference, b_rows),
            ("c", "math_kernel", c_reference, c_rows),
        ):
            iterations = reference["iterations"]
            samples = [
                wasmtime_sample(cli, artifacts[profile]["compute"], export, str(iterations))
                for _ in range(warmup + rounds)
            ]
            rows.append(execution_row(profile, "wasmtime", workload, iterations, samples[warmup:], timing))
    # V8 has already verified all four modules and the native JS reference.
    parity = verify_parity([b_reference, *b_rows], [c_reference, *c_rows])
    parity["workload_b"]["profiles"] = parity["workload_b"]["profiles"][1:]
    parity["workload_c"]["profiles"] = parity["workload_c"]["profiles"][1:]
    return {
        "status": "ok",
        "reference_runtime": "node-v8",
        "timing_scope": "Fresh CLI subprocess with compilation cache disabled",
        "metrics": {
            "a_cold_start": a_rows,
            "b_crypto_automata": b_rows,
            "c_math_kernel": c_rows,
        },
        "verification": parity,
    }


def provenance(
    keelc: Path,
    toolchains: dict,
    rounds: int,
    warmup: int,
    smoke: bool,
) -> dict:
    runtime_archive = wasm_runtime_archive(keelc)
    return {
        "git_head_sha": git_value("rev-parse", "HEAD"),
        "git_dirty": bool(git_value("status", "--porcelain", "--untracked-files=normal")),
        "keelc_sha256": sha256_file(keelc),
        "libkeel_rt_sha256": sha256_file(runtime_archive),
        "platform": platform.platform(),
        "cpu": cpu_name(),
        "logical_cpus": os.cpu_count() or 1,
        "memory_bytes": memory_bytes(),
        "rounds": rounds,
        "warmup": warmup,
        "smoke": smoke,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        "toolchains": toolchains,
        "libkeel_rt_archive": runtime_archive.name,
    }


def format_number(value: float, digits: int = 3) -> str:
    return f"{value:,.{digits}f}"


def format_throughput(value: float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:,.2f} M/s"
    if value >= 1_000:
        return f"{value / 1_000:,.2f} k/s"
    return f"{value:,.1f}/s"


def render_markdown(report: dict, json_sha256: str) -> str:
    meta = report["provenance"]
    metrics = report["metrics"]
    verification = report["verification"]
    lines = [
        "# B11 · WASM runtime execution and cold instantiation",
        "",
        f"{meta['cpu']} · {meta['logical_cpus']} logical CPUs · "
        f"{meta['memory_bytes'] // 1024**3} GiB RAM · {meta['platform']}",
        f"{meta['warmup']} warmup and {meta['rounds']} measured rounds per profile. "
        "Tables show medians of per-round measurements.",
        "",
        f"- Keel target `{KEEL_TARGET}` · Rust target `{RUST_TARGET}` · `{meta['libkeel_rt_archive']}`",
        f"- {meta['toolchains']['node']['version']} (V8 {meta['toolchains']['node']['v8']}) · "
        f"{meta['toolchains']['rustc']['version']}",
        "",
        "## Workload A · Cold compile + instantiate",
        "",
        "| Profile | Artifact | Compile+instantiate ms | Compile ms | Instantiate ms | Raw bytes | Gzip bytes |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in metrics["a_cold_start"]:
        lines.append(
            "| "
            + " | ".join(
                [
                    PROFILE_LABELS[row["profile"]],
                    row["artifact"],
                    format_number(row["cold_compile_instantiate_ms"]["median"]),
                    format_number(row["cold_compile_ms"]["median"]),
                    format_number(row["cold_instantiate_ms"]["median"]),
                    f"{row['raw_bytes']:,}",
                    f"{row['gzip_bytes']:,}",
                ]
            )
            + " |"
        )
    lines.extend(
        [
            "",
            "## Workload B · SHA-256 + Thompson NFA + integer recurrence",
            "",
            "| Profile | Iterations | Median ms | Throughput | Exact 64-bit checksum |",
            "| --- | ---: | ---: | ---: | --- |",
        ]
    )
    for row in metrics["b_crypto_automata"]:
        lines.append(
            "| "
            + " | ".join(
                [
                    PROFILE_LABELS[row["profile"]],
                    f"{row['iterations']:,}",
                    format_number(row["execution_ms"]["median"]),
                    format_throughput(row["iterations_per_second"]["median"]),
                    row["checksum"],
                ]
            )
            + " |"
        )
    lines.extend(
        [
            "",
            "## Workload C · Binary64 math kernel",
            "",
            "| Profile | Iterations | Median ms | Throughput | Deterministic result | Rel. error |",
            "| --- | ---: | ---: | ---: | --- | ---: |",
        ]
    )
    c_errors = {
        item["profile"]: item["relative_error"]
        for item in verification["workload_c"]["profiles"]
    }
    for row in metrics["c_math_kernel"]:
        lines.append(
            "| "
            + " | ".join(
                [
                    PROFILE_LABELS[row["profile"]],
                    f"{row['iterations']:,}",
                    format_number(row["execution_ms"]["median"]),
                    format_throughput(row["iterations_per_second"]["median"]),
                    format(row["value"], ".17g"),
                    f"{c_errors[row['profile']]:.3e}",
                ]
            )
            + " |"
        )
    b = verification["workload_b"]
    c = verification["workload_c"]
    lines.extend(
        [
            "",
            "## Verification",
            "",
            f"- Workload B exact parity across {len(b['profiles'])} profiles: `{b['checksum']}`",
            f"- Workload C reference `{c['reference_profile']}` = `{c['reference_value']:.17g}`; "
            f"max relative error `{c['max_relative_error']:.3e}` "
            f"(limit `{c['tolerance_relative']:.1e}`), bit-exact `{str(c['bit_exact']).lower()}`",
        ]
    )
    optional = report["optional_engines"]
    if "wasmtime" in report:
        lines.append(f"- Optional engine: tinygo `{optional['tinygo']['status']}`")
        lines.extend(render_wasmtime(report["wasmtime"], metrics["a_cold_start"]))
    else:
        lines.append(f"- Optional engines: wasmtime `{optional['wasmtime']['status']}`, "
                     f"tinygo `{optional['tinygo']['status']}`")
    lines.extend(
        [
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
    )
    return "\n".join(lines)


def render_wasmtime(comparison: dict, v8_cold: list[dict]) -> list[str]:
    lines = ["", "## Wasmtime", ""]
    if comparison["status"] == "skipped":
        return [*lines, f"Skipped: {comparison['reason']}"]

    metrics = comparison["metrics"]
    lines.extend([
        "Each Wasmtime sample includes process startup, compilation, instantiation, and invocation. "
        "The Wasmtime compilation cache is disabled. The V8 workload B and C tables show in-process execution.",
        "",
        "| Profile | Artifact | Wasmtime cold invocation ms | V8 cold subprocess ms |",
        "| --- | --- | ---: | ---: |",
    ])
    v8_wall = {(row["profile"], row["artifact"]): row["subprocess_wall_ms"]["median"] for row in v8_cold}
    for row in metrics["a_cold_start"]:
        profile, artifact = row["profile"], row["artifact"]
        lines.append(
            f"| {PROFILE_LABELS[profile]} | {artifact} | "
            f"{format_number(row['subprocess_wall_ms']['median'])} | "
            f"{format_number(v8_wall[profile, artifact])} |"
        )

    verification = comparison["verification"]
    c_errors = {row["profile"]: row["relative_error"] for row in verification["workload_c"]["profiles"]}
    lines.extend([
        "",
        "| Workload | Profile | Iterations | Invocation ms | Throughput | Result | Rel. error vs V8 |",
        "| --- | --- | ---: | ---: | ---: | --- | ---: |",
    ])
    for workload, key in (("B", "b_crypto_automata"), ("C", "c_math_kernel")):
        for row in metrics[key]:
            result = row["checksum"] if workload == "B" else format(row["value"], ".17g")
            error = "Exact" if workload == "B" else f"{c_errors[row['profile']]:.3e}"
            lines.append(
                f"| {workload} | {PROFILE_LABELS[row['profile']]} | {row['iterations']:,} | "
                f"{format_number(row['subprocess_wall_ms']['median'])} | "
                f"{format_throughput(row['iterations_per_second']['median'])} | `{result}` | {error} |"
            )
    return lines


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
def report_lock(directory: Path, mode: int):
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, mode)
        yield
    finally:
        os.close(descriptor)


def publish(report: dict, out_dir: Path) -> tuple[Path, Path]:
    json_data = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode()
    json_sha256 = sha256_bytes(json_data)
    markdown = render_markdown(report, json_sha256).encode()
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "results.json"
    markdown_path = out_dir / "results.md"
    with report_lock(out_dir, fcntl.LOCK_EX), tempfile.TemporaryDirectory(
        dir=out_dir, prefix=".b11-results-"
    ) as staging:
        staged_json = Path(staging) / json_path.name
        staged_markdown = Path(staging) / markdown_path.name
        for path, data in ((staged_json, json_data), (staged_markdown, markdown)):
            with path.open("wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
        backup = Path(staging) / "previous.json"
        if json_path.exists():
            os.link(json_path, backup)
        staged_json.replace(json_path)
        try:
            staged_markdown.replace(markdown_path)
        except OSError:
            if backup.exists():
                backup.replace(json_path)
            else:
                json_path.unlink(missing_ok=True)
            raise
    return json_path, markdown_path


def verify_sync(directory: Path) -> None:
    json_path = directory / "results.json"
    markdown_path = directory / "results.md"
    require(json_path.is_file(), f"missing {json_path}")
    require(markdown_path.is_file(), f"missing {markdown_path}")
    with report_lock(directory, fcntl.LOCK_SH):
        json_data = json_path.read_bytes()
        markdown_data = markdown_path.read_bytes()
    try:
        markdown_data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"results.md is not valid UTF-8: {error}") from error
    try:
        report = json.loads(json_data)
    except json.JSONDecodeError as error:
        raise ValueError(f"invalid results.json: {error}") from error
    require(isinstance(report, dict), "results.json must contain an object")
    require(report.get("schema_version") == "1.0", "results.json has an unsupported schema_version")
    require(report.get("suite") == "b11_wasm_runtime", "results.json belongs to another suite")
    expected_markdown = render_markdown(report, sha256_bytes(json_data)).encode("utf-8")
    require(
        markdown_data == expected_markdown,
        "results.md does not match the deterministic render of results.json",
    )


def execution_report(
    keelc: Path,
    rounds: int,
    warmup: int,
    smoke: bool,
) -> dict:
    toolchains = toolchain_provenance(keelc)
    b_iterations = B_SMOKE_ITERATIONS if smoke else B_FULL_ITERATIONS
    c_iterations = C_SMOKE_ITERATIONS if smoke else C_FULL_ITERATIONS
    with tempfile.TemporaryDirectory(prefix="b11-wasm-runtime-") as temporary:
        work = Path(temporary)
        artifacts = build_artifacts(keelc, work)
        a_rows = measure_cold(artifacts, rounds, warmup)
        b_rows = measure_execution("b", b_iterations, rounds, warmup, artifacts)
        c_rows = measure_execution("c", c_iterations, rounds, warmup, artifacts)
        verification = verify_parity(b_rows, c_rows)
        wasmtime = measure_wasmtime(toolchains["wasmtime"], artifacts, rounds, warmup, b_rows[0], c_rows[0])
    tinygo = toolchains["tinygo"]
    return {
        "schema_version": "1.0",
        "suite": "b11_wasm_runtime",
        "provenance": provenance(keelc, toolchains, rounds, warmup, smoke),
        "workloads": {
            "a_cold_start": {
                "description": "Fresh Node.js subprocess WebAssembly.compile + WebAssembly.instantiate",
                "artifacts": ["minimal", "compute"],
            },
            "b_crypto_automata": {
                "description": "SHA-256 chain, Thompson NFA membership, wrapping 64-bit recurrence",
                "iterations": b_iterations,
            },
            "c_math_kernel": {
                "description": "Binary64 sin/cos/exp/log/sqrt/pow accumulation through rt_wasm_math.c",
                "iterations": c_iterations,
                "tolerance_relative": MATH_TOLERANCE,
            },
        },
        "metrics": {
            "a_cold_start": a_rows,
            "b_crypto_automata": b_rows,
            "c_math_kernel": c_rows,
        },
        "verification": verification,
        "wasmtime": wasmtime,
        "optional_engines": {
            "tinygo": {
                "status": "detected" if tinygo.get("available") else "skipped",
                "reason": tinygo.get("reason", "optional TinyGo comparison not selected"),
                "version": tinygo.get("version"),
            },
        },
    }


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a positive integer") from None
    if number < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keelc", type=Path, help="path to keelc")
    parser.add_argument("--rounds", type=positive_int, default=3, help="measured rounds per profile (default: 3)")
    parser.add_argument("--smoke", action="store_true", help="one round with 20x reduced workload iterations")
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
        print(f"B11 reports are in sync in {out_dir}")
        return 0
    keelc = (args.keelc or default_keelc()).resolve()
    require(keelc.is_file(), f"keelc not found: {keelc}")
    rounds = 1 if args.smoke else args.rounds
    warmup = 0 if args.smoke else 1
    print(
        f"B11 suite: rounds={rounds} warmup={warmup} smoke={args.smoke} keelc={keelc}",
        file=sys.stderr,
        flush=True,
    )
    report = execution_report(keelc, rounds, warmup, args.smoke)
    json_path, markdown_path = publish(report, out_dir)
    print(f"wrote {json_path}")
    print(f"wrote {markdown_path}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, FileNotFoundError) as error:
        print(f"b11 benchmark failed: {error}", file=sys.stderr)
        sys.exit(1)
