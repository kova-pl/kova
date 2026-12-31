#!/usr/bin/env python3
"""Tests for single-source C/Kova ABI layout generator and drift guard."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
GEN_SCRIPT = ROOT / "scripts/gen_abi_layouts.py"
SPEC_PATH = ROOT / "runtime/abi/abi_layout_spec.json"
C_TEST = ROOT / "tests/wave053/tier_b5/abi_layout_static_assert_test.c"
KOVA_OUT = ROOT / "runtime/abi/layout_consts.kova"
C_OUT = ROOT / "runtime/abi/include/kova/runtime/abi_layout_asserts.h"


class AbiLayoutGenTest(unittest.TestCase):
    def test_check_passes_on_repo(self):
        proc = subprocess.run(
            [sys.executable, "-B", str(GEN_SCRIPT), "--check"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("ABI layouts OK", proc.stdout)

    def test_c_kova_generated_parity_and_pure_lf(self):
        c_bytes = C_OUT.read_bytes()
        k_bytes = KOVA_OUT.read_bytes()
        self.assertNotIn(b"\r", c_bytes)
        self.assertNotIn(b"\r", k_bytes)
        self.assertIn(b"KOVA_ABI_LAYOUT_FINGERPRINT_U64", c_bytes)
        self.assertIn(b"ABI_LAYOUT_FINGERPRINT", k_bytes)

    def test_drift_detection_fails_on_mutated_mirror(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
            for rel in (
                "runtime/coro/stackless.kova",
                "runtime/sched/manager.kova",
                "runtime/sync/task_groups.kova",
                "runtime/io/watch.kova",
            ):
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / rel, dst)

            sl = root / "runtime/coro/stackless.kova"
            sl.write_text(
                sl.read_text(encoding="utf-8").replace(
                    "const SL_SCOPE_CHILD_ARG: usize = 16",
                    "const SL_SCOPE_CHILD_ARG: usize = 24",
                    1,
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, "-B", str(GEN_SCRIPT), "--check", "--root", str(root)],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("SL_SCOPE_CHILD_ARG", proc.stderr)
            self.assertEqual(len(spec["records"]), 18)

    def test_overlap_validation_rejects_bad_spec(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
            bad["records"][0]["fields"][1]["offset"] = 4
            bad_path = Path(tmp) / "bad.json"
            bad_path.write_text(json.dumps(bad), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, "-B", str(GEN_SCRIPT), "--spec", str(bad_path), "--check", "--skip-mirrors"],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("overlaps", proc.stderr)

    def test_c11_static_assert_parity_compiles_and_runs(self):
        cc = shutil.which("cc") or shutil.which("clang")
        if not cc:
            self.skipTest("no C compiler on PATH")
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "abi_layout_static_assert_test"
            build = subprocess.run(
                [
                    cc, "-std=c11", "-Wall", "-Wextra", "-Werror",
                    f"-I{ROOT / 'runtime/abi/include'}",
                    f"-I{ROOT / 'runtime/native'}",
                    str(C_TEST),
                    "-o", str(exe),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(build.returncode, 0, msg=build.stderr + build.stdout)
            run = subprocess.run([str(exe)], capture_output=True, text=True, check=True)
            self.assertIn("ABI layout static_assert parity OK", run.stdout)
            self.assertIn("task_alloc=1024B", run.stdout)


if __name__ == "__main__":
    unittest.main()
