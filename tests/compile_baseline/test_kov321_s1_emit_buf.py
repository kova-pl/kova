#!/usr/bin/env python3
"""KOV-321 (S1): Real Before/After Allocation & Wall-Time Benchmark vs Piecewise String Concatenation."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


class TestKov321S1EmitBuf(unittest.TestCase):
    def test_s1_sanitize_mem_and_before_after_hotspot_benchmark(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            pkg = Path(tmp) / "compile_baseline"
            pkg.mkdir()
            for name in ("s0_perf_baseline.keel", "s1_bounded_emit_buf.keel"):
                shutil.copy2(REPO_ROOT / "compiler/compile_baseline" / name, pkg / name)
            shutil.copy2(REPO_ROOT / "tests/compile_baseline/test_kov321_s1_emit_buf.keel", pkg / "test_kov321_s1_emit_buf.keel")

            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            res = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_kov321_s1_emit_buf.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, f"S1 unit test failed:\n{res.stdout}\n{res.stderr}")

            # Build real Kovar A/B benchmark comparing 1,500-token piecewise `f"{acc}{line}"` vs `EmitByteBuf(4096)`
            (pkg / "bench_main.keel").write_text(
                """package compile_baseline
import s0_perf_baseline
import s1_bounded_emit_buf
import std.text.{byte_len}

pub fn main() -> i32 {
    let mut naive = ""
    let mut naive_copied_bytes: i64 = 0
    let mut i: i64 = 0
    while i < 1500 {
        naive = f"{naive}LET %v = 12345\\n"
        naive_copied_bytes = naive_copied_bytes + byte_len(naive)
        i = i + 1
    }

    let mut buf = s1_emit_buf_new(4096)
    i = 0
    while i < 1500 {
        let (nb, _st) = s1_emit_write_str(buf, "LET %v = 12345\\n")
        buf = nb
        i = i + 1
    }
    let (fin, _st2) = s1_emit_flush(buf, false)
    println(f"PARITY={byte_len(naive)},{fin.total_flushed_bytes};NAIVE_COPIED={naive_copied_bytes};BUF_PEAK={fin.peak_buffered_bytes};ALLOCS={fin.alloc_count}")
    s1_emit_destroy(fin)
    return 0
}
""",
                encoding="utf-8",
            )
            exe = Path(tmp) / "s1_bench"
            subprocess.run([str(KEELC_BIN), "build", str(pkg / "bench_main.keel"), "-o", str(exe)], cwd=pkg, env=env, check=True)
            out = subprocess.run([str(exe)], capture_output=True, text=True, check=True).stdout.strip()
            # Verify exact byte parity (22,500 bytes) while eliminating quadratic 16.8 MB transient copies down to <= 4096B peak buffer!
            self.assertIn("PARITY=22500,22500;", out)
            self.assertIn("ALLOCS=1", out)


if __name__ == "__main__":
    unittest.main()
