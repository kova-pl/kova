#!/usr/bin/env python3
"""Measure incremental builds of equivalent Keel, Go and Rust monorepos."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

if __package__:
    from . import generators
else:
    import generators

SUITE = Path(__file__).resolve().parent
REPO_ROOT = Path(__file__).resolve().parents[2]
ROOT = REPO_ROOT
SCENARIOS = ("cold_build", "leaf_body_edit", "root_interface_edit", "worktree2_cold")
PROFILES = {"keel": "keel", "go": "go", "cargo_check": "rust", "cargo_build": "rust"}
RUNTIME_PROFILES = ("keel", "go", "cargo_build")
KEEL_TIMINGS = (
    "project_resolve_us", "load_lex_us", "parse_collect_us", "comptime_us",
    "sema_emit_kir_us", "kir_deserialize_us", "llvm_lower_us", "llvm_codegen_us",
    "lld_link_us", "cgu_hits", "cgu_total", "cgu_misses",
    "frontend_whole_hits", "frontend_patch_hits", "frontend_package_hits",
    "frontend_package_misses", "frontend_invalidations", "total_us",
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kova", type=Path, help="path to a prebuilt Kova compiler")
    parser.add_argument("--packages", type=int, default=500, help="package count (default: 500)")
    parser.add_argument("--rounds", type=int, default=3, help="measured rounds (default: 3)")
    parser.add_argument("--smoke", action="store_true", help="20 packages, one round, zero warmups")
    parser.add_argument("--verify-sync", action="store_true", help="verify the existing report pair")
    parser.add_argument("--out-dir", type=Path, default=SUITE, help="directory for the report pair")
    args = parser.parse_args(argv)
    if args.packages < 2:
        parser.error("--packages must be at least 2")
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    args.warmup = 1
    if args.smoke:
        args.packages, args.rounds, args.warmup = 20, 1, 0
    return args


def compiler_candidates() -> tuple[Path, ...]:
    candidates = []
    kova_bin = os.environ.get("KOVA_BIN")
    if kova_bin:
        candidates.append(Path(kova_bin).expanduser())
    roots = [REPO_ROOT]
    external_root = os.environ.get("KOVA_ROOT") or os.environ.get("KEEL_ROOT")
    if external_root:
        roots.append(Path(external_root).expanduser())
    for root in roots:
        candidates.extend((
            root / "build/kova",
            root / "build/macos-arm64-release/kova",
        ))
    return tuple(candidates)


def compiler_path(explicit: Path | None) -> Path:
    candidates = (explicit,) if explicit else compiler_candidates()
    for candidate in candidates:
        candidate = candidate.expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    raise FileNotFoundError(f"Keel compiler unavailable ({explicit or 'pass --kova'})")


def runtime_archive(kova: Path) -> Path:
    for directory in (kova.parent.parent / "lib", kova.parent):
        archive = directory / "libkova_rt.a"
        if archive.is_file():
            return archive
    raise FileNotFoundError(f"libkova_rt.a unavailable beside {kova} or in its install prefix")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def command(
    args: list[str], *, cwd: Path, env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(
            f"{' '.join(args)} exited {result.returncode} in {cwd}\n"
            f"{result.stdout[-4000:]}{result.stderr[-8000:]}"
        )
    return result


def build_environment(temporary: Path) -> dict[str, str]:
    temporary.mkdir()
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("CARGO_BUILD_", "CARGO_PROFILE_", "CARGO_TARGET_"))
    }
    for key in (
        "KEEL_LOCAL_CACHE_DIR", "KEEL_FRONTEND_CACHE", "KEEL_CGU_CACHE", "KEEL_CGU_COUNT",
        "GOOS", "GOARCH", "GOEXPERIMENT", "GOCACHEPROG", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS",
        "RUSTC", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER", "CARGO_INCREMENTAL",
    ):
        env.pop(key, None)
    env.update(
        LC_ALL="C",
        TMPDIR=str(temporary),
        TMP=str(temporary),
        TEMP=str(temporary),
        GO111MODULE="on",
        GOENV="off",
        GOFLAGS="",
        GOPROXY="off",
        GOSUMDB="off",
        GOTOOLCHAIN="local",
        GOVCS="*:off",
        GOWORK="off",
        CGO_ENABLED="0",
        GOMODCACHE=str(temporary / "go-modules"),
        # Go's telemetry directory override avoids the user's telemetry mode and counters.
        TEST_TELEMETRY_DIR=str(temporary / "go-telemetry"),
        CARGO_HOME=str(temporary / "cargo-home"),
        CARGO_NET_OFFLINE="true",
    )
    return env


def toolchains(kova: Path, work: Path, env: dict[str, str]) -> dict:
    tools = {"kova": str(kova)}
    for name in ("go", "cargo", "rustc"):
        path = shutil.which(name)
        if path is None:
            raise FileNotFoundError(f"{name} is required on PATH")
        tools[name] = path
    return {
        name: {
            "path": path,
            "version": command(
                [path, "version" if name == "go" else "--version"], cwd=work, env=env,
            ).stdout.strip(),
        }
        for name, path in tools.items()
    }


def host_provenance() -> dict:
    if sys.platform == "darwin":
        cpu = command(["sysctl", "-n", "machdep.cpu.brand_string"], cwd=ROOT).stdout.strip()
        memory = int(command(["sysctl", "-n", "hw.memsize"], cwd=ROOT).stdout)
    else:
        cpu = platform.processor() or platform.machine()
        cpu_info = Path("/proc/cpuinfo").read_text(encoding="utf-8")
        match = re.search(r"^model name\s*:\s*(.+)$", cpu_info, re.M)
        if match:
            cpu = match[1]
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    return {
        "platform": platform.platform(),
        "cpu": cpu,
        "logical_cpus": os.cpu_count(),
        "memory_bytes": memory,
    }


def measure_build(
    args: list[str], workspace: Path, env: dict[str, str], *, keel: bool,
) -> dict[str, int | float]:
    if sys.platform == "darwin":
        timer = ["/usr/bin/time", "-l"]
        rss_pattern = r"^\s*(\d+)\s+maximum resident set size\s*$"
        rss_scale = 1
    else:
        timer = ["/usr/bin/time", "-f", "b10_peak_rss_kib=%M"]
        rss_pattern = r"^b10_peak_rss_kib=(\d+)$"
        rss_scale = 1024
    start_ns = time.perf_counter_ns()
    result = command([*timer, *args], cwd=workspace, env=env)
    wall_ms = (time.perf_counter_ns() - start_ns) / 1_000_000
    rss = re.search(rss_pattern, result.stderr, re.M)
    if not rss or int(rss[1]) <= 0:
        raise ValueError(f"/usr/bin/time did not return positive peak RSS for {args[0]}")
    metrics = {"wall_ms": round(wall_ms, 3), "peak_rss_bytes": int(rss[1]) * rss_scale}
    if keel:
        metrics.update(keel_timings(result.stdout))
    return metrics


def keel_timings(stdout: str) -> dict[str, int]:
    for line in reversed(stdout.splitlines()):
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and "project_resolve_us" in data:
            if "total_us" not in data and type(data.get("total_wall_us")) is int:
                data = dict(data)
                data["total_us"] = data["total_wall_us"]
            missing = [
                name for name in KEEL_TIMINGS
                if type(data.get(name)) is not int or data[name] < 0
            ]
            if missing:
                raise ValueError(f"Keel timings have missing or invalid fields {missing}")
            return {name: data[name] for name in KEEL_TIMINGS}
    raise ValueError("Keel did not emit a JSON timings record")


def run_profile(
    profile: str,
    base: Path,
    graph: tuple[list[int], ...],
    leaf: int,
    expected: dict[str, int],
    tools: dict,
    base_env: dict[str, str],
) -> tuple[int, dict]:
    workspace = generators.write_workspace(PROFILES[profile], base / "worktree1", graph)
    cache = base / "cache"
    env = base_env.copy()
    if profile == "keel":
        env.update(KEEL_CACHE_DIR=str(cache), KEEL_GLOBAL_CACHE_DIR=str(cache))
    elif profile == "go":
        env["GOCACHE"] = str(cache)
    else:
        env["CARGO_TARGET_DIR"] = str(cache)

    samples = {}
    for scenario in SCENARIOS:
        source = workspace.root
        if scenario == "leaf_body_edit":
            generators.edit_leaf_body(workspace, leaf)
        elif scenario == "root_interface_edit":
            generators.edit_root_interface(workspace)
        elif scenario == "worktree2_cold":
            source = shutil.copytree(
                source, base / "worktree2", ignore=shutil.ignore_patterns(".kova-cache"),
            )

        executable = base / f"{source.name}-app"
        if profile == "keel":
            args = [tools["kova"]["path"], "build", str(source), "-o", str(executable),
                    "--timings", "--format=json"]
        elif profile == "go":
            args = [tools["go"]["path"], "build", "-o", str(executable), "./cmd/app"]
        else:
            action = "check" if profile == "cargo_check" else "build"
            args = [tools["cargo"]["path"], action, "--offline", "--quiet", "-p", "app"]
            executable = cache / "debug/app"

        values = measure_build(args, source, env, keel=profile == "keel")
        if profile in RUNTIME_PROFILES:
            printed = command([str(executable)], cwd=source, env=env).stdout
            values["checksum"] = generators.verify_checksum(
                printed, expected[scenario], f"{profile}/{scenario}",
            )
        samples[scenario] = values
    return workspace.package_lines, samples


def summarize(values: list[int | float]) -> dict:
    return {
        "median": statistics.median(values),
        "min": min(values),
        "max": max(values),
        "rounds": values,
    }


def benchmark(kova: Path, args: argparse.Namespace) -> dict:
    if sys.platform not in ("darwin", "linux"):
        raise ValueError("peak RSS measurement requires macOS or Linux")
    graph = generators.package_graph(args.packages)
    leaf = generators.leaf_packages(graph)[-1]
    original = generators.expected_checksum(graph)
    edited = generators.expected_checksum(graph, edited_leaf=leaf)
    if edited == original:
        raise ValueError("the leaf edit must change the checksum")
    expected = dict.fromkeys(SCENARIOS, edited)
    expected["cold_build"] = original
    archive = runtime_archive(kova)
    compiler_hash = sha256_file(kova)
    archive_hash = sha256_file(archive)

    data = {scenario: {profile: [] for profile in PROFILES} for scenario in SCENARIOS}
    lines = {}
    with tempfile.TemporaryDirectory(prefix="b10-monorepo-") as temporary:
        work = Path(temporary).resolve()
        env = build_environment(work / "tmp")
        tools = toolchains(kova, work, env)
        provenance = {
            "git_head_sha": command(["git", "rev-parse", "HEAD"], cwd=ROOT).stdout.strip(),
            "git_dirty": bool(command(["git", "status", "--porcelain"], cwd=ROOT).stdout),
            "kova_sha256": compiler_hash,
            "libkeel_rt_sha256": archive_hash,
            "libkeel_rt_path": str(archive),
            **host_provenance(),
            "rounds": args.rounds,
            "warmup": args.warmup,
            "smoke": args.smoke,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "toolchains": tools,
        }
        for index in range(args.warmup + args.rounds):
            measured = index >= args.warmup
            label = f"round {index - args.warmup + 1}/{args.rounds}" if measured else "warmup"
            for profile, language in PROFILES.items():
                print(f"B10 {label} {profile}", file=sys.stderr, flush=True)
                with tempfile.TemporaryDirectory(dir=work, prefix=f"{profile}-") as round_dir:
                    lines[language], samples = run_profile(
                        profile, Path(round_dir), graph, leaf, expected, tools, env,
                    )
                if measured:
                    for scenario, values in samples.items():
                        data[scenario][profile].append(values)

    if sha256_file(kova) != compiler_hash or sha256_file(archive) != archive_hash:
        raise ValueError("Keel compiler or runtime archive changed during benchmarking")
    metrics = {}
    verification = {}
    for scenario, profiles in data.items():
        metrics[scenario] = {
            profile: {
                name: summarize([run[name] for run in runs])
                for name in runs[0] if name != "checksum"
            }
            for profile, runs in profiles.items()
        }
        verification[scenario] = {
            "expected_checksum": expected[scenario],
            "checksums": {
                profile: [run["checksum"] for run in profiles[profile]]
                for profile in RUNTIME_PROFILES
            },
        }
    return {
        "schema_version": "1.0",
        "suite": SUITE.name,
        "provenance": provenance,
        "workload": {
            "packages": args.packages,
            "package_dag_edges": sum(map(len, graph)),
            "package_source_lines": lines,
            "edited_leaf": generators.package_name(leaf),
        },
        "metrics": metrics,
        "verification": verification,
    }


def render_markdown(report: dict, digest: str) -> str:
    workload = report["workload"]
    provenance = report["provenance"]
    metrics = report["metrics"]
    lines = [
        "# B10 · Monorepo incremental builds",
        "",
        f"{workload['packages']} packages, {workload['package_dag_edges']} package edges and one app.",
        "Package source lines · " + " · ".join(
            f"{language} {count:,}" for language, count in workload["package_source_lines"].items()
        ),
        f"Private body edit in {workload['edited_leaf']}. "
        f"{provenance['rounds']} measured round(s) and {provenance['warmup']} warmup round(s).",
        "",
        "## Build time and memory",
        "",
        "Values are medians. Peak RSS is the operating system's /usr/bin/time measurement.",
        "",
        "| Scenario | Profile | Wall ms | Peak RSS MiB |",
        "| --- | --- | ---: | ---: |",
    ]
    for scenario in SCENARIOS:
        for profile in PROFILES:
            sample = metrics[scenario][profile]
            wall = sample["wall_ms"]["median"]
            rss = sample["peak_rss_bytes"]["median"] / 1024**2
            lines.append(f"| {scenario} | {profile} | {wall:.3f} | {rss:.2f} |")

    lines.extend([
        "",
        "## Keel compiler phases and cache counters",
        "",
        "| Metric | " + " | ".join(SCENARIOS) + " |",
        "| --- | " + " | ".join(["---:"] * len(SCENARIOS)) + " |",
    ])
    for name in KEEL_TIMINGS:
        medians = [metrics[scenario]["keel"][name]["median"] for scenario in SCENARIOS]
        lines.append(f"| {name} | " + " | ".join(map(str, medians)) + " |")
    cgu_ratios = [
        f"{metrics[scenario]['keel']['cgu_hits']['median']}/"
        f"{metrics[scenario]['keel']['cgu_total']['median']}"
        for scenario in SCENARIOS
    ]
    lines.append("| cgu_hits/total | " + " | ".join(cgu_ratios) + " |")
    lines.extend([
        "",
        "## Runtime checksum verification",
        "",
        "| Scenario | Expected i64 | Keel | Go | Cargo build |",
        "| --- | ---: | ---: | ---: | ---: |",
    ])
    for scenario in SCENARIOS:
        verification = report["verification"][scenario]
        checksums = [verification["checksums"][profile][0] for profile in RUNTIME_PROFILES]
        lines.append(
            f"| {scenario} | {verification['expected_checksum']} | "
            + " | ".join(map(str, checksums)) + " |"
        )
    lines.extend([
        "",
        "Cargo check validates the same Rust sources and produces metadata. Cargo build runs the Rust checksum.",
        "The mirror preserves source timestamps and shares the first worktree's cache or Cargo target "
        "directory. Cargo reuse can depend on the workspace path and stored dep-info.",
        "Go's default action IDs include the absolute package directory: Worktree 2 rebuilds the copied "
        "packages, while compatible standard-library artifacts can still be reused from the round-local "
        "GOCACHE.",
        "",
        "## Provenance",
        "",
        "```json",
        json.dumps(provenance, indent=2, sort_keys=True),
        "```",
        "",
        f"Report JSON SHA-256 `{digest}`",
        "",
    ])
    return "\n".join(lines)


@contextmanager
def report_lock(directory: Path, mode: int):
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, mode)
        yield
    finally:
        os.close(descriptor)


def publish(report: dict, directory: Path) -> None:
    json_data = (json.dumps(report, indent=2, allow_nan=False) + "\n").encode()
    markdown = render_markdown(report, hashlib.sha256(json_data).hexdigest()).encode()
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / "results.json"
    md_path = directory / "results.md"
    with report_lock(directory, fcntl.LOCK_EX), tempfile.TemporaryDirectory(
        dir=directory, prefix=".b10-report-",
    ) as staging:
        staged_json = Path(staging) / json_path.name
        staged_md = Path(staging) / md_path.name
        for path, content in ((staged_json, json_data), (staged_md, markdown)):
            with path.open("wb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
        backups = {
            path: Path(staging) / f"previous{path.suffix}"
            for path in (json_path, md_path)
        }
        for path, backup in backups.items():
            if path.exists():
                os.link(path, backup)
        try:
            os.replace(staged_json, json_path)
            os.replace(staged_md, md_path)
        except BaseException:
            for path, backup in backups.items():
                if backup.exists():
                    os.replace(backup, path)
                else:
                    path.unlink(missing_ok=True)
            raise


def verify_sync(directory: Path) -> None:
    with report_lock(directory, fcntl.LOCK_SH):
        json_data = (directory / "results.json").read_bytes()
        markdown = (directory / "results.md").read_bytes()
    report = json.loads(json_data)
    if (not isinstance(report, dict) or report.get("schema_version") != "1.0"
            or report.get("suite") != SUITE.name):
        raise ValueError("results.json must be a B10 report with schema_version 1.0")
    try:
        expected = render_markdown(report, hashlib.sha256(json_data).hexdigest()).encode()
    except (KeyError, IndexError, TypeError) as error:
        raise ValueError(f"incomplete B10 report: {error}") from error
    if markdown != expected:
        raise ValueError("results.md does not match results.json and its SHA-256")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.verify_sync:
            verify_sync(args.out_dir)
            print(f"B10 reports are in sync in {args.out_dir}")
            return 0
        report = benchmark(compiler_path(args.kova), args)
        publish(report, args.out_dir)
    except (OSError, ValueError) as error:
        print(f"B10 {error}", file=sys.stderr)
        return 1
    original = report["verification"]["cold_build"]["expected_checksum"]
    edited = report["verification"]["leaf_body_edit"]["expected_checksum"]
    print(f"Keel, Go and Rust checksums matched in every scenario ({original} → {edited} after the leaf edit).")
    print(f"B10 reports written to {args.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
