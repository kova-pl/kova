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
            (root / "native libraries").mkdir()
            subprocess.run(["ar", "rcs", "native libraries/libpal.a", "pal.o"], cwd=root, check=True)
            for command, options in (("bench", ["--iterations=1"]), ("profile", [])):
                with self.subTest(command=command):
                    output = self.invoke(
                        root, command, package, *options, "--system-libs",
                        *( ["--link-search", "native libraries"] if command == "bench" else ["--link-search=native libraries"] ),
                        "--link-lib=-lpal", "--filter=pal-", "--json",
                    )
                    self.assertTrue(json.loads(output)["build_id"])

    def test_native_allocation_audit(self):
        with tempfile.TemporaryDirectory(prefix="kova-native-audit-") as directory:
            root = Path(directory)
            (root / "audit.kova").write_text(
                """package audit_probe
extern "C" fn pal_allocations() -> i64
@io
pub fn main() -> i64 { return unsafe { pal_allocations() } }
""",
                encoding="utf-8",
            )
            (root / "pal.c").write_text(
                """#include <stdint.h>
#include <stdlib.h>
int64_t pal_allocations(void) {
    void *buffer = malloc(65536);
    void *leak = calloc(2, 32768);
    if (!buffer || !leak) return 1;
    void *larger = realloc(buffer, 131072);
    if (!larger) { free(buffer); return 2; }
    free(larger);
    free(leak);
    return 0;
}
""",
                encoding="utf-8",
            )
            subprocess.run(["cc", "-std=c11", "-c", "pal.c", "-o", "pal.o"], cwd=root, check=True)
            subprocess.run(["ar", "rcs", "libpal.a", "pal.o"], cwd=root, check=True)
            args = ("bench", "audit.kova", "--iterations=1", "--warmup=0", "--link-lib=libpal.a", "--json")
            plain = json.loads(self.invoke(root, *args))["data"]["logical_counters"]
            tracked = json.loads(self.invoke(root, *args, "--track-alloc=native"))["data"]["logical_counters"]
            alias = json.loads(self.invoke(root, *args, "--alloc-audit"))["data"]["logical_counters"]
            self.assertEqual(alias["native_alloc_leak_bytes"], 0)
            self.assertNotIn("native_alloc_calls", plain)
            for operation in ("malloc", "calloc", "realloc", "free"):
                self.assertGreaterEqual(tracked[f"native_{operation}_calls"], 1)
            self.assertEqual(tracked["native_alloc_calls"], sum(
                tracked[f"native_{operation}_calls"] for operation in ("malloc", "calloc", "realloc")
            ))
            self.assertGreaterEqual(tracked["native_alloc_bytes"], 196608)
            self.assertEqual(tracked["native_alloc_leak_bytes"], 0)
            self.assertEqual(tracked["native_alloc_dropped"], 0)

    def test_profile_metrics_have_symbolized_sites(self):
        with tempfile.TemporaryDirectory(prefix="kova-profile-sites-") as directory:
            root = Path(directory)
            (root / "profile.kova").write_text(
                """package profile_probe
import std.mem.{free, malloc}
import std.testing.{black_box_i64}

struct Engine { size: i64, }

impl Engine {
    @io
    pub fn work(self) -> i64 {
        let address = black_box_i64(unsafe { malloc(self.size) })
        let mut value = 0
        for i in 0..40000 { value = black_box_i64(value + i) }
        unsafe { free(address) }
        return value
    }
}

@io
pub fn main() -> i64 {
    assert(Engine { size: 128 }.work() > 0)
    return 0
}
""",
                encoding="utf-8",
            )
            for metric in ("cpu", "instructions", "cache-misses", "allocs"):
                with self.subTest(metric=metric):
                    output = self.invoke(root, "profile", "profile.kova", f"--metric={metric}", "--json")
                    profile = json.loads(output)
                    self.assertEqual(profile["metric"], metric)
                    self.assertEqual(profile["data"]["optimization"], "-O3")
                    sites = profile["hot_sites"]
                    work = next((row for row in sites if row["symbol"].startswith("profile_probe::Engine.work (")), None)
                    self.assertIsNotNone(work, output)
                    self.assertRegex(work["symbol"], r"\(profile\.kova:[1-9][0-9]*\)$")
                    self.assertGreater(work["calls"], 0)
                    if metric in {"cpu", "allocs"}:
                        self.assertGreater(work["cost"], 0)
                    elif profile["status"] == "unavailable":
                        self.assertIsNone(profile["data"]["value"])
                        self.assertTrue(profile["coverage"]["missing"])
                    else:
                        self.assertGreaterEqual(work["cost"], 0)

    def test_logical_counter_profile_at_o0(self):
        with tempfile.TemporaryDirectory(prefix="kova-profile-counter-") as directory:
            root = Path(directory)
            (root / "counter.kova").write_text(
                'package counter_probe\n@io\npub fn main() -> i64 { return 0 }\n', encoding="utf-8"
            )
            profile = json.loads(self.invoke(root, "profile", "counter.kova", "--metric=evacuate_bytes", "-O0", "--json"))
            self.assertEqual(profile["metric"], "evacuate_bytes")
            self.assertEqual(profile["data"]["optimization"], "-O0")
            self.assertIsNotNone(profile["data"]["value"])
            single = json.loads(self.invoke(root, "profile", "counter.kova", "--metrics", "evacuate_bytes", "-O0", "--json"))
            self.assertEqual(single["metric"], "evacuate_bytes")
            multiple = json.loads(self.invoke(root, "profile", "counter.kova", "--metrics=evacuate_bytes,heap_alloc_total", "-O0", "--json"))
            self.assertEqual([item["metric"] for item in multiple], ["evacuate_bytes", "heap_alloc_total"])

    def test_scoped_help(self):
        options = {
            "bench": ("--iterations", "--filter", "--track-alloc=none|native"),
            "profile": ("--metric=cpu|instructions|cache-misses|allocs", "--filter", "--track-alloc=none|native"),
            "test": ("--sim", "--doc", "--track-alloc=all|chunk|island|iobuf|cold_err|heap|pin"),
        }
        for command, flags in options.items():
            with self.subTest(command=command):
                output = self.invoke(ROOT, command, "--help")
                self.assertTrue(output.startswith(f"Usage: kova {command} "))
                self.assertLess(len(output.splitlines()), 25)
                self.assertNotIn("Compiler options:", output)
                self.assertIn("--link-lib", output)
                self.assertIn("--link-search", output)
                self.assertIn("--system-libs", output)
                if command != "test":
                    self.assertIn("--alloc-audit", output)
                if command == "profile":
                    self.assertIn("--metrics", output)
                for flag in flags:
                    self.assertIn(flag, output)
                examples = [line for line in output.splitlines() if line.startswith(f"  kova {command} ")]
                self.assertEqual(len(examples), 2)
                self.assertEqual(self.invoke(ROOT, "help", command).strip(), output.strip())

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
    let capped = bench_adaptive("capped", 16777217, 0, 0, empty)
    assert_eq(capped.timing.iterations, 16777216)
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
