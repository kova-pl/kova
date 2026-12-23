"""End-to-end coverage for the native benchmark driver."""

import json
import os
import platform
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/local-dev/kova")).resolve()
SOURCE = """package workload
import std.process.{current_pid}

@inline(never)
fn hot_sum(n: i64) -> i64 {
    let mut total = 0
    for i in 0..n { total += i }
    return total
}

@inline(never)
fn scalar_fp(x: f64) -> f64 {
    return (x + 3.5) * x
}

@inline(never)
fn scalar_convert(x: f64) -> i64 {
    return builtin.lossy_to[i64](x)
}

fn main() -> i64 {
    if scalar_convert(builtin.lossy_to[f64](current_pid())) < 0 { return 1 }
    if scalar_fp(builtin.lossy_to[f64](current_pid())) < 0.0 { return 1 }
    if hot_sum(current_pid()) < 0 { return 1 }
    return 0
}
"""


class BenchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pkg = self.root / "workload"
        (self.pkg / "src").mkdir(parents=True)
        (self.pkg / "mod.kova").write_text('Mod { name: "workload" }\n')
        self.main = self.pkg / "src/main.kova"
        self.main.write_text(SOURCE)

    def bench(self, *args, status=0):
        result = subprocess.run(
            [KOVA, "bench", self.pkg, *args], capture_output=True, text=True, timeout=240
        )
        self.assertEqual(result.returncode, status, result.stderr + result.stdout)
        return result.stdout

    def test_scoped_help(self):
        result = subprocess.run(
            [KOVA, "help", "bench"], cwd=self.root, capture_output=True, text=True, timeout=240
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Usage: kova bench", result.stdout)
        self.assertIn("Examples\n"
                      "  kova bench bench.kova --iterations=3\n"
                      "  kova bench . --link-lib=./libpal.a --system-libs --filter=read "
                      "--track-alloc=native --json\n", result.stdout)
        for flag in ("--alloc-audit", "--runs", "--warmup", "--out", "--compare",
                     "--fail-regression", "--asm", "--asm-json", "--cpu"):
            self.assertIn(flag, result.stdout)

    @unittest.skipUnless(os.name == "posix", "requires a read-only stdout descriptor")
    def test_report_write_failure(self):
        with self.main.open("rb") as read_only:
            result = subprocess.run(
                [KOVA, "bench", self.pkg, "--json", "--runs=1", "--warmup=0"],
                stdout=read_only, stderr=subprocess.PIPE, timeout=240,
            )
        self.assertEqual(result.returncode, 2, result.stderr)

    def assert_report_write_fails(self, path):
        result = subprocess.run(
            [KOVA, "bench", self.pkg, "--runs=1", "--warmup=0", "--out", path],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(f"cannot write {path}", result.stderr)

    def test_option_looking_value_requires_equals(self):
        result = subprocess.run(
            [KOVA, "bench", self.pkg, "--filter", "--json"],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("missing value for --filter", result.stderr)
        self.bench("--filter=-value", "--runs=1", "--warmup=0")

    def test_bench_out_directory(self):
        self.assert_report_write_fails(self.root)

    @unittest.skipUnless(Path("/dev/full").exists(), "requires /dev/full")
    def test_bench_out_device_full(self):
        self.assert_report_write_fails("/dev/full")

    def test_report_replaces_only_output_directory_entry(self):
        original = self.root / "original"
        original.write_text("preserve")
        output = self.root / "report.json"
        os.link(original, output)
        self.bench("--runs=1", "--warmup=0", "--out", output)
        self.assertEqual(original.read_text(), "preserve")
        self.assertEqual(json.loads(output.read_text())["schema"], "kova.bench.v1")

    def test_report_temp_link_cannot_truncate_baseline(self):
        base = self.root / "base.json"
        original = json.dumps({"benchmarks": [{"name": self.pkg.name, "median_ns": 1}]})
        base.write_text(original)
        output = self.root / "report.json"
        os.link(base, self.root / "report.json.tmp")
        self.bench("--runs=1", "--warmup=0", "--compare", base, "--out", output, status=1)
        self.assertEqual(base.read_text(), original)
        self.assertFalse(output.exists())

    def test_bench_out_json(self):
        path = self.root / "report.json"
        text = self.bench("--runs=3", "--warmup=1", "--out", path, "--json")
        self.assertEqual(text, path.read_text())
        report = json.loads(text)
        self.assertEqual(report["schema"], "kova.bench.v1")
        self.assertEqual(report["target"], str(self.pkg))
        self.assertEqual(report["target_cpu"], "native")
        self.assertTrue(report["git_sha"])
        self.assertEqual(report["build_id"], "kova-bench-v1-" + report["git_sha"])
        self.assertTrue(report["cpu_model"])
        row, = report["benchmarks"]
        for item in (report, row):
            self.assertEqual((item["runs"], item["warmup"]), (3, 1))
        self.assertEqual(row["name"], self.pkg.name)
        self.assertEqual(row["unit"], "process_ns")
        samples = row["samples_ns"]
        self.assertEqual(len(samples), 3)
        self.assertEqual(samples, sorted(samples))
        self.assertGreater(samples[0], 0)
        self.assertEqual(row["min_ns"], samples[0])
        self.assertEqual(row["max_ns"], samples[2])
        self.assertEqual(row["median_ns"], samples[1])
        self.assertEqual(row["p95_ns"], samples[2])
        self.assertAlmostEqual(row["ops_per_sec"], 1e9 / samples[1], places=4)

    def test_two_sample_p95(self):
        self.main.write_text("""package workload
fn main() -> i64 {
    println("bench pair: 1 iterations, 20 ns total, 20 ns/op")
    println("bench pair: 1 iterations, 10 ns total, 10 ns/op")
    return 0
}
""")
        row, = json.loads(self.bench("--runs=1", "--warmup=0", "--json"))["benchmarks"]
        self.assertEqual(row["samples_ns"], [10, 20])
        self.assertLessEqual(row["median_ns"], row["p95_ns"])
        self.assertEqual(row["p95_ns"], row["max_ns"])

    def standalone_counters(self, flag):
        output = self.bench(flag, "--runs=1", "--warmup=0")
        self.assertIn(": median ", output)
        line, = [line for line in output.splitlines() if line.startswith("Counters: ")]
        return json.loads(line.removeprefix("Counters: "))

    @unittest.skipUnless(sys.platform in ("linux", "darwin"), "requires native allocation hooks")
    def test_standalone_alloc_audit(self):
        for flag in ("--alloc-audit", "--track-alloc=native"):
            with self.subTest(flag=flag):
                data = self.standalone_counters(flag)
                self.assertIn("native_alloc_calls", data["logical_counters"])

    @unittest.skipUnless(sys.platform in ("linux", "darwin"), "requires native allocation hooks")
    def test_native_alloc_bytes_across_runs(self):
        self.main.write_text("""package workload
import std.process.{current_pid}
import std.fmt.{fmt_i64}
fn main() -> i64 {
    println("value " + fmt_i64(current_pid() % 10))
    return 0
}
""")
        args = ("--alloc-audit", "--warmup=0", "--json")
        single = json.loads(self.bench(*args, "--runs=1"))["data"]["logical_counters"]
        multi = json.loads(self.bench(*args, "--runs=2"))["data"]["logical_counters"]
        self.assertGreater(single["native_alloc_bytes"], 0)
        self.assertEqual(multi["native_alloc_bytes"], single["native_alloc_bytes"])

    def test_standalone_pmu(self):
        data = self.standalone_counters("--pmu")
        self.assertIn(data["pmu"]["status"], ("ok", "unavailable"))
        self.assertNotIn("native_alloc_calls", data["logical_counters"])

    def test_out_and_compare_run_without_counters(self):
        self.main.write_text("""package workload
import std.process.{env_get}
fn main() -> i64 {
    for key in ["KEEL_BENCH_COUNTERS_OUT", "KEEL_BENCH_PMU", "KEEL_TRACK_ALLOC", "KOVA_TRACK_ALLOC"] {
        if (env_get(key) ?? { "" }) != "" { return 1 }
    }
    return 0
}
""")
        base = self.root / "base.json"
        inherited = {"KEEL_BENCH_COUNTERS_OUT": str(self.root / "inherited.json"),
                     "KEEL_BENCH_PMU": "1", "KEEL_TRACK_ALLOC": "1", "KOVA_TRACK_ALLOC": "1"}
        args = ("--runs=1", "--warmup=1")
        with patch.dict(os.environ, inherited):
            self.bench(*args, "--out", base)
            self.assertNotIn("data", json.loads(base.read_text()))
            self.assertIn("Current (median)", self.bench(*args, "--compare", base))

    def test_measured_runs_sum_counters(self):
        self.main.write_text("""package workload
import std.process.{current_pid}
import std.fmt.{fmt_i64}
fn main() -> i64 {
    println("pid " + fmt_i64(current_pid()))
    return 0
}
""")
        single = json.loads(self.bench("--runs=1", "--warmup=0", "--json"))["data"]
        multi = json.loads(self.bench("--runs=3", "--warmup=2", "--json", "--pmu"))["data"]
        allocations = single["logical_counters"]["heap_alloc_total"]
        self.assertGreater(allocations, 0)
        self.assertEqual(multi["logical_counters"]["heap_alloc_total"], 3 * allocations)
        self.assertIn(multi["pmu"]["status"], ("ok", "unavailable", "incomplete"))

    def write_counter_fixture(self, first, last):
        def encode(snapshot):
            return json.dumps(snapshot if isinstance(snapshot, str) else json.dumps(snapshot))

        marker = self.root / "ran"
        marker.unlink(missing_ok=True)
        self.main.write_text(f"""package workload
import std.fs.{{read_to_string, write_string}}
import std.process.{{env_get}}
extern "C" fn _exit(code: i32) -> void

fn main() -> i64 {{
    let path = env_get("KEEL_BENCH_COUNTERS_OUT") ?? {{ return 1 }}
    let marker = {json.dumps(str(marker))}
    let previous = read_to_string(marker) catch {{ "" }}
    write_string(marker, "ran") catch {{ return 1 }}
    let snapshot = if previous == "" {{
        {encode(first)}
    }} else {{
        {encode(last)}
    }}
    write_string(path, snapshot) catch {{ return 1 }}
    // Skip the runtime exit hook that would overwrite the fixture.
    unsafe {{ _exit(0) }}
    return 1
}}
""")

    def assert_duplicate_counter_rejected(self, snapshot, message, *args):
        self.write_counter_fixture(snapshot, snapshot)
        result = subprocess.run(
            [KOVA, "bench", self.pkg, "--runs=1", "--warmup=0", "--json", *args],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(message, result.stderr)

    def test_duplicate_logical_counter(self):
        self.assert_duplicate_counter_rejected(
            '{"logical_counters":{"heap_alloc_total":10,"heap_alloc_total":17}}',
            "duplicate logical counter field: heap_alloc_total",
        )

    def test_duplicate_counter_sections(self):
        for key, snapshot, args in (
            ("logical_counters", '{"logical_counters":{},"logical_counters":{}}', []),
            ("pmu", '{"logical_counters":{},"pmu":{"status":"unavailable"},'
                    '"pmu":{"status":"unavailable"}}', ["--pmu"]),
            ("pmu", '{"logical_counters":{},"pmu":{},"pmu":{}}', []),
        ):
            with self.subTest(key=key, args=args):
                self.assert_duplicate_counter_rejected(
                    snapshot, "duplicate counter section: " + key, *args,
                )

    def test_duplicate_pmu_fields(self):
        for key, fields, args in (
            ("status", '"status":"unavailable","status":"unavailable"', ["--pmu"]),
            ("instructions_retired", '"status":"ok","instructions_retired":1,'
                                     '"instructions_retired":2', ["--pmu"]),
            ("cycles", '"cycles":1,"cycles":2', []),
        ):
            with self.subTest(key=key):
                self.assert_duplicate_counter_rejected(
                    '{"logical_counters":{},"pmu":{' + fields + '}}',
                    "duplicate pmu field: " + key, *args,
                )

    def test_missing_counter_section_on_second_run(self):
        first = {"logical_counters": {}, "pmu": {"status": "ok", "instructions_retired": 10}}
        for missing in first:
            with self.subTest(missing=missing):
                self.write_counter_fixture(first, {k: v for k, v in first.items() if k != missing})
                args = ["--pmu"] if missing == "pmu" else []
                result = subprocess.run(
                    [KOVA, "bench", self.pkg, "--runs=2", "--warmup=0", "--json", *args],
                    capture_output=True, text=True, timeout=240,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("incomplete counter snapshot: missing required section", result.stderr)

    def test_pmu_instructions_across_runs(self):
        self.write_counter_fixture(
            {"logical_counters": {}, "pmu": {"status": "ok", "instructions_retired": 10}},
            {"logical_counters": {}, "pmu": {"status": "ok", "instructions_retired": 17}},
        )
        data = json.loads(self.bench("--runs=2", "--warmup=0", "--json", "--pmu"))["data"]
        self.assertEqual(data["pmu"], {"status": "ok", "instructions_retired": 27})

    def test_incomplete_pmu_on_second_run(self):
        first = {"logical_counters": {}, "pmu": {"status": "ok", "instructions_retired": 10}}
        for pmu in ({}, {"status": ""}, {"status": "incomplete"}, {"status": "unknown"},
                    {"status": "ok"}, {"status": "ok", "instructions_retired": "10"}):
            with self.subTest(pmu=pmu):
                self.write_counter_fixture(first, {"logical_counters": {}, "pmu": pmu})
                result = subprocess.run(
                    [KOVA, "bench", self.pkg, "--runs=2", "--warmup=0", "--json", "--pmu"],
                    capture_output=True, text=True, timeout=240,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("incomplete counter snapshot", result.stderr)

    def test_invalid_logical_counter_on_second_run(self):
        first = {"logical_counters": {"heap_alloc_total": 10}}
        for value in ("17", 1.5, -1):
            with self.subTest(value=value):
                self.write_counter_fixture(first, {"logical_counters": {"heap_alloc_total": value}})
                result = subprocess.run(
                    [KOVA, "bench", self.pkg, "--runs=2", "--warmup=0", "--json"],
                    capture_output=True, text=True, timeout=240,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("incomplete counter snapshot", result.stderr)

    def test_counter_sum_overflow(self):
        snapshot = {"logical_counters": {}, "pmu": {"status": "ok", "instructions_retired": 1 << 62}}
        self.write_counter_fixture(snapshot, snapshot)
        result = subprocess.run(
            [KOVA, "bench", self.pkg, "--runs=2", "--warmup=0", "--json", "--pmu"],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("counter sum overflow", result.stderr)

    def test_negative_counter_values(self):
        native = {"native_alloc_calls": 0, "native_alloc_bytes": 0}
        for flag, snapshot in (
            ("--pmu", {"logical_counters": {}, "pmu": {"status": "ok", "instructions_retired": -1}}),
            ("--alloc-audit", {"logical_counters": dict(native, native_alloc_calls=-1)}),
            ("--alloc-audit", {"logical_counters": dict(native, native_alloc_bytes=-1)}),
            ("--alloc-audit", {"logical_counters": dict(native, native_alloc_leak_bytes=-1)}),
        ):
            with self.subTest(snapshot=snapshot):
                self.write_counter_fixture(snapshot, snapshot)
                result = subprocess.run(
                    [KOVA, "bench", self.pkg, "--runs=1", "--warmup=0", "--json", flag],
                    capture_output=True, text=True, timeout=240,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("incomplete counter snapshot", result.stderr)

    def test_missing_native_alloc_counters(self):
        counters = {"native_alloc_calls": 2, "native_alloc_bytes": 64}
        complete = {"logical_counters": counters}
        for flag in ("--alloc-audit", "--track-alloc=native"):
            for missing in counters:
                partial = {"logical_counters": {k: v for k, v in counters.items() if k != missing}}
                for run in (1, 2):
                    with self.subTest(flag=flag, missing=missing, run=run):
                        snapshots = [complete, complete]
                        snapshots[run - 1] = partial
                        self.write_counter_fixture(*snapshots)
                        result = subprocess.run(
                            [KOVA, "bench", self.pkg, "--runs=2", "--warmup=0", "--json", flag],
                            capture_output=True, text=True, timeout=240,
                        )
                        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                        self.assertIn("incomplete counter snapshot", result.stderr)

    def test_final_gauges_use_last_snapshot(self):
        last = {"heap_live_bytes_final": 32, "heap_live_handles_final": 2, "cold_err_live_final": -1}
        first = {key: 3 * value for key, value in last.items()}
        self.write_counter_fixture({"logical_counters": first}, {"logical_counters": last})
        data = json.loads(self.bench("--runs=2", "--warmup=0", "--json"))["data"]
        self.assertEqual(data["logical_counters"], last)

    def test_compare_preserves_baseline_when_output_aliases_it(self):
        base = self.root / "base.json"
        original = json.dumps({"benchmarks": [{"name": self.pkg.name, "median_ns": 1}]})
        base.write_text(original)
        alias = self.root / "alias.json"
        alias.symlink_to(base)
        hard_link = self.root / "hard link.json"
        os.link(base, hard_link)
        for output in (base, alias, hard_link):
            with self.subTest(output=output):
                result = subprocess.run(
                    [KOVA, "bench", self.pkg, "--compare", base, "--out", output],
                    capture_output=True, text=True, timeout=240,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("--compare and --out cannot point to the same file", result.stderr)
                self.assertEqual(base.read_text(), original)

    @unittest.skipUnless(os.name == "posix", "requires symbolic links and ln")
    def test_compare_rechecks_output_after_benchmark(self):
        base = self.root / "base.json"
        original = json.dumps({"benchmarks": [{"name": self.pkg.name, "median_ns": 1}]})
        base.write_text(original)
        output = self.root / "output.json"
        self.main.write_text(f"""package workload
import std.process.{{Cmd}}
fn main() -> i64 {{
    let cmd = Cmd.new("ln") catch {{ return 1 }}
    let result = cmd.arg("-s").arg({json.dumps(str(base))}).arg({json.dumps(str(output))}).output() catch {{ return 1 }}
    defer result.drop()
    return if result.success() {{ 0 }} else {{ 1 }}
}}
""")
        result = subprocess.run(
            [KOVA, "bench", self.pkg, "--runs=1", "--warmup=0", "--compare", base, "--out", output],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("--compare and --out cannot point to the same file", result.stderr)
        self.assertTrue(output.samefile(base))
        self.assertFalse((self.root / "output.json.tmp").exists())
        self.assertEqual(base.read_text(), original)

    def test_compare_rejects_duplicate_baseline_names_in_both_orders(self):
        base = self.root / "base.json"
        for medians in ((1, 10**12), (10**12, 1)):
            with self.subTest(medians=medians):
                rows = [{"name": self.pkg.name, "median_ns": n} for n in medians]
                base.write_text(json.dumps({"benchmarks": rows}))
                result = subprocess.run(
                    [KOVA, "bench", self.pkg, "--compare", base],
                    capture_output=True, text=True, timeout=240,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"duplicate benchmark name in baseline: {self.pkg.name}", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_compare_rejects_duplicate_baseline_fields(self):
        base = self.root / "base.json"
        fields = '"name": "workload", "median_ns": 1, "unit": "process_ns"'
        for key, value in (("name", "other"), ("median_ns", 42), ("unit", "ns_per_op")):
            with self.subTest(key=key):
                duplicate = f'"{key}": {json.dumps(value)}'
                base.write_text('{"benchmarks": [{' + fields + ', ' + duplicate + '}]}')
                result = subprocess.run(
                    [KOVA, "bench", self.pkg, "--compare", base],
                    capture_output=True, text=True, timeout=240,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(f"duplicate field in baseline benchmark: {key}", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_bench_compare_and_fail_regression(self):
        path = self.root / "base.json"
        args = ("--iterations", "1", "--warmup", "0", "--compare", path)
        row = {"name": self.pkg.name, "median_ns": 10**12}
        path.write_text(json.dumps({"benchmarks": [row]}))
        table = self.bench(*args)
        self.assertIn("Benchmark | Base (median) | Current (median) | Ratio | Delta % | Verdict", table)
        self.assertIn("FASTER", table)
        self.assertIn("FASTER", self.bench(f"--baseline={path}", "--track-alloc=none",
                                          "--link-search", self.root, "--pmu"))
        row["median_ns"] = 1
        path.write_text(json.dumps({"benchmarks": [row]}))
        self.assertIn("SLOWER", self.bench(*args))
        self.assertIn("REGRESSION", self.bench(*args, "--fail-regression", "5", status=1))
        path.write_text('{"benchmarks":[{}]}')
        self.bench(*args, status=1)

    def test_fail_regression_threshold_equality(self):
        base = self.root / "base.json"
        base.write_text(json.dumps({"benchmarks": [{"name": "fixed", "median_ns": 2}]}))
        args = ("--runs=1", "--warmup=0", "--compare", base, "--fail-regression=5")
        # At 2.1 ns/op the computed delta rounds to 5.000000000000004%.
        for total, status in ((210_000_000, 0), (210_000_001, 1), (210_000_100, 1)):
            with self.subTest(total=total):
                self.main.write_text(f"""package workload
fn main() -> i64 {{
    println("bench fixed: 100000000 iterations, {total} ns total, 2 ns/op")
    return 0
}}
""")
                table = self.bench(*args, status=status)
                self.assertIn("fixed |", table)
                self.assertEqual("REGRESSION" in table, status == 1)

    def test_process_comparison_rejects_different_filters(self):
        base = self.root / "process.json"
        args = ("--runs=1", "--warmup=0")
        self.bench(*args, "--filter=read", "--out", base)
        report = json.loads(base.read_text())
        self.assertEqual(report["benchmarks"][0]["unit"], "process_ns")
        self.assertEqual(report.pop("filter"), "read")
        result = subprocess.run(
            [KOVA, "bench", self.pkg, *args, "--filter=write", "--compare", base],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("incompatible process timing comparison: filter mismatch", result.stderr)

        # Legacy reports did not record the filter.
        base.write_text(json.dumps(report))
        self.bench(*args, "--filter=write", "--compare", base)

    def test_process_comparison_rejects_different_instrumentation(self):
        base = self.root / "process.json"
        args = ("--runs=1", "--warmup=0")
        self.bench(*args, "--out", base)
        legacy = json.loads(base.read_text())
        self.assertIs(legacy["instrumented"], False)
        self.assertEqual(legacy.pop("instrumentation_mode"), "none")
        base.write_text(json.dumps(legacy))
        result = subprocess.run(
            [KOVA, "bench", self.pkg, *args, "--compare", base, "--json", "--fail-regression=5"],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIs(json.loads(result.stdout)["instrumented"], True)
        self.assertIn("incompatible process timing comparison: baseline and current differ in counter instrumentation",
                      result.stderr)

    def test_process_comparison_rejects_alloc_audit_against_counters(self):
        base = self.root / "process.json"
        args = ("--runs=1", "--warmup=0", "--json")
        self.bench(*args, "--out", base)
        self.assertEqual(json.loads(base.read_text())["instrumentation_mode"], "counters")
        result = subprocess.run(
            [KOVA, "bench", self.pkg, *args, "--compare", base, "--alloc-audit"],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["instrumentation_mode"], "alloc")
        self.assertIn("incompatible process timing comparison: instrumentation_mode mismatch",
                      result.stderr)

    def test_named_comparison_rejects_alloc_audit_against_counters(self):
        self.main.write_text("""package workload
fn main() -> i64 {
    println("bench sum: 4 iterations, 200 ns total, 50 ns/op")
    return 0
}
""")
        base = self.root / "named.json"
        args = ("--runs=1", "--warmup=0", "--json")
        self.bench(*args, "--out", base)
        baseline = json.loads(base.read_text())
        self.assertEqual(baseline["benchmarks"][0]["unit"], "ns_per_op")
        self.assertEqual(baseline["instrumentation_mode"], "counters")
        result = subprocess.run(
            [KOVA, "bench", self.pkg, *args, "--compare", base, "--alloc-audit"],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["instrumentation_mode"], "alloc")
        self.assertIn("instrumentation_mode mismatch", result.stderr)

    def test_compare_rejects_incompatible_units(self):
        base = self.root / "process.json"
        args = ("--runs=1", "--warmup=0")
        self.bench(*args, "--out", base)
        self.main.write_text("""package workload
fn main() -> i64 {
    println("bench workload: 4 iterations, 200 ns total, 50 ns/op")
    return 0
}
""")
        result = subprocess.run(
            [KOVA, "bench", self.pkg, *args, "--compare", base],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("incompatible measurement units for workload", result.stderr)

    def test_fail_regression_requires_matching_benchmark(self):
        base = self.root / "base.json"
        base.write_text(json.dumps({"benchmarks": [{"name": "other", "median_ns": 10}]}))
        args = ("--runs=1", "--warmup=0", "--compare", base)
        self.assertIn("N/A", self.bench(*args))
        result = subprocess.run(
            [KOVA, "bench", self.pkg, *args, "--fail-regression=5"],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("no comparable benchmarks matched baseline for --fail-regression", result.stderr)

    @unittest.skipUnless(os.name == "posix", "requires a shell disassembler fixture")
    def test_asm_does_not_match_executable_name(self):
        # Real runtime symbols contain "bench". Keep it only in the executable path.
        llvm = self.root / "llvm-objdump"
        otool = self.root / "otool"
        otool.write_text("""#!/bin/sh
echo "$2:"
echo '(__TEXT,__text) section'
echo '_hot_sum:'
""")
        otool.chmod(0o755)
        # Prefer the otool fixture when the driver can reach it on macOS.
        if sys.platform == "darwin" and not any(
            Path(prefix, "opt/llvm/bin/llvm-objdump").exists() for prefix in ("/opt/homebrew", "/usr/local")
        ):
            llvm.write_text("#!/bin/sh\nexit 1\n")
        else:
            llvm.write_text("""#!/bin/sh
echo "$2:"
echo '0000000000000000 <hot_sum>:'
""")
        llvm.chmod(0o755)
        with patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"]):
            result = subprocess.run(
                [KOVA, "bench", self.pkg, "--asm", "bench", "--warmup=0"],
                capture_output=True, text=True, timeout=240,
            )
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout[:500])
        self.assertIn("no symbol matching bench", result.stderr)

    @unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "x86_64",
                         "requires Intel otool instruction sizing")
    def test_intel_otool_terminal_instruction_at_eof(self):
        if any(Path(prefix, "opt/llvm/bin/llvm-objdump").exists()
               for prefix in ("/opt/homebrew", "/usr/local")):
            self.skipTest("driver prefers installed Homebrew llvm-objdump")
        llvm = self.root / "llvm-objdump"
        llvm.write_text("#!/bin/sh\nexit 1\n")
        llvm.chmod(0o755)
        otool = self.root / "otool"
        otool.write_text("""#!/bin/sh
case "$1" in
-tV)
    echo '(__TEXT,__text) section'
    echo '_hot_sum:'
    echo '0000000100000ffc  pushq %rbp'
    echo '0000000100000ffd  ud2'
    ;;
-l)
    echo 'Section'
    echo '  sectname __text'
    echo '   segname __TEXT'
    echo '      addr 0x0000000100000f00'
    echo '      size 0x00000000000000ff'
    ;;
*) exit 1 ;;
esac
""")
        otool.chmod(0o755)
        with patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"]):
            audit = json.loads(self.bench("--asm=hot_sum", "--asm-json", "--warmup=0"))
        self.assertEqual(audit["disassembler"], "otool")
        self.assertEqual(audit["instructions"], 2)
        self.assertEqual(audit["bytes"], 3)

    def test_bench_asm_and_asm_json(self):
        text = self.bench("--asm", "hot_sum", "--runs=1", "--warmup=0")
        self.assertRegex(text, r"(?m)^.*hot_sum.*>?:$")
        self.assertRegex(text, r"Codegen Audit \(hot_sum\): instructions=[1-9]\d* bytes=[1-9]\d* "
                               r"out_of_line_calls=\d+ simd_ops=\d+ bounds_traps=\d+")
        path = self.root / "report.json"
        audit = json.loads(self.bench("--asm=hot_sum", "--asm-json", "--json", "--out", path))
        self.assertEqual(json.loads(path.read_text())["runs"], 1)
        self.assertEqual(audit["schema"], "kova.bench.asm.v1")
        self.assertEqual(audit["symbol_filter"], "hot_sum")
        self.assertTrue(audit["disassembler"])
        self.assertTrue(any("hot_sum" in name for name in audit["functions"]))
        for key in ("instructions", "bytes", "out_of_line_calls", "simd_ops", "bounds_traps"):
            self.assertIs(type(audit[key]), int)
            self.assertGreaterEqual(audit[key], 0)
        self.assertGreater(audit["instructions"], 0)
        self.assertGreater(audit["bytes"], 0)

    def test_asm_json_includes_pmu_counters(self):
        audit = json.loads(self.bench("--asm", "hot_sum", "--asm-json", "--pmu"))
        self.assertEqual(audit["schema"], "kova.bench.asm.v1")
        self.assertIn("data", audit)
        self.assertIn(audit["data"]["pmu"]["status"], ("ok", "unavailable"))

    def audit_instructions(self, instructions):
        tool = self.root / "llvm-objdump"
        tool.write_text("#!/bin/sh\necho '0000000000000000 <hot_sum>:'\n" +
                        "".join(f"echo '{line}'\n" for line in instructions))
        tool.chmod(0o755)
        with patch.dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"]):
            audit = json.loads(self.bench("--asm=hot_sum", "--asm-json", "--warmup=0"))
        self.assertEqual(audit["instructions"], len(instructions))
        return audit

    @unittest.skipUnless(os.name == "posix", "requires a shell disassembler fixture")
    def test_should_abort_is_not_a_trap(self):
        audit = self.audit_instructions(["   0: e8 00 00 00 00   callq 10 <should_abort>"])
        self.assertEqual(audit["out_of_line_calls"], 1)
        self.assertEqual(audit["bounds_traps"], 0)

    @unittest.skipUnless(os.name == "posix", "requires a shell disassembler fixture")
    def test_trap_calls_and_mnemonics(self):
        instructions = [
            "   0: callq 10 <abort@plt>",
            "   5: bl _keel_panic",
            "   9: call 20 <keel_bounds_check@PLT>",
            "   e: bl __kova_trap",
            "  12: bl ___kova_trap",
            "  16: call keel_trap",
            "  1b: ud2",
            "  1d: brk #0",
        ]
        self.assertEqual(self.audit_instructions(instructions)["bounds_traps"], len(instructions))

    @unittest.skipUnless(os.name == "posix", "requires a shell disassembler fixture")
    def test_xmm_broadcast_is_simd(self):
        audit = self.audit_instructions(["   0: c4 e2 79 18 00   vbroadcastss (%rax), %xmm0"])
        self.assertEqual(audit["simd_ops"], 1)

    @unittest.skipUnless(os.name == "posix", "requires a shell disassembler fixture")
    def test_packed_integer_xmm_is_simd(self):
        audit = self.audit_instructions([
            "   0: 66 0f 38 1e c1   pabsd %xmm1, %xmm0",
            "   5: c4 e2 79 1e c1   vpabsd %xmm1, %xmm0",
        ])
        self.assertEqual(audit["simd_ops"], 2)

    @unittest.skipUnless(os.name == "posix", "requires a shell disassembler fixture")
    def test_scalar_transfers_and_symbols_are_not_simd(self):
        audit = self.audit_instructions([
            "   0: 66 48 0f 7e c0   movq %xmm0, %rax",
            "   5: 66 0f 7e c0      movd %xmm0, %eax",
            "   9: c4 e1 f9 7e c0   vmovq %xmm0, %rax",
            "   e: c5 f9 7e c0      vmovd %xmm0, %eax",
            "  12: e8 00 00 00 00   call symmetric",
            "  17: e8 00 00 00 00   call 1c <symmetric>",
            "  1c: eb 00            jmp 1e <symmetric>",
            "  1e: 90               nop ; xmm0",
            "  1f: 90               nop # zmm1",
        ])
        self.assertEqual(audit["out_of_line_calls"], 2)
        self.assertEqual(audit["simd_ops"], 0)

    def test_scalar_fp_is_not_simd(self):
        audit = json.loads(self.bench("--asm=scalar_fp", "--asm-json", "--warmup=0"))
        self.assertGreater(audit["instructions"], 0)
        self.assertEqual(audit["simd_ops"], 0)

    def test_scalar_fp_to_int_is_not_simd(self):
        audit = json.loads(self.bench("--asm=scalar_convert", "--asm-json", "--warmup=0"))
        self.assertGreater(audit["instructions"], 0)
        self.assertEqual(audit["simd_ops"], 0)

    def test_compare_with_asm_json(self):
        base = self.root / "base.json"
        self.bench("--runs=1", "--out", base)
        result = subprocess.run(
            [KOVA, "bench", self.pkg, "--asm=hot_sum", "--asm-json", f"--compare={base}"],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["schema"], "kova.bench.asm.v1")
        self.assertIn("Current (median)", result.stderr)

    def test_silent_filtered_benchmark(self):
        report = json.loads(self.bench("--filter=nonexistent", "--runs=1", "--warmup=0", "--json"))
        row, = report["benchmarks"]
        self.assertEqual(row["name"], self.pkg.name)
        self.assertEqual(row["unit"], "process_ns")
        sample, = row["samples_ns"]
        self.assertGreater(sample, 0)

    def test_filter_excludes_stdlib_benchmark(self):
        self.main.write_text("""package workload
import std.testing.{bench}

fn work() -> void {}

fn main() -> i64 {
    println(bench("alpha", 1, work).format())
    return 0
}
""")
        with patch.dict(os.environ, KEEL_BENCH_FILTER="nonexistent"):
            report = json.loads(self.bench("--runs=1", "--warmup=0", "--json"))
            row, = report["benchmarks"]
            self.assertEqual(row["name"], "alpha")
        self.assert_no_filter_matches()

    def test_filter_without_matches(self):
        self.main.write_text("""package workload
fn main() -> i64 {
    println("bench other: 5 iterations, 500 ns total, 100 ns/op")
    return 0
}
""")
        self.assert_no_filter_matches()

    def assert_no_filter_matches(self):
        result = subprocess.run(
            [KOVA, "bench", self.pkg, "--filter=nonexistent", "--runs=1", "--warmup=0"],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("no benchmarks matched filter: nonexistent", result.stderr)

    def test_inconsistent_benchmark_sets(self):
        for extra_first in (True, False):
            with self.subTest(extra_first=extra_first):
                marker = self.root / f"marker-{extra_first}"
                self.main.write_text(f"""package workload
import std.fs.{{read_to_string, write_string}}
fn main() -> i64 {{
    let marker = {json.dumps(str(marker))}
    let previous = read_to_string(marker) catch {{ "" }}
    write_string(marker, "ran") catch {{ return 1 }}
    println("bench stable: 4 iterations, 200 ns total, 50 ns/op")
    if previous == "{'' if extra_first else 'ran'}" {{
        println("bench extra: 4 iterations, 200 ns total, 50 ns/op")
    }} else {{
        println("bench stable: 4 iterations, 200 ns total, 50 ns/op")
    }}
    return 0
}}
""")
                result = subprocess.run(
                    [KOVA, "bench", self.pkg, "--runs=2", "--warmup=0", "--json"],
                    capture_output=True, text=True, timeout=240,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("inconsistent benchmark set across measured runs", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_mixed_named_and_process_timings(self):
        for named_first in (True, False):
            with self.subTest(named_first=named_first):
                marker = self.root / f"marker-{named_first}"
                self.main.write_text(f"""package workload
import std.fs.{{read_to_string, write_string}}
fn main() -> i64 {{
    let marker = {json.dumps(str(marker))}
    let previous = read_to_string(marker) catch {{ "" }}
    write_string(marker, "ran") catch {{ return 1 }}
    if previous == "{'' if named_first else 'ran'}" {{
        println("bench workload: 4 iterations, 200 ns total, 50 ns/op")
    }}
    return 0
}}
""")
                result = subprocess.run(
                    [KOVA, "bench", self.pkg, "--runs=2", "--warmup=0"],
                    capture_output=True, text=True, timeout=240,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("inconsistent benchmark output across runs: cannot mix named and process timings",
                              result.stderr)

    def test_filtered_bench_lines(self):
        self.main.write_text('''package workload
import std.process.{env_get}
fn main() -> i64 {
    if (env_get("KEEL_BENCH_FILTER") ?? { "" }) != "sum" { return 1 }
    println("bench sum32: 4 iterations, 200 ns total, 50 ns/op")
    println("bench other: 5 iterations, 500 ns total, 100 ns/op")
    return 0
}
''')
        report = json.loads(self.bench("--filter=sum", "--runs", "2", "--json"))
        row, = report["benchmarks"]
        self.assertEqual(row["name"], "sum32")
        self.assertEqual(row["unit"], "ns_per_op")
        self.assertEqual(row["samples_ns"], [50, 50])
        self.assertEqual(row["ops_per_sec"], 20_000_000)

    def test_malformed_benchmark_timing(self):
        for iters, total, per_op in (
            ("4", "-200", "50"), ("4", "200", "-50"),
            ("x", "200", "50"), ("4", "x", "50"), ("4", "200", "x"),
        ):
            with self.subTest(iters=iters, total=total, per_op=per_op):
                self.main.write_text(f"""package workload
fn main() -> i64 {{
    println("bench sum: {iters} iterations, {total} ns total, {per_op} ns/op")
    return 0
}}
""")
                result = subprocess.run(
                    [KOVA, "bench", self.pkg, "--runs=1", "--warmup=0"],
                    capture_output=True, text=True, timeout=240,
                )
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("malformed benchmark timing line", result.stderr)

    def test_empty_benchmark_name(self):
        self.main.write_text("""package workload
fn main() -> i64 {
    println("bench : 4 iterations, 200 ns total, 50 ns/op")
    return 0
}
""")
        report = self.root / "report.json"
        result = subprocess.run(
            [KOVA, "bench", self.pkg, "--runs=1", "--warmup=0", "--out", report],
            capture_output=True, text=True, timeout=240,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("benchmark name cannot be empty", result.stderr)
        self.assertFalse(report.exists())

    def test_benchmark_name_with_delimiters(self):
        self.main.write_text("""package workload
fn main() -> i64 {
    println("bench sort: 7 iterations, 99 ns total, random: 4 iterations, 200 ns total, 50 ns/op")
    return 0
}
""")
        report = json.loads(self.bench("--runs=1", "--warmup=0", "--json"))
        row, = report["benchmarks"]
        self.assertEqual(row["name"], "sort: 7 iterations, 99 ns total, random")
        self.assertEqual(row["samples_ns"], [50])

    def test_adaptive_per_op_comparison(self):
        self.main.write_text("""package workload
fn main() -> i64 {
    println("bench adaptive: 2 iterations, 21 ns total, 10 ns/op")
    println("bench adaptive: 100 iterations, 1000 ns total, 10 ns/op")
    println("bench adaptive: 4 iterations, 44 ns total, 11 ns/op")
    return 0
}
""")
        args = ("--runs=1", "--warmup=0")
        row, = json.loads(self.bench(*args, "--json"))["benchmarks"]
        self.assertEqual(row["samples_ns"], [10, 10.5, 11])
        self.assertEqual((row["min_ns"], row["median_ns"], row["p95_ns"], row["max_ns"]),
                         (10, 10.5, 11, 11))
        self.assertAlmostEqual(row["ops_per_sec"], 1e9 / 10.5, places=4)
        base = self.root / "adaptive.json"
        base.write_text(json.dumps({"benchmarks": [{"name": "adaptive", "median_ns": 10.5}]}))
        self.assertIn("1.00x | +0.0% | OK", self.bench(*args, "--compare", base, "--fail-regression=1"))
