#!/usr/bin/env python3
"""Discover and run Kova ``.kova`` test suites without CTest registration."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
import errno
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SUITES = (
    "tests/conformance",
    "tests/dwu/044",
    "x/cache/s3fifo",
    "tests/std_compress",
    "tests/std_hash",
    "tests/std_units",
    "tests/rfc0018",
    "tests/workspace",
    "tests/mcp",
)
LEGACY_DEFAULT_SUITES = ("tests/dev_cache", "tests/compiler_opt")
ZEROKIR_QUARANTINED_SUITES = frozenset({
    "tests/conformance/http_binary_stream_p0.kova",
    "tests/conformance/obs_trace_metrics_p0.kova",
    "tests/conformance/rt_pure_types_ab_parity.kova",
    "tests/conformance/s3fifo_rehash_eviction.kova",
    "x/cache/s3fifo/s3fifo.kova",
    "tests/conformance/cbpir_roundtrip_test.kova",
    "tests/conformance/domain_sources.kova",
    "tests/conformance/kov_1414_residual_p0_p1.kova",
    "tests/conformance/mem_v051_support_matrix.kova",
    "tests/conformance/obs_capture_integration.kova",
    "tests/conformance/obs_causal_task_slot_p0.kova",
    "tests/conformance/obs_err_breadcrumbs.kova",
    "tests/conformance/pir_exclusive.kova",
    "tests/conformance/pir_read_drain.kova",
    "tests/conformance/pir_read_relay.kova",
    "tests/conformance/pir_roundtrip_and_hash.kova",
    "tests/conformance/pir_scoped_reads.kova",
    "tests/conformance/pir_transform_witness.kova",
    "tests/conformance/pir_typed_relations.kova",
    "tests/conformance/rt_atomic_adapters.kova",
    "tests/conformance/rt_mem_modal_mt_stress.kova",
    "tests/conformance/rt_task_scope_permit_p0.kova",
    "tests/conformance/runtime_diag/causal_view.kova",
    "tests/conformance/runtime_diag/diagnostic_playbook.kova",
    "tests/conformance/runtime_diag/resource_explain.kova",
    "tests/conformance/stdlib_p0_3_a0_baseline.kova",
    "tests/conformance/task_cleanup_drain.kova",
    "tests/conformance/task_local_pump.kova",
    "tests/conformance/task_par_and_perf004_p0.kova",
    "tests/rfc0018/bitpack_test.kova",
    "tests/rfc0018/bmeta_cross_pkg/main.kova",
    "tests/workspace/manifest_test.kova",
})
TEST_ATTRIBUTE = re.compile(r"(?m)^[ \t]*@test\b")
SINGLE_TEST_ATTRIBUTE = re.compile(r"[ \t]*@test(?:[ \t]*\(.*\)|[ \t]*)")


class DiscoveryError(ValueError):
    """A user-facing discovery or execution failure."""


@dataclass(frozen=True)
class JobBudget:
    workers: int
    shared_slots: int
    source: str


def select_job_budget(
    root: Path,
    compiler: Path,
    requested: int | None,
    suites: int,
    force_parallel: bool = False,
) -> JobBudget:
    try:
        cap = int(os.environ.get("KOVA_MAX_JOBS", ""))
    except ValueError:
        cap = 0
    if force_parallel and requested is not None:
        workers = min(requested, suites)
        if cap > 0:
            workers = min(workers, cap)
        return JobBudget(workers, workers, "forced-parallel")
    slots, source = 1, "conservative-fallback"
    try:
        result = subprocess.run(
            [str(compiler), "resources", "status", "--json"],
            cwd=root, capture_output=True, timeout=10, check=False,
        )
        status = json.loads(result.stdout) if result.returncode == 0 else None
        if isinstance(status, dict) and status.get("schema") == "kova.arg.status.v1":
            jobs = status.get("test_jobs")
            if type(jobs) is int and jobs > 0:
                slots, source = jobs, "kova-resources"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    if cap > 0:
        slots = min(slots, cap)
    return JobBudget(min(slots, requested or slots, suites), slots, source)


def job_slot_directory() -> Path:
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        directory = local / "Kova" / "test-slots"
        directory.mkdir(parents=True, exist_ok=True)
        return directory
    # TMPDIR can differ across worktrees. The slots must share an inode namespace.
    uid = os.getuid()
    directory = Path("/tmp") / f"kova-test-slots-{uid}"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise DiscoveryError(f"test slot directory must be private to the current user: {directory}")
    return directory


def try_lock_slot(fd: int) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


@contextmanager
def shared_job_slot(directory: Path, slots: int):
    # Keep the files in place so a waiter and holder always lock the same inode.
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    while True:
        for slot in range(slots):
            fd = os.open(directory / str(slot), flags, 0o600)
            try:
                if try_lock_slot(fd):
                    yield
                    return
            finally:
                os.close(fd)
        time.sleep(0.05)


def suite_root(root: Path, configured: str) -> Path:
    path = Path(configured)
    if not path.is_absolute():
        path = root / path
    if not path.is_dir():
        raise FileNotFoundError(path)
    return path.absolute()


def contains_test(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            content = stream.read()
    except OSError as error:
        raise DiscoveryError(f"cannot read {path}: {error}") from error
    return bool(TEST_ATTRIBUTE.search(content.decode("utf-8", "replace")))


def discover(
    root: Path,
    suites: list[str],
    *,
    filter_glob: str | None = None,
    default_discovery: bool = False,
    include_legacy: bool = False,
) -> list[Path]:
    """Return sorted pure-Kova files that declare at least one @test."""
    found: set[Path] = set()
    resolved_root = root.absolute()
    for configured in suites:
        try:
            directory = suite_root(root, configured)
        except FileNotFoundError:
            continue
        try:
            directory_prefix = directory.relative_to(resolved_root).as_posix() + "/"
        except ValueError:
            directory_prefix = directory.relative_to(root.resolve()).as_posix() + "/"
        for path in sorted(directory.rglob("*.kova")):
            if not path.is_file() or not contains_test(path):
                continue
            display = path.relative_to(root.resolve()).as_posix()
            if default_discovery and not filter_glob:
                if not include_legacy and display in ZEROKIR_QUARANTINED_SUITES:
                    continue
                if display.endswith("_linux.kova") and sys.platform != "linux":
                    continue
                if display.endswith("_windows.kova") and os.name != "nt":
                    continue
                if display.endswith("_macos.kova") and sys.platform != "darwin":
                    continue
            filter_targets = (display, display.removeprefix(directory_prefix))
            if filter_glob and not any(
                fnmatch.fnmatch(value, filter_glob) or fnmatch.fnmatch(Path(value).name, filter_glob)
                for value in filter_targets
            ):
                continue
            found.add(path.absolute())
    return sorted(found, key=lambda path: path.relative_to(resolved_root).as_posix())


def shard_suites(suites: list[Path], shard: tuple[int, int] | None) -> list[Path]:
    """Return one deterministic round-robin partition of sorted suites."""
    if shard is None:
        return suites
    index, total = shard
    return suites[index - 1::total]


def resolve_compiler(root: Path, compiler: str | None) -> Path | None:
    if compiler:
        path = Path(compiler)
        if not path.is_absolute():
            path = root / path
        if not path.is_file():
            raise DiscoveryError(f"compiler does not exist: {path}")
        return path
    for candidate in (
        root / "build" / "kova",
        root / "build" / "kova.exe",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.absolute()
    for name in ("kova",):
        executable = shutil.which(name)
        if executable:
            return Path(executable).absolute()
    return None


def run_suite(
    root: Path,
    compiler: Path,
    suite: Path,
    timeout: float | None,
    *,
    source: Path | None = None,
) -> dict:
    started = time.monotonic()
    relative = suite.relative_to(root)
    command = [str(compiler), "test", str(source or relative)]
    env = {**os.environ, "KOVA": str(compiler)}
    if relative.as_posix() == "tests/std_units/signal/signal_test.kova":
        # The signal harness compiles and links the native process fixture.
        command = ["bash", str(suite.with_name("run_tests.sh"))]
        env["KOVA_BIN"] = str(compiler)
    try:
        result = subprocess.run(
            command,
            cwd=root,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except OSError as error:
        return {
            "suite": suite.relative_to(root).as_posix(),
            "passed": False,
            "exit_code": None,
            "duration_seconds": round(time.monotonic() - started, 3),
            "stdout": "",
            "stderr": str(error),
        }
    except subprocess.TimeoutExpired:
        return {
            "suite": suite.relative_to(root).as_posix(),
            "passed": False,
            "exit_code": None,
            "duration_seconds": round(time.monotonic() - started, 3),
            "stdout": "",
            "stderr": f"timed out after {timeout} seconds",
        }
    return {
        "suite": suite.relative_to(root).as_posix(),
        "passed": result.returncode == 0,
        "exit_code": result.returncode,
        "duration_seconds": round(time.monotonic() - started, 3),
        "stdout": result.stdout,
        "stderr": result.stderr,
    }


def check_suite(root: Path, suite: Path) -> dict:
    """Validate the suite without launching the compiler."""
    relative = suite.relative_to(root.resolve()).as_posix()
    try:
        content = suite.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        return {
            "suite": relative,
            "passed": False,
            "exit_code": None,
            "duration_seconds": 0.0,
            "stdout": "",
            "stderr": str(error),
        }
    malformed = [
        line for line in content.splitlines()
        if line.lstrip().startswith("@test") and not SINGLE_TEST_ATTRIBUTE.fullmatch(
            line
        )
    ]
    if malformed:
        return {
            "suite": relative,
            "passed": False,
            "exit_code": None,
            "duration_seconds": 0.0,
            "stdout": "",
            "stderr": "malformed @test attribute: " + malformed[0].strip(),
        }
    return {
        "suite": relative,
        "passed": True,
        "exit_code": 0,
        "duration_seconds": 0.0,
        "stdout": "",
        "stderr": "",
    }


def run_all(
    root: Path,
    suites: list[Path],
    compiler: Path,
    *,
    parallel: int,
    timeout: float | None = None,
    shared_slots: int | None = None,
) -> list[dict]:
    if not suites:
        return []
    slot_directory = job_slot_directory() if shared_slots is not None else None

    with (
        tempfile.TemporaryDirectory(prefix="kova-discovery-") as temporary,
        ThreadPoolExecutor(max_workers=min(parallel, len(suites))) as executor,
    ):
        staged = {}
        for family in ("dev_cache", "compile_baseline"):
            family_suites = [suite for suite in suites if suite.parent == root / "tests" / family]
            modules = root / "compiler" / family
            if family_suites and modules.is_dir():
                # Match the sibling-import layout of the Python harnesses.
                sources = Path(temporary) / family
                sources.mkdir()
                for module in modules.glob("*.kova"):
                    shutil.copy2(module, sources)
                for suite in family_suites:
                    staged[suite] = Path(shutil.copy2(suite, sources))

        def execute(suite: Path) -> dict:
            slot = (
                shared_job_slot(slot_directory, shared_slots)
                if slot_directory is not None and shared_slots is not None
                else nullcontext()
            )
            with slot:
                return run_suite(root, compiler, suite, timeout, source=staged.get(suite))

        futures = [executor.submit(execute, suite) for suite in suites]
        results = [future.result() for future in as_completed(futures)]
    return sorted(results, key=lambda item: item["suite"])


def summarize(results: list[dict], wall_seconds: float | None = None) -> dict:
    passed = [result for result in results if result["passed"]]
    failed = [result for result in results if not result["passed"]]
    summary = {
        "schema_version": 1,
        "suites": len(results),
        "passed": len(passed),
        "failed": len(failed),
        "duration_seconds": round(sum(result["duration_seconds"] for result in results), 3),
        "failures": [
            {
                "suite": result["suite"],
                "exit_code": result["exit_code"],
                "stderr": result["stderr"],
            }
            for result in failed
        ],
    }
    if wall_seconds is not None:
        summary["wall_seconds"] = round(wall_seconds, 3)
    return summary


def render_text(summary: dict, results: list[dict]) -> str:
    lines = []
    for result in sorted(results, key=lambda item: item["suite"]):
        status = "PASS" if result["passed"] else "FAIL"
        lines.append(f"{status} {result['suite']} ({result['duration_seconds']:.3f}s)")
    lines.append(
        f"{summary['passed']} passed, {summary['failed']} failed, "
        f"{summary['suites']} total in {summary['duration_seconds']:.3f}s"
    )
    for failure in summary["failures"]:
        detail = failure["stderr"].strip()
        if detail:
            lines.extend(["", f"[FAIL] {failure['suite']}", detail])
    return "\n".join(lines) + "\n"


def command_list(args: argparse.Namespace) -> int:
    try:
        suites = shard_suites(
            discover(
                args.root,
                args.suites,
                filter_glob=args.filter,
                default_discovery=args.default_discovery,
                include_legacy=args.include_legacy,
            ),
            args.shard,
        )
        if args.json:
            print(json.dumps({
                "schema_version": 1,
                "diff": False,
                "files": [suite.relative_to(args.root.resolve()).as_posix() for suite in suites],
            }, sort_keys=True))
        else:
            for suite in suites:
                print(suite.relative_to(args.root.resolve()).as_posix())
        return 0
    except (OSError, DiscoveryError) as error:
        print(f"discover_kova_tests: {error}", file=sys.stderr)
        return 2


def command_run(args: argparse.Namespace) -> int:
    compiler = None if args.check else resolve_compiler(args.root, args.compiler)
    if compiler is None and not args.check:
        print("discover_kova_tests: no kova found; pass --compiler", file=sys.stderr)
        return 2
    started = time.monotonic()
    try:
        discovered = discover(
            args.root,
            args.suites,
            filter_glob=args.filter,
            default_discovery=args.default_discovery,
            include_legacy=args.include_legacy,
        )
        if not discovered:
            print("discover_kova_tests: no pure-Kova test suites matched", file=sys.stderr)
            return 2
        suites = shard_suites(discovered, args.shard)
        budget = None
        if args.check:
            results = [check_suite(args.root, suite) for suite in suites]
        elif not suites:
            results = []
        else:
            force_parallel = (
                args.force_parallel
                or os.environ.get("KOVA_TEST_FORCE_PARALLEL") == "1"
            )
            budget = select_job_budget(
                args.root,
                compiler,
                args.parallel,
                len(suites),
                force_parallel=force_parallel,
            )
            results = run_all(
                args.root, suites, compiler,
                parallel=budget.workers,
                timeout=args.timeout,
                shared_slots=budget.shared_slots,
            )
        summary = summarize(results, time.monotonic() - started)
        if budget is not None:
            summary["job_budget"] = asdict(budget)
        if args.json:
            document = {"summary": summary, "results": results}
            print(json.dumps(document, sort_keys=True))
        else:
            if budget is not None:
                print(f"{budget.workers} test workers, {budget.shared_slots} shared slots ({budget.source})")
            print(render_text(summary, results), end="")
        return 0 if summary["failed"] == 0 else 1
    except (OSError, DiscoveryError) as error:
        print(f"discover_kova_tests: {error}", file=sys.stderr)
        return 2


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def positive_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a number") from error
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def shard_spec(value: str) -> tuple[int, int]:
    try:
        index_text, total_text = value.split("/")
        index, total = int(index_text), int(total_text)
    except ValueError as error:
        raise argparse.ArgumentTypeError(
            "must be <index>/<total> with positive integers"
        ) from error
    if index < 1 or index > total:
        raise argparse.ArgumentTypeError("must satisfy 1 <= index <= total")
    return index, total


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=Path, default=ROOT, help="repository root",
    )
    parser.add_argument(
        "--suite", dest="suites", action="append",
        help="test suite directory; may be repeated to override the default roots",
    )
    parser.add_argument("--list", action="store_true", help="list discovered suites")
    parser.add_argument("--compiler", help="kova executable")
    parser.add_argument(
        "--parallel", type=positive_int,
        help="cap local workers within the shared kova resources budget (also capped by KOVA_MAX_JOBS)",
    )
    parser.add_argument("--filter", help="fnmatch glob against repository-relative paths")
    parser.add_argument(
        "--include-legacy", action="store_true",
        help="include internal and Zero-KIR-quarantined suites in default discovery",
    )
    parser.add_argument("--json", action="store_true", help="emit JSON")
    parser.add_argument("--timeout", type=positive_float, help="per-suite timeout in seconds")
    parser.add_argument("--check", action="store_true",
                        help="validate suites without invoking a compiler")
    parser.add_argument(
        "--shard", type=shard_spec, metavar="INDEX/TOTAL",
        help="run only shard INDEX (1-based) of TOTAL deterministic partitions",
    )
    parser.add_argument(
        "--force-parallel", action="store_true",
        help="override kova test_jobs when --parallel is given "
             "(also enabled by KOVA_TEST_FORCE_PARALLEL=1)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.root = args.root.resolve()
    args.default_discovery = not args.suites
    if args.default_discovery:
        args.suites = list(DEFAULT_SUITES)
        if args.include_legacy:
            args.suites += list(LEGACY_DEFAULT_SUITES)
    if args.list:
        return command_list(args)
    return command_run(args)


if __name__ == "__main__":
    raise SystemExit(main())
