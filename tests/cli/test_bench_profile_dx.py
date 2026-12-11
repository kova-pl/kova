"""Native benchmark regression tests for the built Kova CLI."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


class BenchProfileDXTest(unittest.TestCase):
    def invoke(self, directory, *args):
        compiler = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
        result = subprocess.run(
            [str(compiler), *map(str, args)], cwd=directory, capture_output=True,
            text=True, timeout=120, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_package_links_static_pal_and_filters_work(self):
        with tempfile.TemporaryDirectory(prefix="kova-bench-pal-") as directory:
            root = Path(directory)
            package = root / "pal_probe"
            self.invoke(root, "init", package)
            (package / "src" / "main.kova").write_text(
                """package pal_probe
import std.testing.{bench, bench_adaptive}

extern "C" fn pal_value() -> i64

fn selected() -> void { assert_eq(unsafe { pal_value() }, 37) }
fn excluded() -> void { assert(false) }

@io
pub fn main() -> i64 {
    assert_eq(bench("pal-selected", 3, selected).iterations, 3)
    assert_eq(bench_adaptive("excluded", 1, 2, 0, excluded).timing.iterations, 0)
    return 0
}
""",
                encoding="utf-8",
            )
            (root / "pal.c").write_text(
                "#include <stdint.h>\nint64_t pal_value(void) { return 37; }\n",
                encoding="utf-8",
            )
            subprocess.run(["cc", "-std=c11", "-c", "pal.c", "-o", "pal.o"], cwd=root, check=True)
            subprocess.run(["ar", "rcs", "libpal.a", "pal.o"], cwd=root, check=True)
            for command, options in (("bench", ["--iterations=1"]), ("profile", [])):
                with self.subTest(command=command):
                    output = self.invoke(
                        root, command, package, *options, "--system-libs",
                        "--link-lib=libpal.a", "--filter=pal-", "--json",
                    )
                    self.assertTrue(json.loads(output)["build_id"])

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
