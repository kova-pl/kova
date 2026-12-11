"""Native benchmark regression tests for the built Kova CLI."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class BenchProfileDXTest(unittest.TestCase):
    def test_std_testing_adaptive_bench(self):
        compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
        with tempfile.TemporaryDirectory(prefix="kova-adaptive-bench-") as directory:
            source = Path(directory) / "bench.kova"
            source.write_text(
                """package bench_probe

import std.testing.{bench, bench_adaptive, black_box_i64}

fn empty() -> void {}

@io
pub fn main() -> i64 {
    let fixed = bench("fixed", 3, empty)
    assert_eq(fixed.iterations, 3)
    assert_eq(black_box_i64(37), 37)

    let measured = bench_adaptive("empty", 1, 5, 64, empty)
    assert(measured.timing.iterations > 1)
    assert_eq(measured.bytes_per_op, 64)
    let ns = measured.ns_per_op()
    let mb = measured.mb_per_second()
    println(f"{ns} {mb}")
    return 0
}
""",
                encoding="utf-8",
            )
            result = subprocess.run(
                [str(compiler), "run", str(source), "--release"],
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ns_per_op, mb_per_second = map(float, result.stdout.splitlines()[-1].split())
        self.assertGreater(ns_per_op, 0)
        self.assertLess(ns_per_op, 50)
        self.assertAlmostEqual(ns_per_op * mb_per_second, 64_000, delta=1)


if __name__ == "__main__":
    unittest.main()
