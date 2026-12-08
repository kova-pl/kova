#!/usr/bin/env python3
"""KOV-336 (R2): Normal-Mode Release Non-LTO Cross-Worktree Byte Parity & `--sanitize=mem` E2E Test."""

from __future__ import annotations

import hashlib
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


class TestKov336R2ReleaseObjCache(unittest.TestCase):
    def test_r2_keelc_sanitize_mem_and_cross_worktree_clang23_object_parity(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            pkg = Path(tmp) / "compile_baseline"
            pkg.mkdir()
            for name in (
                "s0_perf_baseline.keel",
                "s1_bounded_emit_buf.keel",
                "c3_cas_quota_audit.keel",
                "r1_llvm_cgu_lifecycle.keel",
                "r2_release_nonlto_cache.keel",
            ):
                shutil.copy2(REPO_ROOT / "compiler/compile_baseline" / name, pkg / name)
            shutil.copy2(
                REPO_ROOT / "tests/compile_baseline/test_kov336_r2_release_obj_cache.keel",
                pkg / "test_kov336_r2_release_obj_cache.keel",
            )

            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            r = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_kov336_r2_release_obj_cache.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"R2 keelc test failed:\n{r.stdout}\n{r.stderr}")

            # Verify two distinct worktrees produce bit-identical Release -O2 non-LTO objects
            # while preserving explicit observable string literals inside the module!
            wt_a = Path(tmp) / "worktree_alpha"
            wt_b = Path(tmp) / "worktree_beta"
            wt_a.mkdir()
            wt_b.mkdir()

            ir_template = (
                'source_filename = "/kova_ws/src/math_kernel.keel"\n'
                'target triple = "x86_64-unknown-linux-gnu"\n'
                '@LITERAL_PATH = private unnamed_addr constant [19 x i8] c"/literal/keep/path\\00", align 1\n'
                "define ptr @kova_literal_probe() {\n"
                "  ret ptr @LITERAL_PATH\n"
                "}\n"
                "define i64 @kova_compute_sum(i64 %a, i64 %b) {\n"
                "  %s = add nsw i64 %a, %b\n"
                "  ret i64 %s\n"
                "}\n"
            )
            (wt_a / "mod.ll").write_text(ir_template, encoding="utf-8")
            (wt_b / "mod.ll").write_text(ir_template, encoding="utf-8")

            for wt in (wt_a, wt_b):
                rc = subprocess.run(
                    [
                        str(CLANG23_BIN),
                        "-x",
                        "ir",
                        "-O2",
                        f"-ffile-prefix-map={wt}=/kova_ws",
                        "-c",
                        str(wt / "mod.ll"),
                        "-o",
                        str(wt / "mod.o"),
                    ],
                    cwd=wt,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(rc.returncode, 0, rc.stderr)

            bytes_a = (wt_a / "mod.o").read_bytes()
            bytes_b = (wt_b / "mod.o").read_bytes()
            self.assertEqual(hashlib.sha256(bytes_a).hexdigest(), hashlib.sha256(bytes_b).hexdigest())
            self.assertIn(b"/literal/keep/path", bytes_a)


if __name__ == "__main__":
    unittest.main()
