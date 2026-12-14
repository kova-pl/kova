#!/usr/bin/env python3
"""Profile native Windows Kova benchmarks with per-command Win32 Job Objects.

Run with --compiler PATH --json PATH --markdown PATH. Each repetition uses
fresh workspaces and compiler caches. Windows' filesystem cache is left intact.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import ctypes
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

from bench_incremental_monorepo import write_workspace
from migrate_v042_syntax import migrate


ROOT = Path(__file__).resolve().parents[1]
SUITES = ("single", "monorepo", "compute", "json", "wasm")
MIB = 1024 * 1024
BASIC_AND_IO_ACCOUNTING = 8
EXTENDED_LIMIT = 9
KILL_ON_JOB_CLOSE = 0x2000
CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_NO_WINDOW = 0x08000000
STARTF_USESTDHANDLES = 0x00000100
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258


# Win32 LONG and DWORD stay 32-bit on all Windows architectures.
DWORD = ctypes.c_uint32
BOOL = ctypes.c_int32
LARGE_INTEGER = ctypes.c_int64
ULONGLONG = ctypes.c_uint64
SIZE_T = ctypes.c_size_t
HANDLE = ctypes.c_void_p


class IoCounters(ctypes.Structure):
    _fields_ = [
        ("read_operations", ULONGLONG),
        ("write_operations", ULONGLONG),
        ("other_operations", ULONGLONG),
        ("read_bytes", ULONGLONG),
        ("write_bytes", ULONGLONG),
        ("other_bytes", ULONGLONG),
    ]


class BasicAccounting(ctypes.Structure):
    _fields_ = [
        ("total_user_time", LARGE_INTEGER),
        ("total_kernel_time", LARGE_INTEGER),
        ("period_user_time", LARGE_INTEGER),
        ("period_kernel_time", LARGE_INTEGER),
        ("page_faults", DWORD),
        ("total_processes", DWORD),
        ("active_processes", DWORD),
        ("terminated_processes", DWORD),
    ]


class BasicAndIoAccounting(ctypes.Structure):
    _fields_ = [("basic", BasicAccounting), ("io", IoCounters)]


class BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_user_time_limit", LARGE_INTEGER),
        ("job_user_time_limit", LARGE_INTEGER),
        ("flags", DWORD),
        ("min_working_set", SIZE_T),
        ("max_working_set", SIZE_T),
        ("active_process_limit", DWORD),
        ("affinity", SIZE_T),
        ("priority_class", DWORD),
        ("scheduling_class", DWORD),
    ]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", BasicLimits),
        ("io", IoCounters),
        ("process_memory_limit", SIZE_T),
        ("job_memory_limit", SIZE_T),
        ("peak_process_memory", SIZE_T),
        ("peak_job_memory", SIZE_T),
    ]


class StartupInfo(ctypes.Structure):
    _fields_ = [
        ("size", DWORD),
        ("reserved", ctypes.c_wchar_p),
        ("desktop", ctypes.c_wchar_p),
        ("title", ctypes.c_wchar_p),
        ("x", DWORD),
        ("y", DWORD),
        ("x_size", DWORD),
        ("y_size", DWORD),
        ("x_chars", DWORD),
        ("y_chars", DWORD),
        ("fill", DWORD),
        ("flags", DWORD),
        ("show_window", ctypes.c_uint16),
        ("reserved_size", ctypes.c_uint16),
        ("reserved_bytes", ctypes.c_void_p),
        ("stdin", HANDLE),
        ("stdout", HANDLE),
        ("stderr", HANDLE),
    ]


class ProcessInfo(ctypes.Structure):
    _fields_ = [("process", HANDLE), ("thread", HANDLE), ("pid", DWORD), ("tid", DWORD)]


def windows_api():
    dll = ctypes.WinDLL("kernel32.dll", use_last_error=True)
    pointer = ctypes.c_void_p
    wide_string = ctypes.c_wchar_p
    signatures = {
        "CreateJobObjectW": (HANDLE, (pointer, wide_string)),
        "SetInformationJobObject": (BOOL, (HANDLE, DWORD, pointer, DWORD)),
        "QueryInformationJobObject": (BOOL, (HANDLE, DWORD, pointer, DWORD, ctypes.POINTER(DWORD))),
        "AssignProcessToJobObject": (BOOL, (HANDLE, HANDLE)),
        "CreateProcessW": (BOOL, (wide_string, wide_string, pointer, pointer, BOOL, DWORD,
                                  pointer, wide_string, ctypes.POINTER(StartupInfo),
                                  ctypes.POINTER(ProcessInfo))),
        "ResumeThread": (DWORD, (HANDLE,)),
        "WaitForSingleObject": (DWORD, (HANDLE, DWORD)),
        "GetExitCodeProcess": (BOOL, (HANDLE, ctypes.POINTER(DWORD))),
        "TerminateProcess": (BOOL, (HANDLE, ctypes.c_uint32)),
        "TerminateJobObject": (BOOL, (HANDLE, ctypes.c_uint32)),
        "CloseHandle": (BOOL, (HANDLE,)),
    }
    for name, (result, arguments) in signatures.items():
        fn = getattr(dll, name)
        fn.restype = result
        fn.argtypes = arguments
    return dll


def wincheck(result, operation):
    if not result:
        code = ctypes.get_last_error()
        raise ctypes.WinError(code, f"{operation}: {ctypes.FormatError(code).strip()}")
    return result


def directory_bytes(directory: Path) -> int:
    total = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        total += directory_bytes(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except FileNotFoundError:
                    # A build can rename or remove a temporary file during a scan.
                    continue
    except FileNotFoundError:
        pass
    return total


def collect_metrics(accounting, limits, wall_ms, temp_peak, cache_size, output_size):
    return {
        "wall_ms": wall_ms,
        "cpu_user_ms": accounting.basic.total_user_time / 10_000,
        "cpu_kernel_ms": accounting.basic.total_kernel_time / 10_000,
        "job_processes": accounting.basic.total_processes,
        "peak_process_mem_mb": limits.peak_process_memory / MIB,
        "peak_job_mem_mb": limits.peak_job_memory / MIB,
        "io_write_bytes": accounting.io.write_bytes,
        "io_write_mb": accounting.io.write_bytes / MIB,
        "io_write_ops": accounting.io.write_operations,
        "io_read_bytes": accounting.io.read_bytes,
        "io_read_mb": accounting.io.read_bytes / MIB,
        "io_read_ops": accounting.io.read_operations,
        "temp_dir_peak_mb": temp_peak / MIB,
        "cache_dir_final_mb": cache_size / MIB,
        "output_binary_kb": output_size / 1024 if output_size is not None else None,
    }


class JobProfiler:
    def __init__(self, timeout: float, sample_ms: float):
        self.api = windows_api()
        self.timeout = timeout
        self.sample_interval = sample_ms / 1000

    def query(self, job, information_class, data):
        wincheck(self.api.QueryInformationJobObject(
            job, information_class, ctypes.byref(data), ctypes.sizeof(data), None,
        ), f"QueryInformationJobObject({information_class})")

    def wait(self, job, process, command, started, temp, accounting):
        peak = 0
        next_sample = started
        root_exited = False
        while True:
            self.query(job, BASIC_AND_IO_ACCOUNTING, accounting)
            now = time.perf_counter()
            if accounting.basic.active_processes == 0:
                return (now - started) * 1000, max(peak, directory_bytes(temp))
            if now - started >= self.timeout:
                raise subprocess.TimeoutExpired(command, self.timeout)
            if now >= next_sample:
                peak = max(peak, directory_bytes(temp))
                next_sample = now + self.sample_interval
            delay = min(0.01, max(0, next_sample - now), self.timeout - (now - started))
            if root_exited:
                time.sleep(delay)
            else:
                result = self.api.WaitForSingleObject(process, max(1, math.ceil(delay * 1000)))
                if result == WAIT_OBJECT_0:
                    root_exited = True
                elif result != WAIT_TIMEOUT:
                    wincheck(False, "WaitForSingleObject")

    def run(self, command, cwd, env, temp, caches, output=None, *, stdin=b""):
        import msvcrt

        # The capture files are outside the sampled scratch directory. Output
        # written by the command still contributes to its Job Object I/O.
        api = self.api
        with ExitStack() as stack:
            streams = [stack.enter_context(tempfile.TemporaryFile(dir=cwd)) for _ in range(3)]
            streams[0].write(stdin)
            streams[0].seek(0)
            handles = [msvcrt.get_osfhandle(stream.fileno()) for stream in streams]
            job = wincheck(api.CreateJobObjectW(None, None), "CreateJobObjectW")
            stack.callback(api.CloseHandle, job)
            limits = ExtendedLimits()
            limits.basic.flags = KILL_ON_JOB_CLOSE
            wincheck(api.SetInformationJobObject(
                job, EXTENDED_LIMIT, ctypes.byref(limits), ctypes.sizeof(limits),
            ), "SetInformationJobObject")
            info = StartupInfo()
            info.size = ctypes.sizeof(info)
            info.flags = STARTF_USESTDHANDLES
            info.stdin, info.stdout, info.stderr = handles
            process = ProcessInfo()
            command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
            environment = ctypes.create_unicode_buffer(
                "\0".join(f"{key}={env[key]}" for key in sorted(env, key=str.upper)) + "\0"
            )
            flags = CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW
            try:
                for handle in handles:
                    os.set_handle_inheritable(handle, True)
                started = time.perf_counter()
                wincheck(api.CreateProcessW(
                    command[0], command_line, None, None, True, flags, environment,
                    str(cwd), ctypes.byref(info), ctypes.byref(process),
                ), "CreateProcessW")
            finally:
                for handle in handles:
                    os.set_handle_inheritable(handle, False)
            stack.callback(api.CloseHandle, process.process)
            stack.callback(api.CloseHandle, process.thread)
            try:
                wincheck(api.AssignProcessToJobObject(job, process.process), "AssignProcessToJobObject")
            except OSError:
                # The process is still suspended and is outside our kill-on-close job.
                api.TerminateProcess(process.process, 1)
                api.WaitForSingleObject(process.process, 5000)
                raise

            accounting = BasicAndIoAccounting()
            try:
                if api.ResumeThread(process.thread) == 0xFFFFFFFF:
                    wincheck(False, "ResumeThread")
                wall_ms, peak = self.wait(job, process.process, command, started, temp, accounting)
            except BaseException:
                if api.TerminateJobObject(job, 1):
                    deadline = time.perf_counter() + 5
                    while time.perf_counter() < deadline:
                        if not api.QueryInformationJobObject(
                            job, BASIC_AND_IO_ACCOUNTING, ctypes.byref(accounting),
                            ctypes.sizeof(accounting), None,
                        ) or accounting.basic.active_processes == 0:
                            break
                        time.sleep(0.01)
                raise

            self.query(job, EXTENDED_LIMIT, limits)
            exit_code = DWORD()
            wincheck(api.GetExitCodeProcess(process.process, ctypes.byref(exit_code)), "GetExitCodeProcess")
            output_size = output.stat().st_size if output is not None and output.is_file() else None
            result = collect_metrics(
                accounting, limits, wall_ms, peak, sum(map(directory_bytes, caches)), output_size,
            )
            for label, stream in zip(("stdout", "stderr"), streams[1:]):
                stream.seek(0)
                result[label] = stream.read().decode("utf-8", errors="replace")
            result["returncode"] = exit_code.value
            return result


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def positive_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return number


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", type=Path, required=True, help="path to kova.exe")
    parser.add_argument("--json", type=Path, required=True, help="JSON report path")
    parser.add_argument("--markdown", type=Path, required=True, help="Markdown report path")
    parser.add_argument("--suite", action="append", choices=SUITES, help="repeat to select suites (default: all)")
    parser.add_argument("--fixtures", type=Path, default=ROOT / "benchmarks", help="benchmark fixture directory")
    parser.add_argument("--work-dir", type=Path, help="parent for disposable trial directories")
    parser.add_argument("--node", default="node", help="Node executable for the B11 Wasm runtime")
    parser.add_argument("--repeat", type=positive_int, default=1)
    parser.add_argument("--packages", type=positive_int, default=20)
    parser.add_argument("--json-records", type=positive_int, default=10_000)
    parser.add_argument("--timeout", type=positive_float, default=300, help="seconds per command")
    parser.add_argument("--temp-sample-ms", type=positive_float, default=20)
    parser.add_argument("--timings", action=argparse.BooleanOptionalAction, default=True,
                        help="collect Kova stage timings")
    parser.add_argument("--check-wpr", action="store_true", help="check whether Windows Performance Recorder is on PATH")
    args = parser.parse_args(argv)
    if args.packages < 2:
        parser.error("--packages must be at least 2")
    if args.json.resolve() == args.markdown.resolve():
        parser.error("--json and --markdown need distinct paths")
    args.suite = tuple(dict.fromkeys(args.suite or SUITES))
    return args


def timing_report(stdout):
    for line in reversed(stdout.splitlines()):
        if line.lstrip().startswith("{"):
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and "project_resolve_us" in data:
                return data
    return None


class Trial:
    def __init__(self, args, profiler, directory, rows, suite, repetition, mode="1"):
        self.args = args
        self.profiler = profiler
        self.directory = directory
        self.rows = rows
        self.suite = suite
        self.repetition = repetition
        self.mode = mode
        self.temp = directory / "temp"
        self.temp.mkdir(parents=True)
        self.cache = directory / "global-cache"
        self.local_cache = directory / ".kova-cache"
        self.env = {
            **os.environ,
            "TEMP": str(self.temp),
            "TMP": str(self.temp),
            "TMPDIR": str(self.temp),
            "KEEL_CACHE_ACCEL": mode,
            "KEEL_CACHE_DIR": "",
            "KEEL_GLOBAL_CACHE_DIR": str(self.cache),
            "KEEL_NO_CACHE": "0",
            "KEEL_FRONTEND_CACHE": "1",
            "KEEL_CGU_CACHE": "1",
            "KEEL_CGU_COUNT": "4",
            "KEEL_DEBUG_FRONTEND": "1",
        }

    def measure(self, scenario, command, *, output=None, source=None, stdin=b"", skip=None):
        command = list(map(str, command))
        row = {
            "suite": self.suite, "scenario": scenario, "repeat": self.repetition,
            "cache_accel": self.mode, "command": command,
        }
        print(f"{self.repetition} {self.suite} {self.mode} {scenario}", file=sys.stderr, flush=True)
        self.rows.append(row)
        if skip:
            row.update(status="skipped", error=skip)
            return False
        try:
            if source is not None and not source.exists():
                raise FileNotFoundError(source)
            # Project-local build artifacts can live under the workspace.
            cwd_cache = source / ".kova-cache" if source is not None and source.is_dir() else self.local_cache
            row.update(self.profiler.run(
                command, self.directory, self.env, self.temp,
                {self.cache, self.local_cache, cwd_cache}, output, stdin=stdin,
            ))
            timings = timing_report(row["stdout"])
            if timings is not None:
                row["compiler_timings"] = timings
            if row["returncode"]:
                raise RuntimeError(f"process exited with code {row['returncode']}")
            if output is not None and not row["output_binary_kb"]:
                raise RuntimeError(f"missing or empty compiler artifact {output}")
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            row.update(status="error", error=str(error))
            print(f"  {error}", file=sys.stderr, flush=True)
            return False
        row["status"] = "ok"
        return True

    def compile(self, scenario, source, output=None, *options, action="build", skip=None):
        command = [self.args.compiler, action, source, *options]
        if output is not None:
            command.extend(("-o", output))
        if self.args.timings:
            command.extend(("--timings", "--format=json"))
        return self.measure(scenario, command, output=output, source=source, skip=skip)


def single_suite(trial):
    source = trial.directory / "single.kova"
    source.write_text("fn main() -> i64 {\n    println(\"42\")\n    return 0\n}\n", encoding="utf-8")
    output = trial.directory / "single.exe"
    cold = trial.compile("cold build", source, output)
    if cold:
        output.unlink()
    warm = trial.compile("warm build", source, output, skip=None if cold else "cold build failed")
    trial.compile("warm kova run", source, action="run", skip=None if warm else "warm build failed")


def monorepo_suite(trial):
    workspace = trial.directory / "workspace"
    files, _ = write_workspace(workspace, trial.args.packages)
    leaf = files[0]
    original = leaf.read_text(encoding="utf-8")
    needle = "fn p00_secret_bias() -> i64 {\n    return 3"
    if needle not in original:
        raise ValueError("monorepo generator is missing its private-body edit marker")
    output = trial.directory / "mono.exe"
    cold = trial.compile("cold", workspace, output)
    if cold:
        output.unlink()
    warm = trial.compile("warm", workspace, output, skip=None if cold else "cold build failed")
    if warm:
        output.unlink()
        leaf.write_text(original.replace(needle, needle[:-1] + "5", 1), encoding="utf-8")
    trial.compile("private-body-edit", workspace, output, skip=None if warm else "warm build failed")


def stage_legacy_source(trial, relative_path, replacements=()):
    source = (trial.args.fixtures / relative_path).read_text(encoding="utf-8")
    for old, new in replacements:
        source = source.replace(old, new, 1)
    migrated, issues = migrate(source)
    unresolved = [issue for issue in issues if issue.status != "rewrite"]
    if unresolved:
        issue = unresolved[0]
        raise ValueError(f"{relative_path}:{issue.line}:{issue.column}: {issue.reason}")
    target = trial.directory / "fixtures" / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(migrated, encoding="utf-8", newline="\n")
    return target


def compute_suite(trial):
    stage_legacy_source(trial, "cross_lang/b4_cpu_compute/cpu.kova")
    cpu = stage_legacy_source(trial, "cross_lang/b4_cpu_compute/main.kova")
    mixed = stage_legacy_source(trial, "bench_keel.kova", (
        ("let server = try HttpServer.bind_loopback()", "let mut server = try HttpServer.bind_loopback()"),
        # Both digest chains' buffers accumulate until the batch is reset.
        ("let arena = ArenaMgr.create(ByteSize.b(65536))", "let arena = ArenaMgr.create(ByteSize.b(262144))"),
    ))
    workloads = (
        ("B4 CPU", cpu, b"K"),
        ("bench_keel", mixed, b""),
    )
    for name, source, stdin in workloads:
        output = trial.directory / f"{name}.exe"
        built = trial.compile(f"{name} compile", source, output, "-O3")
        trial.measure(f"{name} run", [output], stdin=stdin, skip=None if built else "compile failed")


def write_json_fixture(path, count):
    # The B7 driver itself depends on Darwin time(1) and POSIX file locking.
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        for index in range(count):
            record = {
                "id": index, "status": ("new", "held")[index % 2], "currency": "EUR",
                "description": f'Order {index} for the café. "Fragile"\nKeep dry.',
                "active": index % 5 != 0, "tags": ["warehouse", str(index % 100)],
                "items": [
                    {"sku": f"SKU-{item}", "qty": item + index % 31, "keep": (index + item) % 3 != 0,
                     "payload": f"Parcel {item} for order {index}", "zones": [item, index % 19]}
                    for item in range(2 + index % 4)
                ],
            }
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")


def json_suite(trial):
    source = stage_legacy_source(trial, "b7_json_string_cow/keel/main.kova", (
        ("let count = parse_i64(argv.get(2) orelse { return 1 }) orelse { return 1 }",
         "let Some(count_arg) = argv.get(2) else { return 1 }\n"
         "    let Some(count) = parse_i64(count_arg) else { return 1 }"),
    ))
    output = trial.directory / "json.exe"
    fixture = trial.directory / "orders.ndjson"
    write_json_fixture(fixture, trial.args.json_records)
    built = trial.compile("B7 compile", source, output, "-O3")
    for phase in ("json", "unique_inplace", "shared_read", "fork_write"):
        command = [output, phase, trial.args.json_records]
        if phase == "json":
            command.append(fixture.name)
        trial.measure(f"B7 {phase} run", command, skip=None if built else "compile failed")


def wasm_suite(trial):
    suite = trial.args.fixtures / "b11_wasm_runtime"
    node = shutil.which(trial.args.node)
    for key in ("NODE_OPTIONS", "NODE_V8_COVERAGE", "NODE_COMPILE_CACHE"):
        trial.env.pop(key, None)
    trial.env["NODE_DISABLE_COMPILE_CACHE"] = "1"
    for artifact in ("minimal", "compute"):
        output = trial.directory / f"{artifact}.wasm"
        built = trial.compile(f"B11 {artifact} compile", suite / "keel" / f"{artifact}.kova",
                              output, "--target=wasm32-wasip2", "--wasm-chunks=single", "-O3")
        skip = None if node else "Node executable unavailable"
        if not built:
            skip = "compile failed"
        common = [node or trial.args.node, suite / "host_v8.mjs", "--module", output]
        if artifact == "minimal":
            trial.measure("B11 minimal cold run", [*common, "--mode", "cold", "--probe-export", "run"],
                          skip=skip)
        else:
            for export, count in (("compute", 2000), ("math_kernel", 500_000)):
                trial.measure(f"B11 {export} run", [*common, "--mode", "wasm-run", "--export", export,
                                                   "--iterations", count, "--rounds", 1], skip=skip)


RUN_SUITES = {
    "single": single_suite,
    "monorepo": monorepo_suite,
    "compute": compute_suite,
    "json": json_suite,
    "wasm": wasm_suite,
}


def speedups(rows):
    timings = {}
    for row in rows:
        if row["status"] == "ok" and row["suite"] in ("single", "monorepo"):
            key = row["suite"], row["cache_accel"], row["scenario"]
            timings.setdefault(key, []).append(row["wall_ms"])

    def compare(label, baseline, candidate):
        if baseline in timings and candidate in timings:
            before, after = map(statistics.median, (timings[baseline], timings[candidate]))
            if after > 0:
                yield {"comparison": label, "baseline_ms": before, "candidate_ms": after, "speedup": before / after}

    yield from compare("Single cold / warm build", ("single", "1", "cold build"), ("single", "1", "warm build"))
    for mode in ("0", "1"):
        for scenario in ("warm", "private-body-edit"):
            yield from compare(f"Monorepo cold / {scenario} (accel={mode})",
                               ("monorepo", mode, "cold"), ("monorepo", mode, scenario))
    for scenario in ("cold", "warm", "private-body-edit"):
        yield from compare(f"Monorepo {scenario} (accel off / on)",
                           ("monorepo", "0", scenario), ("monorepo", "1", scenario))


RESOURCE_COLUMNS = (
    ("wall_ms", "Wall ms"), ("cpu_user_ms", "User ms"), ("cpu_kernel_ms", "Kernel ms"),
    ("peak_process_mem_mb", "Peak process MiB"), ("peak_job_mem_mb", "Peak job MiB"),
    ("io_read_mb", "Read MiB"), ("io_write_mb", "Write MiB"), ("io_write_ops", "Write ops"),
    ("temp_dir_peak_mb", "Temp peak MiB"), ("cache_dir_final_mb", "Cache final MiB"),
    ("output_binary_kb", "Output KiB"), ("job_processes", "Processes"),
)


def markdown_cell(value):
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value).replace("|", r"\|").replace("\r", "").replace("\n", " ")


def render_markdown(report):
    meta = report["environment"]
    columns = ["Suite", "Scenario", "Trial", "Accel", "Status", *(label for _, label in RESOURCE_COLUMNS)]
    lines = [
        "# Windows Kova benchmark and resource profile", "",
        f"- Host: {meta['platform']} ({meta['logical_cpus']} logical processors)",
        f"- Compiler: {meta['compiler_version']}",
        f"- Recorded: {meta['recorded_utc']}",
        f"- Monorepo: {meta['packages']} packages. B7: {meta['json_records']} generated records / operations.",
        f"- Temporary directory sample interval: {meta['temp_sample_ms']:g} ms (best effort).", "",
        "Job peaks are kernel-reported committed memory. I/O includes process-tree transfers, "
        "including captured output. Filesystem writeback and physical disk traffic require storage tracing. "
        "File footprints are logical sizes. Cold builds start with empty compiler caches.", "",
        "Native compute and JSON sources are staged with the repo's legacy syntax migration. "
        "The mixed benchmark uses a 256 KiB hash arena per batch. B7 uses generated NDJSON, "
        "and successive builds in a suite share its cache.", "",
        "| " + " | ".join(columns) + " |",
        "| " + " | ".join(["---"] * 5 + ["---:"] * len(RESOURCE_COLUMNS)) + " |",
    ]
    for row in report["results"]:
        values = [row[key] for key in ("suite", "scenario", "repeat", "cache_accel", "status")]
        values.extend(row.get(key) for key, _ in RESOURCE_COLUMNS)
        lines.append("| " + " | ".join(map(markdown_cell, values)) + " |")
    if report["speedups"]:
        lines += ["", "## Wall time ratios (median trials)", "",
                  "| Comparison | Baseline ms | Candidate ms | Speedup |",
                  "| --- | ---: | ---: | ---: |"]
        for item in report["speedups"]:
            lines.append(f"| {item['comparison']} | {item['baseline_ms']:.3f} | "
                         f"{item['candidate_ms']:.3f} | {item['speedup']:.3f}× |")
    errors = [row for row in report["results"] if row["status"] != "ok"]
    if errors:
        lines += ["", "## Errors and skipped cases", ""]
        for row in errors:
            lines.append(f"- {row['suite']} / {row['scenario']} / trial {row['repeat']} "
                         f"(accel={row['cache_accel']}) — {markdown_cell(row.get('error'))}")
    if meta["wpr_available"] is not None:
        lines += ["", f"WPR available on PATH: {'yes' if meta['wpr_available'] else 'no'}."]
    return "\n".join(lines) + "\n"


def main(argv=None):
    args = parse_args(argv)
    if sys.platform != "win32":
        print("Live Job Object profiling requires native Windows Python.", file=sys.stderr)
        return 2
    args.compiler = args.compiler.resolve(strict=True)
    args.fixtures = args.fixtures.resolve()
    if args.work_dir is not None:
        args.work_dir = args.work_dir.resolve()
        args.work_dir.mkdir(parents=True, exist_ok=True)
    version = subprocess.run([str(args.compiler), "--version"], check=True, capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=args.timeout)
    profiler = JobProfiler(args.timeout, args.temp_sample_ms)
    rows = []
    with tempfile.TemporaryDirectory(prefix="kova-win-", dir=args.work_dir) as scratch:
        for repetition in range(1, args.repeat + 1):
            for suite in args.suite:
                modes = ("1",)
                if suite == "monorepo":
                    modes = ("0", "1") if repetition % 2 else ("1", "0")
                for mode in modes:
                    directory = Path(scratch) / f"{suite}-{repetition}-{mode}"
                    trial = Trial(args, profiler, directory, rows, suite, repetition, mode)
                    try:
                        RUN_SUITES[suite](trial)
                    except (OSError, ValueError) as error:
                        rows.append({
                            "suite": suite, "scenario": "setup", "repeat": repetition,
                            "cache_accel": mode, "status": "error", "error": str(error),
                        })
                        print(f"  {error}", file=sys.stderr, flush=True)
    report = {
        "schema_version": 1,
        "environment": {
            "recorded_utc": datetime.now(timezone.utc).isoformat(),
            "platform": platform.platform(),
            "python": platform.python_version(),
            "logical_cpus": os.cpu_count(),
            "compiler": str(args.compiler),
            "compiler_version": version.stdout.strip() or version.stderr.strip(),
            "packages": args.packages,
            "json_records": args.json_records,
            "repeat": args.repeat,
            "temp_sample_ms": args.temp_sample_ms,
            "compiler_timings_enabled": args.timings,
            "wpr_available": bool(shutil.which("wpr.exe")) if args.check_wpr else None,
        },
        "results": rows,
        "speedups": list(speedups(rows)),
    }
    for path, content in (
        (args.json, json.dumps(report, indent=2, ensure_ascii=False) + "\n"),
        (args.markdown, render_markdown(report)),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
    return int(any(row["status"] != "ok" for row in rows))


if __name__ == "__main__":
    sys.exit(main())
