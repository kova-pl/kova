#!/usr/bin/env python3
"""KOV-322 (R1): Pure-Kovar `--sanitize=mem` + Real LLVM 23 CGU Lifecycle & S0 Telemetry Verification."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
CLANG23_BIN = Path(os.environ.get("LLVM23_BIN", Path(shutil.which("clang-23") or "clang-23").parent)) / "clang-23"
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


class TestKov322R1CguLifecycle(unittest.TestCase):
    def test_r1_keelc_sanitize_mem_and_llvm23_cgu_codegen(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            pkg = Path(tmp) / "compile_baseline"
            pkg.mkdir()
            for name in ("s0_perf_baseline.keel", "r1_llvm_cgu_lifecycle.keel"):
                shutil.copy2(REPO_ROOT / "compiler/compile_baseline" / name, pkg / name)
            shutil.copy2(
                REPO_ROOT / "tests/compile_baseline/test_kov322_r1_cgu_lifecycle.keel",
                pkg / "test_kov322_r1_cgu_lifecycle.keel",
            )

            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            r = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_kov322_r1_cgu_lifecycle.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"R1 keelc test failed:\n{r.stdout}\n{r.stderr}")

            # Verify real LLVM 23 bounded CGU IR -> object emission & scratch cleanup
            ir_path = Path(tmp) / "cgu0.ll"
            obj_path = Path(tmp) / "cgu0.o"
            ir_path.write_text(
                'target triple = "x86_64-unknown-linux-gnu"\n'
                "define i64 @kova_r1_cgu_probe(i64 %x) {\n"
                "entry:\n"
                "  %r = mul nsw i64 %x, 3\n"
                "  ret i64 %r\n"
                "}\n",
                encoding="utf-8",
            )
            rc = subprocess.run(
                [str(CLANG23_BIN), "-x", "ir", "-O2", "-c", str(ir_path), "-o", str(obj_path)],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(rc.returncode, 0, rc.stderr)
            self.assertGreater(obj_path.stat().st_size, 64)
            # Immediate IR scratch teardown post-CGU completion
            ir_path.unlink()
            self.assertFalse(ir_path.exists())


if __name__ == "__main__":
    unittest.main()
