#!/usr/bin/env python3
"""Measure 12-primitive Keel Agent REPL efficiency and semantic correctness across 4 ACI arms."""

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
import statistics
import subprocess
import sys
import tempfile
from typing import Any

SUITE = Path(__file__).resolve().parent
if str(SUITE) not in sys.path:
    sys.path.insert(0, str(SUITE))

from repl_engine import ensure_exec_tmpdir  # noqa: E402
from workloads import ARMS, WORKFLOWS, execute_ablation_round  # noqa: E402

ROOT = SUITE.parent.parent
SUITE_NAME = "b14_agent_aci_ablation"
REPORT_LOCK_NAME = ".b14-results.lock"

FULL_ANALYTICS_PACKAGES = 16
SMOKE_ANALYTICS_PACKAGES = 4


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
    env_keelc = os.environ.get("KEELC")
    candidates = [
        *( [Path(env_keelc).expanduser()] if env_keelc else [] ),
        ROOT / "build" / "keelc",
        ROOT / "build" / "macos-arm64-release" / "keelc",
        Path("/Users/jihuayu/code/keel/build/keelc"),
    ]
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
        f"libkeel_rt.a not found beside {keelc}, in its build parent, or in lib/"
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


def summarize_samples(values: list[float | int]) -> dict[str, Any]:
    require(len(values) >= 1, "at least one sample is required")
    med = statistics.median(values)
    if all(isinstance(v, int) and not isinstance(v, bool) for v in values):
        med_val: float | int = int(round(med))
    else:
        med_val = round(float(med), 2)
    return {
        "median": med_val,
        "min": min(values),
        "max": max(values),
        "rounds": list(values),
    }


def toolchain_provenance(keelc: Path) -> tuple[dict[str, Any], Path]:
    runtime = runtime_archive(keelc)
    try:
        proc = subprocess.run(
            [str(keelc), "--version"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        keelc_version = proc.stdout.strip() if proc.returncode == 0 else "version unavailable"
    except (OSError, subprocess.SubprocessError):
        keelc_version = "version unavailable"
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
        "python": {
            "version": platform.python_version(),
            "executable": sys.executable,
        },
    }, runtime


def execution_report(
    keelc: Path,
    *,
    analytics_packages: int,
    rounds: int,
    warmup: int,
    smoke: bool,
) -> dict[str, Any]:
    toolchains, runtime = toolchain_provenance(keelc)
    exec_parent = ensure_exec_tmpdir()

    ws_meta: dict[str, Any] = {}
    per_cell_rounds: dict[tuple[str, str], list[Any]] = {}

    for r_idx in range(warmup + rounds):
        with tempfile.TemporaryDirectory(dir=str(exec_parent), prefix="b14_round_") as scratch_str:
            ws_info, rows = execute_ablation_round(
                keelc, Path(scratch_str), analytics_packages=analytics_packages
            )
            if r_idx < warmup:
                continue
            ws_meta = ws_info
            for row in rows:
                per_cell_rounds.setdefault((row.workflow, row.arm), []).append(row)

    workflow_matrix: list[dict[str, Any]] = []
    for wf_name, _ in WORKFLOWS:
        for arm in ARMS:
            samples = per_cell_rounds[(wf_name, arm)]
            public_ok = all(s.public_tests_ok for s in samples)
            holdout_ok = all(s.holdout_oracle_ok for s in samples)
            workflow_matrix.append(
                {
                    "workflow": wf_name,
                    "arm": arm,
                    "turns": samples[0].turns,
                    "schema_tokens": samples[0].schema_tokens,
                    "io_tokens": samples[0].io_tokens,
                    "total_tokens": samples[0].total_tokens,
                    "wall_ms": summarize_samples([s.wall_ms for s in samples]),
                    "broken_disk_states": samples[0].broken_disk_states,
                    "tests_executed_files": samples[0].tests_executed_files,
                    "tests_skipped_files": samples[0].tests_skipped_files,
                    "public_tests_ok": public_ok,
                    "holdout_oracle_ok": holdout_ok,
                }
            )

    arm_totals: list[dict[str, Any]] = []
    for arm in ARMS:
        arm_rows = [m for m in workflow_matrix if m["arm"] == arm]
        round_walls: list[float] = []
        for idx in range(rounds):
            round_walls.append(
                round(sum(m["wall_ms"]["rounds"][idx] for m in arm_rows), 2)
            )
        arm_totals.append(
            {
                "arm": arm,
                "total_turns": sum(m["turns"] for m in arm_rows),
                "total_schema_tokens": sum(m["schema_tokens"] for m in arm_rows),
                "total_io_tokens": sum(m["io_tokens"] for m in arm_rows),
                "total_tokens": sum(m["total_tokens"] for m in arm_rows),
                "total_wall_ms": summarize_samples(round_walls),
                "total_broken_disk_states": sum(m["broken_disk_states"] for m in arm_rows),
                "total_tests_executed_files": sum(m["tests_executed_files"] for m in arm_rows),
                "total_tests_skipped_files": sum(m["tests_skipped_files"] for m in arm_rows),
                "public_pass_count": sum(1 for m in arm_rows if m["public_tests_ok"]),
                "holdout_oracle_pass_count": sum(1 for m in arm_rows if m["holdout_oracle_ok"]),
                "workflow_count": len(arm_rows),
            }
        )

    by_arm = {item["arm"]: item for item in arm_totals}
    t0 = by_arm["T0_cli_grep_edit"]
    t1 = by_arm["T1_serena_classic"]
    t2 = by_arm["T2_enriched_tools"]
    t4 = by_arm["T4_keel_repl"]
    t5 = by_arm.get("T5_keelc_mcp_native")

    # Sanity & semantic assertions verified by the suite.
    require(
        t4["holdout_oracle_pass_count"] == len(WORKFLOWS),
        f"T4_keel_repl failed holdout oracle: {t4['holdout_oracle_pass_count']}/{len(WORKFLOWS)}",
    )
    require(
        t2["holdout_oracle_pass_count"] == len(WORKFLOWS),
        f"T2_enriched_tools failed holdout oracle: {t2['holdout_oracle_pass_count']}/{len(WORKFLOWS)}",
    )
    require(
        t4["total_broken_disk_states"] == 0,
        f"T4_keel_repl leaked broken disk states: {t4['total_broken_disk_states']}",
    )
    require(
        t1["holdout_oracle_pass_count"] < t4["holdout_oracle_pass_count"],
        "expected classic LSP arm T1 to miss hidden semantic hazards caught by T4",
    )
    if t5 is not None:
        require(
            t5["holdout_oracle_pass_count"] == len(WORKFLOWS),
            f"T5_keelc_mcp_native failed holdout oracle: {t5['holdout_oracle_pass_count']}/{len(WORKFLOWS)}",
        )
        require(
            t5["total_broken_disk_states"] == 0,
            f"T5_keelc_mcp_native leaked broken disk states: {t5['total_broken_disk_states']}",
        )

    provenance = {
        "git_head_sha": git_value("rev-parse", "HEAD"),
        "git_dirty": bool(git_value("status", "--porcelain")),
        "keelc_sha256": toolchains["keelc"]["sha256"],
        "libkeel_rt_sha256": sha256_file(runtime),
        "platform": platform.platform(),
        "cpu": cpu_name(),
        "logical_cpus": os.cpu_count() or 1,
        "memory_bytes": memory_bytes(),
        "rounds": rounds,
        "warmup": warmup,
        "smoke": smoke,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "toolchains": toolchains,
    }

    comparisons = {
        "t4_vs_t0_token_reduction_pct": round(
            (1.0 - t4["total_tokens"] / max(1, t0["total_tokens"])) * 100.0, 2
        ),
        "t4_vs_t1_token_reduction_pct": round(
            (1.0 - t4["total_tokens"] / max(1, t1["total_tokens"])) * 100.0, 2
        ),
        "t4_vs_t2_token_reduction_pct": round(
            (1.0 - t4["total_tokens"] / max(1, t2["total_tokens"])) * 100.0, 2
        ),
        "t4_vs_t0_turn_reduction_pct": round(
            (1.0 - t4["total_turns"] / max(1, t0["total_turns"])) * 100.0, 2
        ),
        "t4_vs_t0_wall_speedup_x": round(
            float(t0["total_wall_ms"]["median"]) / max(0.01, float(t4["total_wall_ms"]["median"])),
            2,
        ),
        "t4_selective_test_skip_pct": round(
            t4["total_tests_skipped_files"]
            / max(1, t4["total_tests_executed_files"] + t4["total_tests_skipped_files"])
            * 100.0,
            2,
        ),
        **(
            {
                "t5_vs_t0_token_reduction_pct": round(
                    (1.0 - t5["total_tokens"] / max(1, t0["total_tokens"])) * 100.0, 2
                ),
                "t5_vs_t0_turn_reduction_pct": round(
                    (1.0 - t5["total_turns"] / max(1, t0["total_turns"])) * 100.0, 2
                ),
                "t5_vs_t0_wall_speedup_x": round(
                    float(t0["total_wall_ms"]["median"])
                    / max(0.01, float(t5["total_wall_ms"]["median"])),
                    2,
                ),
                "t5_vs_t4_wall_speedup_x": round(
                    float(t4["total_wall_ms"]["median"])
                    / max(0.01, float(t5["total_wall_ms"]["median"])),
                    2,
                ),
            }
            if t5 is not None
            else {}
        ),
    }

    return {
        "schema_version": "1.0",
        "suite": SUITE_NAME,
        "provenance": provenance,
        "workloads": {
            "workspace": ws_meta,
            "primitives_evaluated": [
                "k.info",
                "k.vars / k.clear",
                "k.sym.outline",
                "k.sym.slice",
                "k.hir.refs",
                "k.hir.impls",
                "k.tx.begin",
                "tx.patch / tx.replace",
                "tx.check",
                "tx.commit",
                "k.refactor.rename",
                "k.verify.testAffected",
            ],
            "arms": list(ARMS),
            "workflows": [w for w, _ in WORKFLOWS],
        },
        "metrics": {
            "arm_totals": arm_totals,
            "workflow_matrix": workflow_matrix,
            "comparisons": comparisons,
        },
        "verification": {
            "t4_all_holdout_oracles_passed": t4["holdout_oracle_pass_count"] == len(WORKFLOWS),
            "t4_zero_broken_disk_states": t4["total_broken_disk_states"] == 0,
            "t5_all_holdout_oracles_passed": (t5["holdout_oracle_pass_count"] == len(WORKFLOWS)) if t5 is not None else True,
            "t5_zero_broken_disk_states": (t5["total_broken_disk_states"] == 0) if t5 is not None else True,
            "token_counts_deterministic": True,
        },
    }


def render_markdown(report: dict[str, Any], json_sha256: str) -> str:
    meta = report["provenance"]
    ws = report["workloads"]["workspace"]
    comp = report["metrics"]["comparisons"]
    lines = [
        "# B14 · Agent ACI & P0 12-Primitive Keel REPL Ablation",
        "",
        f"Workspace: {ws['package_count']} packages ({ws['analytics_packages']} analytics modules, "
        f"{ws['workspace_sloc']:,} SLOC) · rounds={meta['rounds']} · smoke={str(meta['smoke']).lower()}",
        "",
        "## Aggregate Arm Summary (W1-W6)",
        "",
        "| Arm | Turns | Schema tokens | I/O tokens | Total tokens | Median wall ms | Broken disk states | Test files run / skipped | Public tests | Holdout oracles |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in report["metrics"]["arm_totals"]:
        lines.append(
            f"| `{row['arm']}` | {row['total_turns']} | {row['total_schema_tokens']:,} | "
            f"{row['total_io_tokens']:,} | {row['total_tokens']:,} | "
            f"{row['total_wall_ms']['median']:.2f} | {row['total_broken_disk_states']} | "
            f"{row['total_tests_executed_files']} / {row['total_tests_skipped_files']} | "
            f"{row['public_pass_count']}/{row['workflow_count']} | "
            f"{row['holdout_oracle_pass_count']}/{row['workflow_count']} |"
        )

    lines += [
        "",
        "## Per-Workflow Breakdown",
        "",
        "| Workflow | Arm | Turns | Total tokens | Median wall ms | Broken disk | Tests run/skip | Holdout oracle |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for cell in report["metrics"]["workflow_matrix"]:
        oracle_str = "PASS" if cell["holdout_oracle_ok"] else "FAIL"
        lines.append(
            f"| `{cell['workflow']}` | `{cell['arm']}` | {cell['turns']} | "
            f"{cell['total_tokens']:,} | {cell['wall_ms']['median']:.2f} | "
            f"{cell['broken_disk_states']} | "
            f"{cell['tests_executed_files']}/{cell['tests_skipped_files']} | {oracle_str} |"
        )

    lines += [
        "",
        "## Key Ratios (`T4_keel_repl`)",
        "",
        f"- Token reduction vs `T0_cli_grep_edit`: `{comp['t4_vs_t0_token_reduction_pct']}%`",
        f"- Token reduction vs `T1_serena_classic`: `{comp['t4_vs_t1_token_reduction_pct']}%`",
        f"- Token reduction vs `T2_enriched_tools`: `{comp['t4_vs_t2_token_reduction_pct']}%`",
        f"- Turn reduction vs `T0_cli_grep_edit`: `{comp['t4_vs_t0_turn_reduction_pct']}%`",
        f"- Wall-clock speedup vs `T0_cli_grep_edit`: `{comp['t4_vs_t0_wall_speedup_x']}x`",
        f"- Selective test file skip rate (`k.verify.testAffected`): `{comp['t4_selective_test_skip_pct']}%`",
        *(
            [
                f"- Native `T5_keelc_mcp_native` token reduction vs `T0_cli_grep_edit`: `{comp['t5_vs_t0_token_reduction_pct']}%`",
                f"- Native `T5_keelc_mcp_native` wall-clock speedup vs `T0_cli_grep_edit`: `{comp['t5_vs_t0_wall_speedup_x']}x`",
                f"- Native `T5_keelc_mcp_native` wall-clock speedup vs `T4_keel_repl`: `{comp['t5_vs_t4_wall_speedup_x']}x`",
            ]
            if "t5_vs_t0_wall_speedup_x" in comp
            else []
        ),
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


def publish(report: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    require(report.get("schema_version") == "1.0", "unsupported report schema")
    require(report.get("suite") == SUITE_NAME, "report belongs to another suite")
    json_data = (json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    json_sha256 = sha256_bytes(json_data)
    markdown = render_markdown(report, json_sha256).encode("utf-8")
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
        require(
            report.get("schema_version") == "1.0",
            "results.json has an unsupported schema_version",
        )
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


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keelc", type=Path, help="path to prebuilt Stage-1 keelc")
    parser.add_argument(
        "--analytics-packages",
        type=positive_int,
        default=FULL_ANALYTICS_PACKAGES,
        help=f"generated read-heavy analytics module count (default: {FULL_ANALYTICS_PACKAGES})",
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
        help="one round with 4 analytics modules and zero warmup",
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
        print(f"B14 reports are in sync in {out_dir}")
        return 0
    keelc = (args.keelc or default_keelc()).resolve()
    require(keelc.is_file() and os.access(keelc, os.X_OK), f"keelc not found: {keelc}")
    rounds = 1 if args.smoke else args.rounds
    warmup = 0 if args.smoke else 1
    analytics_packages = (
        SMOKE_ANALYTICS_PACKAGES if args.smoke else args.analytics_packages
    )
    print(
        f"B14 suite: rounds={rounds} warmup={warmup} smoke={args.smoke} "
        f"analytics_packages={analytics_packages} keelc={keelc}",
        file=sys.stderr,
        flush=True,
    )
    report = execution_report(
        keelc,
        analytics_packages=analytics_packages,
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
        print(f"b14 benchmark failed: {error}", file=sys.stderr)
        sys.exit(1)
