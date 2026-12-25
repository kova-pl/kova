"""Regression tests ensuring CGU shard fallback does not invoke lil_try_direct twice."""

from __future__ import annotations

from collections import Counter
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()
FALLBACK_RE = re.compile(r"^kova [^\s]+ fallback cgu=([^:\s]+):", re.MULTILINE)

SAMPLE_PROGRAM = """package main

import std.io.{println}

fn helper_a(x: i64) -> i64 { return x * 3 + 1 }
fn helper_b(x: i64) -> i64 { return x * 5 + 2 }
fn helper_c(x: i64) -> i64 { return x * 7 + 3 }
fn helper_d(x: i64) -> i64 { return x * 11 + 4 }

fn main() {
    let mut s = 0
    for i in 0..10 {
        s += helper_a(i) + helper_b(i) + helper_c(i) + helper_d(i)
    }
    println(f"sum={s}")
}
"""


class CguShardDirectFallbackTests(unittest.TestCase):
    def test_lil_compile_shard_bypasses_duplicate_lil_try_direct(self) -> None:
        source = (ROOT / "compiler/llvm_lower_cgu.kova").read_text(encoding="utf-8")

        fn_llvm = re.search(r"fn lil_emit_pir_object_llvm\(", source)
        self.assertIsNotNone(fn_llvm, "lil_emit_pir_object_llvm helper must exist")

        emit_match = re.search(
            r"pub fn lil_emit_pir_object\(.*?\n\}",
            source,
            re.DOTALL,
        )
        self.assertIsNotNone(emit_match, "pub fn lil_emit_pir_object must remain intact")
        emit_body = emit_match.group(0)
        self.assertIn("lil_try_direct(", emit_body)
        self.assertIn("lil_emit_pir_object_llvm(", emit_body)

        shard_match = re.search(
            r"fn lil_compile_shard\(.*?\n\}",
            source,
            re.DOTALL,
        )
        self.assertIsNotNone(shard_match, "fn lil_compile_shard must exist")
        shard_body = shard_match.group(0)
        self.assertEqual(shard_body.count("lil_try_direct("), 1)
        self.assertIn("lil_emit_pir_object_llvm(", shard_body)
        self.assertNotIn("lil_emit_pir_object(", shard_body)

    def test_multi_shard_direct_fallback_logs_at_most_once_per_cgu(self) -> None:
        if not COMPILER.is_file():
            self.skipTest(f"Stage-1 compiler not present at {COMPILER}")

        with tempfile.TemporaryDirectory(prefix="kova-cgu-fallback-") as td:
            work = Path(td).resolve()
            src = work / "main.kova"
            out_bin = work / f"app{EXE}"
            src.write_text(SAMPLE_PROGRAM, encoding="utf-8")

            env = dict(
                os.environ,
                KOVA_NO_CACHE="1",
                KOVA_DEBUG_BACKEND="direct",
                KOVA_DIRECT_TRACE="1",
                KOVA_CGU_MODE="consistent-hash",
                KOVA_CGU_COUNT="2",
            )
            build = subprocess.run(
                [str(COMPILER), "build", str(src), "-o", str(out_bin), "-O0"],
                cwd=work,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            self.assertEqual(
                build.returncode,
                0,
                f"multi-shard build failed:\nstdout:\n{build.stdout}\nstderr:\n{build.stderr}",
            )
            counts = Counter(FALLBACK_RE.findall(build.stderr))
            for cgu_id, count in counts.items():
                self.assertEqual(
                    count,
                    1,
                    f"CGU {cgu_id} logged fallback {count} times (expected 1):\n{build.stderr}",
                )

            run = subprocess.run(
                [str(out_bin)],
                cwd=work,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(run.returncode, 0, f"binary execution failed: {run.stderr}")
            self.assertEqual(run.stdout.strip(), "sum=1270")


if __name__ == "__main__":
    unittest.main()
