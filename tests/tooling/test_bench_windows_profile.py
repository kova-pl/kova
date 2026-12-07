import contextlib
import ctypes
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
try:
    import bench_windows_profile as profile
finally:
    sys.path.pop(0)


class Win32LayoutTests(unittest.TestCase):
    def assert_layout(self, structure, size, offsets):
        self.assertEqual(ctypes.sizeof(structure), size)
        for field, offset in offsets.items():
            with self.subTest(structure=structure.__name__, field=field):
                self.assertEqual(getattr(structure, field).offset, offset)

    def test_accounting_structures(self):
        self.assert_layout(profile.BasicAccounting, 48, {
            "total_user_time": 0, "total_kernel_time": 8, "page_faults": 32,
            "total_processes": 36, "active_processes": 40, "terminated_processes": 44,
        })
        self.assert_layout(profile.IoCounters, 48, {
            "read_operations": 0, "write_operations": 8, "other_operations": 16,
            "read_bytes": 24, "write_bytes": 32, "other_bytes": 40,
        })
        self.assert_layout(profile.BasicAndIoAccounting, 96, {"basic": 0, "io": 48})

    def test_pointer_sized_structures(self):
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            self.assert_layout(profile.BasicLimits, 64, {
                "flags": 16, "min_working_set": 24, "active_process_limit": 40, "affinity": 48,
            })
            self.assert_layout(profile.ExtendedLimits, 144, {
                "io": 64, "process_memory_limit": 112, "peak_process_memory": 128, "peak_job_memory": 136,
            })
            self.assert_layout(profile.StartupInfo, 104, {"flags": 60, "stdin": 80, "stderr": 96})
            self.assert_layout(profile.ProcessInfo, 24, {"process": 0, "thread": 8, "pid": 16})
        else:
            self.assert_layout(profile.BasicLimits, 48, {
                "flags": 16, "min_working_set": 20, "active_process_limit": 28, "affinity": 32,
            })
            self.assert_layout(profile.ExtendedLimits, 112, {
                "io": 48, "process_memory_limit": 96, "peak_process_memory": 104, "peak_job_memory": 108,
            })
            self.assert_layout(profile.StartupInfo, 68, {"flags": 44, "stdin": 56, "stderr": 64})
            self.assert_layout(profile.ProcessInfo, 16, {"process": 0, "thread": 4, "pid": 8})

    def test_counter_units_and_width(self):
        accounting = profile.BasicAndIoAccounting()
        accounting.basic.total_user_time = 125_000
        accounting.basic.total_kernel_time = 50_000
        accounting.basic.total_processes = 2
        accounting.io.read_bytes = 3 * profile.MIB
        accounting.io.write_bytes = 4097 * profile.MIB
        accounting.io.write_operations = 2**32 + 17
        limits = profile.ExtendedLimits()
        limits.peak_process_memory = 128 * profile.MIB
        limits.peak_job_memory = 192 * profile.MIB
        result = profile.collect_metrics(accounting, limits, 47.25, profile.MIB // 2, profile.MIB, 512)
        self.assertEqual(result["cpu_user_ms"], 12.5)
        self.assertEqual(result["cpu_kernel_ms"], 5)
        self.assertEqual(result["job_processes"], 2)
        self.assertEqual(result["peak_process_mem_mb"], 128)
        self.assertEqual(result["peak_job_mem_mb"], 192)
        self.assertEqual(result["io_write_ops"], 2**32 + 17)
        self.assertEqual(result["io_write_bytes"], 4097 * profile.MIB)
        self.assertEqual(result["io_write_mb"], 4097)
        self.assertEqual(result["io_read_mb"], 3)
        self.assertEqual(result["temp_dir_peak_mb"], 0.5)
        self.assertEqual(result["cache_dir_final_mb"], 1)
        self.assertEqual(result["output_binary_kb"], 0.5)


class CliAndReportTests(unittest.TestCase):
    args = ["--compiler", "example compiler/kova.exe", "--json", "result.json", "--markdown", "result.md"]

    def test_defaults_and_suite_selection(self):
        args = profile.parse_args(self.args)
        self.assertEqual(args.compiler, Path("example compiler/kova.exe"))
        self.assertEqual(args.packages, 20)
        self.assertEqual(args.suite, profile.SUITES)
        self.assertTrue(args.timings)
        args = profile.parse_args([
            *self.args, "--suite", "wasm", "--suite", "single", "--suite", "wasm",
            "--repeat", "3", "--no-timings", "--check-wpr",
        ])
        self.assertEqual(args.suite, ("wasm", "single"))
        self.assertEqual(args.repeat, 3)
        self.assertFalse(args.timings)
        self.assertTrue(args.check_wpr)

    def test_rejects_invalid_arguments(self):
        for extra in (
            ["--repeat", "0"], ["--packages", "1"], ["--suite", "unknown"],
            ["--timeout", "inf"], ["--temp-sample-ms", "0"], ["--markdown", "./result.json"],
        ):
            with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    profile.parse_args([*self.args, *extra])
                self.assertEqual(error.exception.code, 2)

    @unittest.skipIf(sys.platform == "win32", "the live CLI is available on Windows")
    def test_cli_explains_windows_requirement(self):
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(profile.main(self.args), 2)
        self.assertIn("requires native Windows", stderr.getvalue())

    def test_extracts_only_the_kova_phase_report(self):
        stdout = '42\n {"project_resolve_us":13,"lld_link_us":40}\n{broken\n{"other":7}\n'
        self.assertEqual(profile.timing_report(stdout), {"project_resolve_us": 13, "lld_link_us": 40})
        self.assertIsNone(profile.timing_report("program output\n"))

    def test_report_keeps_failed_rows_and_renders_median_speedups(self):
        rows = []
        for repetition, (cold, warm) in enumerate(((100, 20), (200, 80)), start=1):
            for scenario, duration in (("cold", cold), ("warm", warm)):
                rows.append({
                    "suite": "monorepo", "scenario": scenario, "cache_accel": "1",
                    "repeat": repetition, "status": "ok", "wall_ms": duration,
                    "peak_job_mem_mb": 128.25, "io_write_ops": 17,
                })
        rows.append({
            "suite": "monorepo", "scenario": "private-body-edit", "cache_accel": "1",
            "repeat": 1, "status": "error", "error": "link | failure\nmore info",
        })
        summaries = list(profile.speedups(rows))
        self.assertEqual(summaries, [{
            "comparison": "Monorepo cold / warm (accel=1)", "baseline_ms": 150.0,
            "candidate_ms": 50.0, "speedup": 3.0,
        }])
        contents = profile.render_markdown({
            "environment": {
                "platform": "Windows", "logical_cpus": 20, "compiler_version": "kova test",
                "recorded_utc": "2026-01-01T00:00:00Z", "packages": 20, "json_records": 10_000,
                "temp_sample_ms": 20, "wpr_available": True,
            },
            "results": rows, "speedups": summaries,
        })
        self.assertIn("| Peak job MiB |", contents)
        self.assertIn("| 128.250 |", contents)
        self.assertIn("| 17 |", contents)
        self.assertIn("| private-body-edit | 1 | 1 | error | — |", contents)
        self.assertIn("150.000 | 50.000 | 3.000×", contents)
        self.assertIn(r"link \| failure more info", contents)
        self.assertIn("WPR available on PATH: yes", contents)
        self.assertTrue(contents.endswith("\n"))


@unittest.skipUnless(sys.platform == "win32", "requires Win32 Job Objects")
class NativeJobTests(unittest.TestCase):
    def test_counts_worker_after_root_exits(self):
        child = (
            "import pathlib, sys, time; "
            "time.sleep(0.15); "
            "data = bytearray(24 * 1024 * 1024); "
            "pathlib.Path(sys.argv[1]).write_bytes(data[:2 * 1024 * 1024]); "
            "print('worker finished')"
        )
        parent = (
            "import subprocess, sys; "
            "assert sys.stdin.buffer.read() == b'seed'; "
            "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]])"
        )
        with tempfile.TemporaryDirectory(prefix="job profile ") as scratch:
            work = Path(scratch)
            temp = work / "temp"
            temp.mkdir()
            command = [sys.executable, "-c", parent, child, str(temp / "worker.bin")]
            result = profile.JobProfiler(15, 10).run(command, work, dict(os.environ), temp, [],
                                                     stdin=b"seed")
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertIn("worker finished", result["stdout"])
        self.assertGreaterEqual(result["job_processes"], 2)
        self.assertGreaterEqual(result["wall_ms"], 150)
        self.assertGreaterEqual(result["io_write_bytes"], 2 * profile.MIB)
        self.assertGreater(result["io_write_ops"], 0)
        self.assertGreaterEqual(result["peak_process_mem_mb"], 24)
        self.assertGreaterEqual(result["peak_job_mem_mb"], result["peak_process_mem_mb"])
        self.assertGreaterEqual(result["temp_dir_peak_mb"], 2)


if __name__ == "__main__":
    unittest.main()
