# verify_cmd: python3 -B -m unittest tests/tooling/test_bench_053_harnesses.py && git diff --check
"""Offline CLI and report contracts for the Stage 3 and Stage 4 runners."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts import bench_compiler_dogfood as dog


S3 = dog.ROOT / "scripts/bench_053_all_pillars.py"
S4 = dog.ROOT / "scripts/bench_compiler_dogfood.py"


class Measurements(unittest.TestCase):
    def test_time_units(self):
        self.assertEqual(dog.parse_rss("  12345678  maximum resident set size\n"), 12345678)
        self.assertEqual(dog.parse_rss("\tMaximum resident set size (kbytes): 1234\n"), 1234 * 1024)
        with self.assertRaises(ValueError):
            dog.parse_rss("123 minor page faults")

    def test_order(self):
        self.assertEqual(dog.schedule(["A0", "A1"], "abba", 4), ["A0", "A1", "A1", "A0"] * 2)
        self.assertEqual(dog.schedule("abc", "abba", 2), list("abccba"))
        self.assertEqual(dog.schedule("abc", "sequential", 2), list("aabbcc"))

    def test_percentiles_and_targets(self):
        def row(name, values, status="ok"):
            return dict(workload="fixture", variant=name, samples=values, status=status)

        base = {key: [100] for key in dog.TARGETS}
        candidate = dict(release_ms=[80], peak_rss_bytes=[70], peak_rss_mib=[71],
                         programs_per_second=[120], check_ms=[1]*18 + [75, 90],
                         hover_ms=[1]*98 + [51, 60])
        rows = [row("A0", base), row("A1", candidate), row("A1", base, "failed")]
        metrics = {m["metric"]: m for m in dog.summarize(rows, "A0", dog.TARGETS)
                   if m["variant"] == "A1"}
        for key, (_, _, target) in dog.TARGETS.items():
            expected = {"hover_ms": .51, "peak_rss_mib": .71}.get(key, target)
            self.assertEqual(metrics[key]["ratio"], expected)
            self.assertEqual(metrics[key]["verdict"], "pass" if expected == target else "fail")
            self.assertEqual(metrics[key]["samples"], candidate[key])
        self.assertEqual(metrics["check_ms"]["median"], 1)
        self.assertEqual(metrics["check_ms"]["p99"], 90)
        self.assertEqual(metrics["hover_ms"]["p99"], 51)

    def test_missing_or_zero_reference(self):
        rows = [dict(workload="selfhost", variant=v, samples={"release_ms": [i]}, status="ok")
                for i, v in enumerate(("A0", "custom"))]
        for group in (rows, rows[1:]):
            result = dog.summarize(group, "A0", dog.TARGETS)[-1]
            self.assertIsNone(result["ratio"])
            self.assertEqual(result["verdict"], "warn")


class HarnessCLI(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.output = self.root / "out/results.json"
        self.markdown = self.root / "out/report.md"
        self.compiler = self.root / "compiler with spaces"
        self.compiler.write_text("#!/bin/sh\necho called >> \"$0.calls\"\necho 'compiler diagnostic' >&2\nexit 17\n")
        self.compiler.chmod(0o755)

    def cli(self, script, *args, expected=0, mode="dry-run"):
        proc = subprocess.run([sys.executable, "-B", script, "--mode", mode,
                               "--out-json", self.output, "--out-md", self.markdown, *args],
                              cwd=self.root, capture_output=True, text=True, timeout=240)
        self.assertEqual(proc.returncode, expected, proc.stderr[-1500:])
        if expected == 2:
            self.assertIn("error:", proc.stderr)
            return
        data = json.loads(self.output.read_text())
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["mode"], mode)
        self.assertTrue(data["runs"])
        self.assertTrue({"head_sha", "baseline_sha", "os", "arch", "cpu_count", "mem_gb",
                         "timestamp_utc", "binaries"} <= data["provenance"].keys())
        md = self.markdown.read_text()
        self.assertIn("# " + data["suite"], md)
        self.assertIn("Median | p95 | p99 | Ratio", md)
        self.assertNotIn(b"\r", self.markdown.read_bytes())
        if mode == "dry-run":
            self.assertFalse(Path(str(self.compiler) + ".calls").exists())
            self.assertEqual(data["metrics"], [])
            for row in data["runs"]:
                self.assertEqual(row["status"], "skipped")
                self.assertIn("dry-run", row["reason"])
                self.assertIsNone(row["exit_code"])
                self.assertEqual(row["stderr"], "")
                self.assertEqual(row["samples"], {})
                self.assertTrue(row["commands"])
                for command in row["commands"]:
                    self.assertTrue(all(isinstance(arg, str) for arg in command["argv"]))
                    self.assertIsNone(command["exit_code"])
                self.assertIn(row["workload"], md)
        return data

    def test_pillars(self):
        report = self.cli(S3, "--kova-bin", self.compiler)
        self.assertEqual(report["pillars"], ["runtime", "obs", "fv", "pgo", "compiler"])
        commands = json.dumps(report["runs"])
        for key in ("bench_rt053.py", "bench_coro_ablation.py", "ci_obs_zero_cost_asm_gate.py",
                    "verify", "--use-verified-facts=live", "--obs=train", "--backend=direct-strict",
                    "--backend=llvm", "--self-link", "/usr/bin/time"):
            self.assertIn(key, commands)
        self.assertIn("libkova_rt.a", str(report["runs"][0]["missing"]))

    def test_subset_and_optional_baseline(self):
        report = self.cli(S3, "--kova-bin", self.compiler, "--baseline-bin", self.root / "old",
                          "--pillars", "fv")
        self.assertEqual(report["workloads"], ["fv.verify", "fv.pco"])
        self.assertEqual([r["variant"] for r in report["runs"]], ["baseline", "candidate"] * 2)
        self.assertFalse(report["provenance"]["binaries"]["baseline"]["available"])

    def test_dogfood(self):
        report = self.cli(S4, "--variant", f"A0={self.compiler}", "--variant", "patch=./other",
                          "--variants", "A0,patch")
        self.assertEqual(report["workloads"], list(dog.WORKLOADS))
        self.assertEqual([r["variant"] for r in report["runs"]],
                         ["A0", "patch", "patch", "A0"] * 4)
        self.assertIn("lsp", report["runs"][-1]["details"]["server"])
        report = self.cli(S4, "--variants", "A0,A7", "--order", "sequential", "--workloads", "stdlib")
        self.assertEqual([r["variant"] for r in report["runs"]], ["A0", "A0", "A7", "A7"])

    def test_bad_arguments(self):
        for script, args in [(S4, ["--variant", "no-path"]), (S4, ["--variants", "A8"]),
                             (S4, ["--workloads", "selfhost,selfhost"]), (S4, ["--order", "random"]),
                             (S3, []), (S3, ["--kova-bin", "kova", "--pillars", "bad"])]:
            with self.subTest(args=args):
                self.cli(script, *args, expected=2)

    def test_failure_evidence(self):
        report = self.cli(S4, "--variant", f"A0={self.compiler}", "--workloads", "incremental",
                          mode="quick", expected=1)
        self.assertEqual(report["metrics"], [])
        for row in report["runs"]:
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["exit_code"], 17)
            self.assertEqual(row["stderr"], "compiler diagnostic\n")

    def test_measured_report(self):
        self.compiler.write_text("""#!/bin/sh
if [ "$1" = --version ]; then echo fixture; exit 0; fi
if [ "$1" != verify ]; then exit 2; fi
echo '{"status":"proved","targets":[{}],"function_cache_hits":1}'
""")
        report = self.cli(S3, "--kova-bin", self.compiler, "--baseline-bin", self.compiler,
                          "--pillars", "fv", mode="quick", expected=1)
        # Unsupported PCO must leave the independent verification samples intact.
        self.assertEqual(len(report["metrics"]), 4)
        for metric in report["metrics"]:
            self.assertEqual(len(metric["samples"]), 3)
            self.assertTrue({"median", "p95", "p99", "ratio", "target", "verdict"} <= metric.keys())
            if metric["metric"] == "cache_hit_rate":
                self.assertEqual(metric["ratio"], 1)
            else:
                self.assertEqual(metric["statistic"], "p95")
        self.assertIn("1.0000×", self.markdown.read_text())


if __name__ == "__main__":
    unittest.main()
