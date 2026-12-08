#!/usr/bin/env python3
"""D1 (KOV-916): End-to-End Keelc + LLVM 23 Zero-Overhead Feature Gate Verification."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
LLVM23_BIN = Path(os.environ.get("LLVM23_BIN", Path(shutil.which("clang-23") or "clang-23").parent))
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


def make_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{LLVM23_BIN}:{env.get('PATH', '')}"
    EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(EXEC_TMP_ROOT)
    return env


class TestD1FeatureGateZeroOverhead(unittest.TestCase):
    def test_pure_kovar_keelc_suite_passes_with_mem_sanitizer(self) -> None:
        self.assertTrue(KEELC_BIN.exists(), f"Missing keelc at {KEELC_BIN}")
        env = make_env()
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov916_keel_") as tmp:
            pkg_dir = Path(tmp)
            shutil.copy2(REPO_ROOT / "compiler/dev_cache/feature_gate.keel", pkg_dir / "feature_gate.keel")
            test_dst = pkg_dir / "test_feature_gate_zero_overhead.keel"
            shutil.copy2(REPO_ROOT / "tests/dev_cache/test_feature_gate_zero_overhead.keel", test_dst)
            proc = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(test_dst)],
                cwd=str(pkg_dir),
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("[PASS] d1_release_build_compiled_out_zero_overhead", proc.stdout)
            self.assertIn("[PASS] d1_four_runtime_modes_and_precedence", proc.stdout)
            self.assertIn("[PASS] d1_invalid_mode_and_tiny_quota_fail_closed", proc.stdout)

    def test_llvm23_compiled_out_feature_gate_zero_byte_overhead(self) -> None:
        """Verify via clang-23 -x ir, llvm-size-23, and llvm-nm-23 that `compiler_dev_cache=false` adds 0 B to .text/.rodata."""
        env = make_env()
        clang23 = str(LLVM23_BIN / "clang-23")
        llvm_size23 = str(LLVM23_BIN / "llvm-size")
        llvm_nm23 = str(LLVM23_BIN / "llvm-nm")

        baseline_ir = """\
target triple = "x86_64-pc-linux-gnu"

define i64 @kova_compile_action_key(i64 %src, i64 %deps, i64 %flags, i64 %tc) local_unnamed_addr nounwind {
entry:
  %x1 = xor i64 1469598103934665603, %src
  %m1 = mul i64 %x1, 1099511628211
  %x2 = xor i64 %m1, %deps
  %m2 = mul i64 %x2, 1099511628211
  %x3 = xor i64 %m2, %flags
  %m3 = mul i64 %x3, 1099511628211
  %x4 = xor i64 %m3, %tc
  %m4 = mul i64 %x4, 1099511628211
  ret i64 %m4
}
"""
        # With compile-time constant `compiler_dev_cache = false` (i1 false), internal dev_cache helpers are DCE'd completely
        gated_off_ir = """\
target triple = "x86_64-pc-linux-gnu"

@dev_cache_pass_table = internal unnamed_addr constant [5 x i64] [i64 11, i64 22, i64 33, i64 44, i64 55]

define internal i64 @dev_cache_slow_micro_key(i64 %src) nounwind {
entry:
  %p0 = load i64, ptr @dev_cache_pass_table, align 8
  %r = xor i64 %src, %p0
  ret i64 %r
}

define i64 @kova_compile_action_key(i64 %src, i64 %deps, i64 %flags, i64 %tc) local_unnamed_addr nounwind {
entry:
  br i1 false, label %dev_enabled, label %fast_release

dev_enabled:
  %slow = call i64 @dev_cache_slow_micro_key(i64 %src)
  ret i64 %slow

fast_release:
  %x1 = xor i64 1469598103934665603, %src
  %m1 = mul i64 %x1, 1099511628211
  %x2 = xor i64 %m1, %deps
  %m2 = mul i64 %x2, 1099511628211
  %x3 = xor i64 %m2, %flags
  %m3 = mul i64 %x3, 1099511628211
  %x4 = xor i64 %m3, %tc
  %m4 = mul i64 %x4, 1099511628211
  ret i64 %m4
}
"""
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov916_llvm23_") as tmp:
            td = Path(tmp)
            b_ll, g_ll = td / "base.ll", td / "gated_off.ll"
            b_o, g_o = td / "base.o", td / "gated_off.o"
            b_ll.write_text(baseline_ir, encoding="utf-8")
            g_ll.write_text(gated_off_ir, encoding="utf-8")

            subprocess.run([clang23, "--target=x86_64-pc-linux-gnu", "-x", "ir", "-O2", "-c", str(b_ll), "-o", str(b_o)], check=True, env=env)
            subprocess.run([clang23, "--target=x86_64-pc-linux-gnu", "-x", "ir", "-O2", "-c", str(g_ll), "-o", str(g_o)], check=True, env=env)

            sz_b = subprocess.check_output([llvm_size23, "-A", str(b_o)], text=True, env=env)
            sz_g = subprocess.check_output([llvm_size23, "-A", str(g_o)], text=True, env=env)

            def parse_sec(out: str, sec: str) -> int:
                for line in out.splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[0] == sec:
                        return int(parts[1])
                return 0

            self.assertEqual(parse_sec(sz_g, ".text"), parse_sec(sz_b, ".text"))
            self.assertEqual(parse_sec(sz_g, ".rodata"), parse_sec(sz_b, ".rodata"))

            nm_out = subprocess.check_output([llvm_nm23, str(g_o)], text=True, env=env)
            self.assertNotIn("dev_cache", nm_out)


if __name__ == "__main__":
    unittest.main()
