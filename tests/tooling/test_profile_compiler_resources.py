"""Exercise resource accounting through the profiler's command-line interface."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

from scripts.profile_compiler_resources import MIB, sample_hot_frames

PROFILER = Path(__file__).resolve().parents[2] / "scripts" / "profile_compiler_resources.py"


class ProfileCompilerResourcesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="compiler-resource-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def profile(self, workload, *options, exit_code=0):
        result = subprocess.run(
            [
                sys.executable, str(PROFILER),
                "--cwd", str(self.root),
                "--cache-dir", "cas", "--temp-dir", "temp",
                "--track", "build=build", "--output", "build/program",
                "--json", str(self.root / "profile.json"),
                "--markdown", str(self.root / "profile.md"),
                *options, "--", sys.executable, "-c", textwrap.dedent(workload),
            ],
            capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
        return (
            json.loads((self.root / "profile.json").read_text(encoding="utf-8")),
            (self.root / "profile.md").read_text(encoding="utf-8"),
        )

    def test_live_accounting_and_reports(self):
        (self.root / "cas").mkdir()
        (self.root / "cas" / "preexisting").write_bytes(b"warm")
        report, markdown = self.profile("""
            import os
            from pathlib import Path
            import time

            def publish(path, payload):
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())

            mem = bytearray(b"x") * (24 * 1024**2)
            cache = Path(os.environ["KEEL_GLOBAL_CACHE_DIR"]) / "objects" / "artifact"
            intermediate = Path(os.environ["TMPDIR"]) / "module.bc"
            assert os.environ["TMPDIR"] == os.environ["TMP"] == os.environ["TEMP"]
            publish(cache, b"c" * 1024**2)
            publish(intermediate, b"i" * (2 * 1024**2))
            begin = time.monotonic()
            while time.monotonic() - begin < 0.35:
                sum(mem[:4096])
            publish(Path("build/program"), b"p" * (4 * 1024**2))
            intermediate.unlink()
        """, "--interval-ms", "5")

        self.assertGreaterEqual(report["wall_ms"], 350)
        self.assertGreater(report["cpu"]["user_ms"], 0)
        self.assertGreaterEqual(report["cpu"]["sys_ms"], 0)
        self.assertEqual(report["exit_code"], 0)
        memory = report["memory"]
        if sys.platform == "win32":
            self.assertGreaterEqual(memory["peak_job_memory_bytes"], 24 * MIB)
            write_counter = "transfer_write_bytes"
        else:
            self.assertGreaterEqual(memory["peak_rss_bytes"], 24 * MIB)
            write_counter = "storage_write_bytes"
            if sys.platform == "darwin":
                self.assertGreater(memory["peak_phys_footprint_bytes"], 0)
            elif sys.platform.startswith("linux"):
                self.assertGreater(memory["sampled_vmhwm_bytes"], 0)
                self.assertGreaterEqual(report["io"]["logical_write_bytes"], 7 * MIB)
        written = report["io"][write_counter]
        self.assertGreaterEqual(written, 7 * MIB)
        footprints = report["footprints"]
        self.assertEqual(footprints["cache"]["baseline_bytes"], 4)
        self.assertEqual(footprints["cache"]["net_growth_bytes"], MIB)
        self.assertEqual(footprints["cache"]["groups"]["objects"]["final_bytes"], MIB)
        self.assertEqual(footprints["temp"]["peak_bytes"], 2 * MIB)
        self.assertEqual(footprints["temp"]["groups"][".bc"]["peak_bytes"], 2 * MIB)
        self.assertEqual(footprints["temp"]["final_bytes"], 0)
        self.assertEqual(footprints["build"]["final_bytes"], 4 * MIB)
        self.assertEqual(footprints["output"]["final_bytes"], 4 * MIB)
        if sys.platform != "win32":
            self.assertGreaterEqual(footprints["build"]["final_allocated_bytes"], 4 * MIB)
        self.assertTrue(all(row["scan_errors"] == 0 for row in footprints.values()))
        self.assertEqual(
            report["write_amplification"],
            {"counter": write_counter, "output_bytes": 4 * MIB,
             "write_to_output_ratio": written / (4 * MIB)},
        )
        for phrase in ("Compiler resource profile", "Wall (ms)", "Footprints (MiB)",
                       "| output |", "| temp | .bc |", "Write amplification"):
            self.assertIn(phrase, markdown)

    def test_short_failed_workload_preserves_final_counters(self):
        report, _ = self.profile("""
            import os
            from pathlib import Path
            Path("build").mkdir()
            with open("build/program", "wb") as stream:
                stream.write(b"x" * (2 * 1024**2))
                stream.flush()
                os.fsync(stream.fileno())
            raise SystemExit(7)
        """, "--interval-ms", "60000", exit_code=7)

        # The command can finish between polls. Read the OS counters before
        # reaping the process and take an independent final footprint scan.
        self.assertEqual(report["exit_code"], 7)
        write_counter = report["write_amplification"]["counter"]
        self.assertGreaterEqual(report["io"][write_counter], 2 * MIB)
        self.assertEqual(report["footprints"]["output"]["final_bytes"], 2 * MIB)

    def test_sample_leaf_summary_counts_and_limit(self):
        lines = ["Call graph:", "    123 setup()",
                 "Sort by top of stack, same collapsed (when >= 5):"]
        lines.extend(f"      function_{i}  (in kova)        {100 - i}" for i in range(18))
        lines.extend(["Binary Images:", "     unrelated image        999"])
        frames = sample_hot_frames("\n".join(lines))
        self.assertEqual(len(frames), 15)
        self.assertEqual(frames[0], {"symbol": "function_0  (in kova)", "samples": 100})
        self.assertEqual(frames[-1]["samples"], 86)


if __name__ == "__main__":
    unittest.main()
