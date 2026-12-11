#!/usr/bin/env python3
r"""Profile a compiler command with OS counters and sampled file footprints.

Example:
    python3 scripts/profile_compiler_resources.py --cache-dir out/cas \
        --temp-dir out/tmp --track build=out/build --output out/program \
        --json profile.json --markdown profile.md -- kova build main.kova -o out/program

Repeat the same command with the same cache for a warm run. Use a fresh cache
for a cold run. Paths for tracking are relative to the workload's cwd.
Track an existing temp directory with --track temp=PATH. The I/O
counters describe OS-accounted storage I/O on macOS/Linux and process I/O
transfers on Windows. Each directory footprint is a sampled size.
"""

from __future__ import annotations

import argparse
from collections import Counter
import ctypes
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time

MIB = 1024**2
DARWIN = sys.platform == "darwin"
LINUX = sys.platform.startswith("linux")
WINDOWS = sys.platform == "win32"
INTERMEDIATE_SUFFIXES = {".a", ".bc", ".kir", ".ll", ".lib", ".o", ".obj"}


def footprint(path: Path, label: str) -> tuple[int, int | None, Counter, int]:
    """A du-style scan of allocated blocks and apparent file sizes."""
    logical = blocks = errors = 0
    allocated_supported = not WINDOWS
    groups = Counter()
    pending = [path]
    hardlinks = set()
    while pending:
        current = pending.pop()
        try:
            info = current.lstat()
            if WINDOWS and getattr(info, "st_reparse_tag", 0) == stat.IO_REPARSE_TAG_MOUNT_POINT:
                continue
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(current) as entries:
                    pending.extend(current / entry.name for entry in entries)
            elif stat.S_ISREG(info.st_mode):
                if info.st_nlink > 1:
                    identity = (info.st_dev, info.st_ino)
                    if identity in hardlinks:
                        continue
                    hardlinks.add(identity)
                logical += info.st_size
                if label == "cache":
                    parts = current.relative_to(path).parts
                    groups[parts[0] if len(parts) > 1 else "(root files)"] += info.st_size
                elif label == "temp":
                    suffix = current.suffix.lower()
                    groups[suffix if suffix in INTERMEDIATE_SUFFIXES else "(other)"] += info.st_size
            else:
                continue
            if hasattr(info, "st_blocks"):
                blocks += info.st_blocks
            else:
                allocated_supported = False
        except FileNotFoundError:
            # The workload may have removed or renamed an intermediate.
            continue
        except OSError:
            errors += 1
    return logical, blocks * 512 if allocated_supported else None, groups, errors


@dataclass
class Footprint:
    label: str
    path: Path
    baseline: int = 0
    baseline_allocated: int | None = None
    peak: int = 0
    peak_allocated: int | None = None
    final: int = 0
    final_allocated: int | None = None
    scan_errors: int = 0
    initial_groups: Counter = field(default_factory=Counter)
    peak_groups: Counter = field(default_factory=Counter)
    final_groups: Counter = field(default_factory=Counter)

    def observe(self, *, initial: bool = False) -> None:
        self.final, self.final_allocated, self.final_groups, errors = footprint(self.path, self.label)
        if initial:
            self.baseline = self.final
            self.baseline_allocated = self.final_allocated
            self.initial_groups = self.final_groups
        self.peak = max(self.peak, self.final)
        if self.final_allocated is not None:
            self.peak_allocated = max(self.peak_allocated or 0, self.final_allocated)
        self.peak_groups |= self.final_groups
        self.scan_errors += errors

    def report(self) -> dict:
        groups = self.initial_groups.keys() | self.peak_groups.keys() | self.final_groups.keys()
        return {
            "path": str(self.path),
            "baseline_bytes": self.baseline,
            "peak_bytes": self.peak,
            "final_bytes": self.final,
            "peak_growth_bytes": self.peak - self.baseline,
            "net_growth_bytes": self.final - self.baseline,
            "baseline_allocated_bytes": self.baseline_allocated,
            "peak_allocated_bytes": self.peak_allocated,
            "final_allocated_bytes": self.final_allocated,
            "scan_errors": self.scan_errors,
            "groups": {
                name: {
                    "baseline_bytes": self.initial_groups[name],
                    "peak_bytes": self.peak_groups[name],
                    "final_bytes": self.final_groups[name],
                } for name in sorted(groups)
            },
        }


class DarwinCounters(ctypes.Structure):
    # sys/resource.h, struct rusage_info_v4. The padding fields represent
    # unused uint64_t counters in the published layout.
    _fields_ = [
        ("uuid", ctypes.c_ubyte * 16),
        ("before_disk_io", ctypes.c_uint64 * 16),
        ("disk_read", ctypes.c_uint64),
        ("disk_write", ctypes.c_uint64),
        ("before_logical_writes", ctypes.c_uint64 * 9),
        ("logical_writes", ctypes.c_uint64),
        ("peak_phys_footprint", ctypes.c_uint64),
        ("after_footprint", ctypes.c_uint64 * 6),
    ]


class PosixProcess:
    def __init__(self, command: list[str], cwd: Path, env: dict[str, str]):
        if DARWIN:
            self.rusage = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pid_rusage
            self.rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(DarwinCounters)]
            self.rusage.restype = ctypes.c_int
        self.started_ns = time.perf_counter_ns()
        self.process = subprocess.Popen(command, cwd=cwd, env=env, start_new_session=True)
        self.pid = self.process.pid
        self.vm_hwm = None

    def observe(self) -> None:
        if LINUX:
            try:
                for line in Path(f"/proc/{self.pid}/status").read_text().splitlines():
                    if line.startswith("VmHWM:"):
                        self.vm_hwm = max(self.vm_hwm or 0, int(line.split()[1]) * 1024)
                        break
            except OSError:
                pass

    def wait(self) -> float:
        # Keep the zombie queryable until the final OS counters have been read.
        os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT)
        return (time.perf_counter_ns() - self.started_ns) / 1_000_000

    def collect(self) -> tuple[int, dict, dict, dict, list[str]]:
        notes = []
        io = {"storage_read_bytes": None, "storage_write_bytes": None}
        memory = {"peak_rss_bytes": None}
        if DARWIN:
            values = DarwinCounters()
            memory["peak_phys_footprint_bytes"] = None
            io.update(source="proc_pid_rusage RUSAGE_INFO_V4 (direct process)", logical_write_bytes=None)
            if self.rusage(self.pid, 4, ctypes.byref(values)) == 0:
                memory["peak_phys_footprint_bytes"] = values.peak_phys_footprint
                io.update(storage_read_bytes=values.disk_read, storage_write_bytes=values.disk_write,
                          logical_write_bytes=values.logical_writes)
            else:
                notes.append(f"proc_pid_rusage failed: {os.strerror(ctypes.get_errno())}")
        else:
            memory["sampled_vmhwm_bytes"] = self.vm_hwm
            io.update(source="/proc/<pid>/io (process and waited-for children)",
                      logical_read_bytes=None, logical_write_bytes=None, cancelled_write_bytes=None)
            try:
                fields = dict(line.split(":", 1) for line in Path(f"/proc/{self.pid}/io").read_text().splitlines())
            except OSError as error:
                notes.append(f"Could not read final procfs I/O: {error}")
            else:
                for name, kernel_name in (
                    ("storage_read_bytes", "read_bytes"), ("storage_write_bytes", "write_bytes"),
                    ("logical_read_bytes", "rchar"), ("logical_write_bytes", "wchar"),
                    ("cancelled_write_bytes", "cancelled_write_bytes"),
                ):
                    if kernel_name in fields:
                        io[name] = int(fields[kernel_name])
        _, status, usage = os.wait4(self.pid, 0)
        self.process.returncode = os.waitstatus_to_exitcode(status)
        memory["peak_rss_bytes"] = usage.ru_maxrss if DARWIN else max(usage.ru_maxrss * 1024, self.vm_hwm or 0)
        memory["rss_source"] = "wait4 ru_maxrss" if DARWIN else "max(wait4 ru_maxrss, sampled VmHWM)"
        cpu = {"user_ms": usage.ru_utime * 1000, "sys_ms": usage.ru_stime * 1000,
               "source": "wait4 (process and waited-for children)"}
        return self.process.returncode, cpu, memory, io, notes

    def close(self) -> None:
        if self.process.returncode is None:
            try:
                os.killpg(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.process.wait()


class WindowsProcess:
    """Use a suspended child to enroll even very short commands in the job."""

    def __init__(self, command: list[str], cwd: Path, env: dict[str, str]):
        import _winapi
        from ctypes import wintypes as win

        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("per_process_time", ctypes.c_int64), ("per_job_time", ctypes.c_int64),
                ("flags", win.DWORD), ("min_working_set", ctypes.c_size_t),
                ("max_working_set", ctypes.c_size_t), ("active_processes", win.DWORD),
                ("affinity", ctypes.c_size_t), ("priority_class", win.DWORD),
                ("scheduling_class", win.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in
                        ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("basic", BasicLimits), ("io", IoCounters),
                ("process_limit", ctypes.c_size_t), ("job_limit", ctypes.c_size_t),
                ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t),
            ]

        class BasicAccounting(ctypes.Structure):
            _fields_ = [
                ("user_time", ctypes.c_int64), ("kernel_time", ctypes.c_int64),
                ("period_user_time", ctypes.c_int64), ("period_kernel_time", ctypes.c_int64),
                ("page_faults", win.DWORD), ("total_processes", win.DWORD),
                ("active_processes", win.DWORD), ("terminated_processes", win.DWORD),
            ]

        class Accounting(ctypes.Structure):
            _fields_ = [("basic", BasicAccounting), ("io", IoCounters)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, win.LPCWSTR]
        kernel.CreateJobObjectW.restype = win.HANDLE
        kernel.SetInformationJobObject.argtypes = [win.HANDLE, ctypes.c_int, ctypes.c_void_p, win.DWORD]
        kernel.QueryInformationJobObject.argtypes = [*kernel.SetInformationJobObject.argtypes,
                                                    ctypes.POINTER(win.DWORD)]
        kernel.AssignProcessToJobObject.argtypes = [win.HANDLE, win.HANDLE]
        kernel.ResumeThread.argtypes = [win.HANDLE]
        kernel.ResumeThread.restype = win.DWORD

        self.api = _winapi
        self.kernel = kernel
        self.limits = ExtendedLimits()
        self.accounting = Accounting()
        self.handle = None
        self.job = kernel.CreateJobObjectW(None, None)
        if not self.job:
            raise ctypes.WinError(ctypes.get_last_error())
        std_handles = []
        try:
            self.limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(self.job, 9, ctypes.byref(self.limits), ctypes.sizeof(self.limits)):
                raise ctypes.WinError(ctypes.get_last_error())
            info = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESTDHANDLES)
            current = _winapi.GetCurrentProcess()
            for attr, kind, mode in (
                ("hStdInput", _winapi.STD_INPUT_HANDLE, os.O_RDONLY),
                ("hStdOutput", _winapi.STD_OUTPUT_HANDLE, os.O_WRONLY),
                ("hStdError", _winapi.STD_ERROR_HANDLE, os.O_WRONLY),
            ):
                source = _winapi.GetStdHandle(kind)
                if source in (None, 0, _winapi.INVALID_HANDLE_VALUE):
                    import msvcrt
                    fd = os.open(os.devnull, mode)
                    try:
                        handle = _winapi.DuplicateHandle(current, msvcrt.get_osfhandle(fd), current,
                                                        0, True, _winapi.DUPLICATE_SAME_ACCESS)
                    finally:
                        os.close(fd)
                else:
                    handle = _winapi.DuplicateHandle(current, source, current,
                                                    0, True, _winapi.DUPLICATE_SAME_ACCESS)
                std_handles.append(handle)
                setattr(info, attr, handle)
            info.lpAttributeList = {"handle_list": std_handles}
            # Resolve bare commands in the workload environment. CreateProcess
            # otherwise searches using the profiler's own cwd and PATH.
            executable = command[0]
            if not os.path.isabs(executable):
                if os.path.dirname(executable) or (cwd / executable).is_file():
                    executable = str(cwd / executable)
                else:
                    executable = shutil.which(executable, path=env.get("PATH")) or executable
            self.started_ns = time.perf_counter_ns()
            self.handle, thread, self.pid, _ = _winapi.CreateProcess(
                executable, subprocess.list2cmdline(command), None, None,
                True, 0x00000004, env, str(cwd), info,  # CREATE_SUSPENDED
            )
            try:
                if not kernel.AssignProcessToJobObject(self.job, self.handle):
                    error = ctypes.get_last_error()
                    _winapi.TerminateProcess(self.handle, 1)
                    raise ctypes.WinError(error)
                if kernel.ResumeThread(thread) == 0xFFFFFFFF:
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                _winapi.CloseHandle(thread)
        except BaseException:
            self.close()
            raise
        finally:
            for handle in std_handles:
                _winapi.CloseHandle(handle)

    def observe(self) -> None:
        pass

    def wait(self) -> float:
        while self.api.WaitForSingleObject(self.handle, 25) == self.api.WAIT_TIMEOUT:
            pass
        return (time.perf_counter_ns() - self.started_ns) / 1_000_000

    def collect(self) -> tuple[int, dict, dict, dict, list[str]]:
        for kind, structure in ((8, self.accounting), (9, self.limits)):
            if not self.kernel.QueryInformationJobObject(
                self.job, kind, ctypes.byref(structure), ctypes.sizeof(structure), None
            ):
                raise ctypes.WinError(ctypes.get_last_error())
        account = self.accounting
        cpu = {"user_ms": account.basic.user_time / 10_000, "sys_ms": account.basic.kernel_time / 10_000,
               "source": "Win32 Job Object accounting (job processes)"}
        memory = {"peak_rss_bytes": None, "peak_job_memory_bytes": self.limits.peak_job}
        io = {"storage_read_bytes": None, "storage_write_bytes": None,
              "transfer_read_bytes": account.io.read_bytes, "transfer_write_bytes": account.io.write_bytes,
              "source": "Win32 Job Object ReadTransferCount/WriteTransferCount (all I/O transfers)"}
        return self.api.GetExitCodeProcess(self.handle), cpu, memory, io, []

    def close(self) -> None:
        if self.job:
            self.api.CloseHandle(self.job)
            self.job = None
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None


def sample_hot_frames(sample_text: str) -> list[dict]:
    _, separator, summary = sample_text.partition("Sort by top of stack, same collapsed")
    if not separator:
        return []
    summary = summary.partition("Binary Images:")[0]
    frames = re.findall(r"^[ \t]+(.+?)[ \t]{2,}(\d+)[ \t]*$", summary, re.MULTILINE)
    return [{"samples": int(count), "symbol": symbol} for symbol, count in frames[:15]]


class CpuProfile:
    def __init__(self, options: argparse.Namespace, pid: int):
        self.path = options.cpu_profile_output
        self.process = None
        self.data_path = None
        self.started = time.monotonic()
        self.sample_seconds = options.sample_seconds
        self.result = {"status": "unavailable"}
        if DARWIN:
            tool = shutil.which("sample")
            self.result["tool"] = "sample"
            if tool:
                command = [tool, str(pid), str(self.sample_seconds), "1", "-mayDie", "-file", str(self.path)]
        elif LINUX:
            tool = shutil.which("perf")
            self.result["tool"] = f"perf {options.perf_mode}"
            if tool:
                command = [tool, options.perf_mode, "-p", str(pid)]
                if options.perf_mode == "record":
                    self.data_path = self.path.with_suffix(self.path.suffix + ".data")
                    command += ["-o", str(self.data_path)]
        else:
            self.result["detail"] = "CPU sampling is available on macOS and Linux."
            return
        if not tool:
            self.result["detail"] = f"{self.result['tool']} was not found on PATH."
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Avoid mistaking an earlier sample for a report produced by this run.
        if DARWIN:
            self.path.unlink(missing_ok=True)
        try:
            self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                            stderr=subprocess.STDOUT, text=True, errors="replace",
                                            start_new_session=True)
        except OSError as error:
            self.result["detail"] = str(error)

    def finish(self) -> dict:
        if self.process is None:
            return self.result
        timeout = max(1.0, self.started + self.sample_seconds + 5 - time.monotonic()) if DARWIN else 1
        try:
            log, _ = self.process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.process.send_signal(signal.SIGINT)
            try:
                log, _ = self.process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                self.close()
                log, _ = self.process.communicate()
        if DARWIN:
            if self.path.is_file() and self.path.stat().st_size:
                frames = sample_hot_frames(self.path.read_text(encoding="utf-8", errors="replace"))
                self.result.update(status="ok" if frames else "no-samples",
                                   path=str(self.path), hot_frames=frames)
            else:
                self.result.update(status="failed", detail=log.strip())
        else:
            if self.data_path and self.process.returncode == 0:
                try:
                    report = subprocess.run(
                        [self.process.args[0], "report", "--stdio", "--no-children", "-i", str(self.data_path)],
                        capture_output=True, text=True, errors="replace", timeout=30, check=False,
                    )
                except (OSError, subprocess.SubprocessError) as error:
                    self.result.update(status="failed", detail=str(error), data_path=str(self.data_path))
                    return self.result
                log += report.stdout + report.stderr
                self.result["data_path"] = str(self.data_path)
                status = report.returncode
            else:
                status = self.process.returncode
            self.path.write_text(log, encoding="utf-8")
            self.result.update(status="ok" if status == 0 else "failed", path=str(self.path))
        return self.result

    def close(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            self.process.communicate()


def run_profile(options: argparse.Namespace, env: dict[str, str], tracks: dict[str, Path]) -> dict:
    footprints = [Footprint(label, path) for label, path in tracks.items()]
    for item in footprints:
        item.observe(initial=True)
    done = threading.Event()
    process_type = WindowsProcess if WINDOWS else PosixProcess
    process = process_type(options.command, options.cwd, env)
    cpu_profile = None

    def observe() -> None:
        while not done.is_set():
            process.observe()
            for item in footprints:
                if done.is_set():
                    break
                item.observe()
            done.wait(options.interval_ms / 1000)

    observer = threading.Thread(target=observe)
    try:
        if options.cpu_profile:
            cpu_profile = CpuProfile(options, process.pid)
        observer.start()
        try:
            wall_ms = process.wait()
        finally:
            done.set()
            observer.join()
        exit_code, cpu, memory, io, notes = process.collect()
        for item in footprints:
            item.observe()
        cpu_report = cpu_profile.finish() if cpu_profile else None
    finally:
        process.close()
        if cpu_profile:
            cpu_profile.close()

    directories = {item.label: item.report() for item in footprints}
    output_bytes = directories.get("output", {}).get("final_bytes")
    write_field = "transfer_write_bytes" if WINDOWS else "storage_write_bytes"
    written = io.get(write_field)
    return {
        "schema_version": 1,
        "platform": {"system": platform.system(), "release": platform.release(), "machine": platform.machine()},
        "command": options.command,
        "cwd": str(options.cwd),
        "exit_code": exit_code,
        "wall_ms": wall_ms,
        "cpu": cpu,
        "memory": memory,
        "io": io,
        "footprints": directories,
        "interval_ms": options.interval_ms,
        "write_amplification": {
            "counter": write_field,
            "output_bytes": output_bytes,
            "write_to_output_ratio": written / output_bytes if written is not None and output_bytes else None,
        },
        "cpu_profile": cpu_report,
        "notes": notes,
    }


def mib(value: int | None) -> str:
    return "—" if value is None else f"{value / MIB:.3f}"


def markdown_cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def markdown_report(report: dict) -> str:
    display_command = subprocess.list2cmdline if WINDOWS else shlex.join
    host = report["platform"]
    cpu, memory, io = report["cpu"], report["memory"], report["io"]
    lines = [
        "# Compiler resource profile", "",
        f"Command `{markdown_cell(display_command(report['command'])).replace(chr(96), chr(39))}`",
        "",
        f"{host['system']} {host['release']} ({host['machine']}) · exit {report['exit_code']}", "",
        "| Metric | Value |", "| --- | ---: |",
        f"| Wall (ms) | {report['wall_ms']:.3f} |",
        f"| CPU user (ms) | {cpu['user_ms']:.3f} |",
        f"| CPU sys (ms) | {cpu['sys_ms']:.3f} |",
    ]
    for values in (memory, io):
        for key, value in values.items():
            if key.endswith("_bytes"):
                lines.append(f"| {key.removesuffix('_bytes').replace('_', ' ').capitalize()} (MiB) | {mib(value)} |")
    lines += ["", f"CPU accounting uses {cpu['source']}. I/O uses {io['source']}."]
    if "rss_source" in memory:
        lines.append(f"RSS uses {memory['rss_source']}.")
    if report["footprints"]:
        lines += [
            "", "## Footprints (MiB)", "",
            "| Path label | Before | Peak | Final | Net growth | Peak allocated | Final allocated |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for label, data in report["footprints"].items():
            columns = [mib(data[key]) for key in ("baseline_bytes", "peak_bytes", "final_bytes",
                       "net_growth_bytes", "peak_allocated_bytes", "final_allocated_bytes")]
            lines.append(f"| {markdown_cell(label)} | " + " | ".join(columns) + " |")
        lines += [
            "",
            f"Footprints use a nominal {report['interval_ms']:g} ms sampling interval plus before/after scans.",
            "Short-lived files can escape sampling. Footprints measure retained data and transient occupancy.",
            "Overlapping tracked paths report their sizes independently. A dash marks unavailable counters.",
        ]
        group_rows = []
        for label, data in report["footprints"].items():
            if data["scan_errors"]:
                lines.append(f"Scan errors for {markdown_cell(label)} occurred {data['scan_errors']} times.")
            for group, sizes in data["groups"].items():
                values = " | ".join(mib(sizes[key]) for key in ("baseline_bytes", "peak_bytes", "final_bytes"))
                group_rows.append(f"| {markdown_cell(label)} | {markdown_cell(group)} | {values} |")
        if group_rows:
            lines += ["", "| Path label | Group | Before | Peak | Final |",
                      "| --- | --- | ---: | ---: | ---: |", *group_rows]
    ratio = report["write_amplification"]["write_to_output_ratio"]
    if ratio is not None:
        counter = report["write_amplification"]["counter"].replace("_", " ")
        lines += ["", f"Write amplification ({counter} / final output bytes) was **{ratio:.3f}×**.",
                  "Cumulative I/O and sampled footprint sizes cannot be added or subtracted to attribute writes."]
    if report["cpu_profile"]:
        profile = report["cpu_profile"]
        tool = profile.get("tool", "CPU profiler")
        lines += ["", "## CPU profile", "", f"{tool} · {profile['status']}"]
        if profile.get("path"):
            lines.append(f"Saved to `{profile['path']}`.")
        if profile.get("detail"):
            lines += ["", profile["detail"]]
        if profile.get("hot_frames"):
            lines += ["", "| Leaf frame | Samples |", "| --- | ---: |"]
            for frame in profile["hot_frames"]:
                lines.append(f"| {markdown_cell(frame['symbol'])} | {frame['samples']} |")
    if report["notes"]:
        lines += ["", *[f"- {note}" for note in report["notes"]]]
    return "\n".join(lines) + "\n"


def parse_options(argv: list[str] | None) -> tuple[argparse.Namespace, dict[str, str], dict[str, Path]]:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="working directory for the command")
    parser.add_argument("--cache-dir", type=Path, help="set and track KEEL_GLOBAL_CACHE_DIR")
    parser.add_argument("--temp-dir", type=Path, help="set and track TMPDIR, TMP and TEMP")
    parser.add_argument("--track", action="append", default=[], metavar="LABEL=PATH",
                        help="track a build, cache or other path (repeatable)")
    parser.add_argument("--output", type=Path, help="track a final binary and compute writes per output byte")
    parser.add_argument("--interval-ms", type=float, default=20, help="footprint polling interval (default 20 ms)")
    parser.add_argument("--json", type=Path, help="write a JSON report")
    parser.add_argument("--markdown", type=Path, help="write Markdown (default stdout if neither report is requested)")
    parser.add_argument("--cpu-profile", action="store_true", help="attach sample on macOS or perf on Linux")
    parser.add_argument("--cpu-profile-output", type=Path, help="save raw CPU output here")
    parser.add_argument("--sample-seconds", type=int, default=10, help="macOS sample duration (default 10 s)")
    parser.add_argument("--perf-mode", choices=("stat", "record"), default="stat", help="Linux perf mode")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="command and arguments after --")
    options = parser.parse_args(argv)
    if options.command[:1] == ["--"]:
        options.command.pop(0)
    if not options.command:
        parser.error("provide a command after --")
    if not (DARWIN or LINUX or WINDOWS):
        parser.error(f"unsupported operating system {sys.platform!r}")
    if not math.isfinite(options.interval_ms) or options.interval_ms <= 0 or options.sample_seconds < 1:
        parser.error("sampling interval and duration must be finite and positive")
    options.cwd = options.cwd.resolve()
    if not options.cwd.is_dir():
        parser.error(f"working directory does not exist: {options.cwd}")
    env = os.environ.copy()
    tracks = {}
    for pair in options.track:
        label, separator, path = pair.partition("=")
        if not separator or not label or not path or label in tracks:
            parser.error(f"expected a unique LABEL=PATH, got {pair!r}")
        tracks[label] = options.cwd / path
    for label, path in (("cache", options.cache_dir), ("temp", options.temp_dir), ("output", options.output)):
        if path is not None:
            if label in tracks:
                parser.error(f"duplicate tracking label {label!r}")
            tracks[label] = options.cwd / path
    if options.cache_dir:
        env["KEEL_GLOBAL_CACHE_DIR"] = str(tracks["cache"])
        tracks["cache"].mkdir(parents=True, exist_ok=True)
    elif "cache" not in tracks and env.get("KEEL_GLOBAL_CACHE_DIR"):
        tracks["cache"] = options.cwd / env["KEEL_GLOBAL_CACHE_DIR"]
    if options.temp_dir:
        tracks["temp"].mkdir(parents=True, exist_ok=True)
        env.update({name: str(tracks["temp"]) for name in ("TMPDIR", "TMP", "TEMP")})
    if options.cpu_profile_output is None:
        report_path = options.json or options.markdown
        options.cpu_profile_output = (report_path.with_suffix(".cpu.txt") if report_path
                                      else Path("compiler-cpu-profile.txt"))
    reports = [path for path in (options.json, options.markdown) if path is not None]
    if options.cpu_profile:
        reports.append(options.cpu_profile_output)
        if LINUX and options.perf_mode == "record":
            reports.append(options.cpu_profile_output.with_suffix(options.cpu_profile_output.suffix + ".data"))
    if len({path.resolve() for path in reports}) != len(reports):
        parser.error("report output paths must be distinct")
    return options, env, tracks


def main(argv: list[str] | None = None) -> int:
    try:
        options, env, tracks = parse_options(argv)
        report = run_profile(options, env, tracks)
        for path, render in ((options.json, lambda: json.dumps(report, indent=2) + "\n"),
                             (options.markdown, lambda: markdown_report(report))):
            if path is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(render(), encoding="utf-8")
        if options.json is None and options.markdown is None:
            print(markdown_report(report), end="")
    except (OSError, subprocess.SubprocessError) as error:
        print(f"profile failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    exit_code = report["exit_code"]
    return 128 - exit_code if exit_code < 0 else exit_code


if __name__ == "__main__":
    sys.exit(main())
