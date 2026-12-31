# verify_cmd: python3 -B scripts/audit_stage1_boundaries.py && python3 -B scripts/audit_std_core_boundaries.py && python3 -B scripts/check_arch_ratchet.py && python3 -B scripts/check_cpp_loc_guard.py && python3 -m unittest tests/tooling/test_ci_telemetry_rss_ratchet.py && git diff --check
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci_telemetry_rss_ratchet.py"


def _load_ratchet_module():
    spec = importlib.util.spec_from_file_location("ci_telemetry_rss_ratchet", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def report(rss=100.0):
    return {"schema": "keel.build-timings.v1", "total_wall_us": 12500,
            "peak_rss_mib": rss, "cache_hit_rate": 0.75, "rechecked_fns": 4,
            "recompiled_cgus": 2, **{phase: 100 for phase in (
                "parse_us", "typecheck_us", "borrowcheck_us", "pir_lower_us",
                "cgu_lower_us", "llvm_opt_us", "link_us")}}


def monorepo_report(cold_rss=320.0, leaf_rss=180.0):
    return {
        "packages": 20,
        "source_lines": 1800,
        "repeat": 1,
        "peak_rss_mib": max(cold_rss, leaf_rss),
        "cold": {"wall_ms": 1400.0, "peak_rss_mib": cold_rss},
        "leaf_body_edit": {"wall_ms": 420.0, "peak_rss_mib": leaf_rss},
        "root_interface_edit": {"wall_ms": 750.0, "peak_rss_mib": leaf_rss},
        "worktree2_cold": {"wall_ms": 380.0, "peak_rss_mib": leaf_rss},
    }


class TelemetryRatchetTests(unittest.TestCase):
    def invoke(self, payload, *extra):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "timings.json"
            path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
            return subprocess.run([sys.executable, str(SCRIPT), "--timings-json", str(path), *extra],
                                  text=True, capture_output=True, check=False)

    def test_passes_below_ceiling_and_formats_summary(self):
        result = self.invoke(report(), "--max-rss-mib", "101")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Peak RSS | 100.0 MiB", result.stdout)
        self.assertIn("Cache hit rate | 75.0%", result.stdout)

    def test_fails_above_ceiling(self):
        result = self.invoke(report(100.1), "--max-rss-mib", "100")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Peak RSS ratchet exceeded", result.stderr)

    def test_missing_and_invalid_json(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.json"
            result = subprocess.run([sys.executable, str(SCRIPT), "--timings-json", str(missing)],
                                    text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 2)
            result = subprocess.run([sys.executable, str(SCRIPT), "--timings-json", str(missing),
                                     "--allow-missing-timings"], text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0)
            invalid = Path(directory) / "invalid.json"
            invalid.write_text("{}\n", encoding="utf-8")
            result = subprocess.run([sys.executable, str(SCRIPT), "--timings-json", str(invalid)],
                                    text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 2)

    def test_monorepo_json_passes_and_fails_ratchet(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "monorepo.json"
            path.write_text(json.dumps(monorepo_report(cold_rss=512.0, leaf_rss=256.0)), encoding="utf-8")
            ok = subprocess.run(
                [sys.executable, str(SCRIPT), "--monorepo-json", str(path), "--max-rss-mib", "2048.0"],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertIn("Peak RSS | 512.0 MiB", ok.stdout)

            fail = subprocess.run(
                [sys.executable, str(SCRIPT), "--monorepo-json", str(path), "--max-rss-mib", "400.0"],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(fail.returncode, 1)
            self.assertIn("Monorepo Peak RSS ratchet exceeded", fail.stderr)

    def test_aggregate_rss_cmd_passes_fails_and_propagates_exit(self):
        ok = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--max-rss-mib",
                "12288.0",
                "--aggregate-rss-cmd",
                "--",
                sys.executable,
                "-c",
                "print('hello-agg')",
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("hello-agg", ok.stdout)
        self.assertIn("Peak aggregate RSS |", ok.stdout)

        fail_rss = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--max-rss-mib",
                "0.1",
                "--aggregate-rss-cmd",
                "--",
                sys.executable,
                "-c",
                "x = bytearray(2 * 1024 * 1024); print(len(x))",
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(fail_rss.returncode, 1)
        self.assertIn("Aggregate Peak RSS ratchet exceeded", fail_rss.stderr)

        fail_exit = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--max-rss-mib",
                "12288.0",
                "--aggregate-rss-cmd",
                "--",
                sys.executable,
                "-c",
                "import sys; sys.exit(7)",
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(fail_exit.returncode, 7)

    def test_aggregate_rss_fails_closed_when_measurement_unavailable(self):
        mod = _load_ratchet_module()
        with (
            mock.patch.object(mod, "_sample_process_tree_rss_mib", return_value=(0.0, False)),
            mock.patch.object(mod.os, "wait4", create=True, side_effect=AttributeError),
            mock.patch.object(mod, "hasattr", create=True, side_effect=lambda obj, name: False if (obj is mod.os and name == "wait4") else hasattr(obj, name)),
        ):
            rc, rss, elapsed, available = mod.run_aggregate_rss_command_with_status(
                [sys.executable, "-c", "pass"]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(rss, 0.0)
            self.assertGreaterEqual(elapsed, 0.0)
            self.assertFalse(available)
            with self.assertRaisesRegex(RuntimeError, "measurement_available=False"):
                mod.run_aggregate_rss_command([sys.executable, "-c", "pass"])

    def test_aggregate_rss_uses_platform_sampler_without_wait4(self):
        mod = _load_ratchet_module()
        with (
            mock.patch.object(mod, "_sample_process_tree_rss_mib", return_value=(42.5, True)),
            mock.patch.object(mod, "hasattr", create=True, side_effect=lambda obj, name: False if (obj is mod.os and name == "wait4") else hasattr(obj, name)),
        ):
            rc, rss, _, available = mod.run_aggregate_rss_command_with_status(
                [sys.executable, "-c", "pass"]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(available)
            self.assertAlmostEqual(rss, 42.5, places=3)

    def test_windows_backend_reports_unavailable_on_non_windows(self):
        mod = _load_ratchet_module()
        rss, available = mod._sample_windows_tree_rss_mib(os.getpid())
        if sys.platform == "win32":
            self.assertTrue(available)
            self.assertGreater(rss, 0.0)
        else:
            self.assertFalse(available)
            self.assertEqual(rss, 0.0)

    def test_windows_backend_snapshot_failure_and_working_set_only(self):
        import ctypes
        import types

        mod = _load_ratchet_module()

        def _make_fake_kernel32(*, snapshot_handle, proc_entries, mem_by_pid):
            class _Fn:
                def __init__(self, impl):
                    self._impl = impl
                    self.restype = None
                    self.argtypes = None

                def __call__(self, *args):
                    return self._impl(*args)

            idx = {"i": 0}
            closed = []

            def _snapshot(flags, pid):
                return snapshot_handle

            def _first(snap, entry_ptr):
                if not proc_entries:
                    return 0
                idx["i"] = 1
                pid, ppid = proc_entries[0]
                entry = entry_ptr._obj
                entry.th32ProcessID = pid
                entry.th32ParentProcessID = ppid
                return 1

            def _next(snap, entry_ptr):
                if idx["i"] >= len(proc_entries):
                    return 0
                pid, ppid = proc_entries[idx["i"]]
                idx["i"] += 1
                entry = entry_ptr._obj
                entry.th32ProcessID = pid
                entry.th32ParentProcessID = ppid
                return 1

            def _open(access, inherit, pid):
                return pid if pid in mem_by_pid else 0

            def _mem(handle, counters_ptr, size):
                if handle not in mem_by_pid:
                    return 0
                ws, peak_ws = mem_by_pid[handle]
                c = counters_ptr._obj
                c.WorkingSetSize = ws
                c.PeakWorkingSetSize = peak_ws
                return 1

            def _close(handle):
                closed.append(handle)
                return 1

            return types.SimpleNamespace(
                CreateToolhelp32Snapshot=_Fn(_snapshot),
                Process32FirstW=_Fn(_first),
                Process32NextW=_Fn(_next),
                OpenProcess=_Fn(_open),
                K32GetProcessMemoryInfo=_Fn(_mem),
                CloseHandle=_Fn(_close),
            ), closed

        # 1. Snapshot failure -> unavailable (must NOT return available=True with 0.0).
        bad_snap, _ = _make_fake_kernel32(
            snapshot_handle=ctypes.c_void_p(-1).value,
            proc_entries=[(100, 1)],
            mem_by_pid={100: (10 * 1024 * 1024, 90 * 1024 * 1024)},
        )
        with (
            mock.patch.object(mod.sys, "platform", "win32"),
            mock.patch.object(mod.ctypes, "WinDLL", return_value=bad_snap, create=True),
        ):
            self.assertEqual(mod._sample_windows_tree_rss_mib(100), (0.0, False))

        # 2. All OpenProcess calls failing -> unavailable.
        unreadable, _ = _make_fake_kernel32(
            snapshot_handle=42,
            proc_entries=[(100, 1)],
            mem_by_pid={},
        )
        with (
            mock.patch.object(mod.sys, "platform", "win32"),
            mock.patch.object(mod.ctypes, "WinDLL", return_value=unreadable, create=True),
        ):
            self.assertEqual(mod._sample_windows_tree_rss_mib(100), (0.0, False))

        # 3. Simultaneous WorkingSetSize summed; historical PeakWorkingSetSize ignored.
        good, closed = _make_fake_kernel32(
            snapshot_handle=99,
            proc_entries=[(100, 1), (200, 100), (999, 1)],
            mem_by_pid={
                100: (10 * 1024 * 1024, 90 * 1024 * 1024),
                200: (20 * 1024 * 1024, 80 * 1024 * 1024),
                999: (50 * 1024 * 1024, 50 * 1024 * 1024),
            },
        )
        with (
            mock.patch.object(mod.sys, "platform", "win32"),
            mock.patch.object(mod.ctypes, "WinDLL", return_value=good, create=True),
        ):
            rss, available = mod._sample_windows_tree_rss_mib(100)
        self.assertTrue(available)
        self.assertAlmostEqual(rss, 30.0, places=3)
        self.assertIn(99, closed)
        self.assertIn(100, closed)
        self.assertIn(200, closed)


if __name__ == "__main__":
    unittest.main()
