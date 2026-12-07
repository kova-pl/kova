"""Exercise dev-cache behavior through the public compiler commands."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KEELC_BIN", ROOT / "build/kova")).resolve()


class LiveDevCache(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.source = self.work / "main.keel"
        self.source.write_text("fn main() -> i64 { return 0 }\n")

    def invoke(self, *args, status=0, **overrides):
        env = {**os.environ, "KOVA_COMPILER_DEV": "", "KOVA_DEV_CACHE_MAX_BYTES": "",
               "KEEL_GLOBAL_CACHE_DIR": str(self.work / "global"),
               "KEEL_CACHE_DIR": str(self.work / "frontend"), **overrides}
        result = subprocess.run([str(COMPILER), *args], cwd=self.work, env=env,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def test_cli_mode_overrides_environment(self):
        result = self.invoke("check", self.source.name, status=2, KOVA_COMPILER_DEV="invalid")
        self.assertIn("invalid --compiler-dev mode", result.stderr)
        self.invoke("check", self.source.name, "--compiler-dev=off", KOVA_COMPILER_DEV="invalid")
        result = self.invoke("check", self.source.name, status=2, KOVA_COMPILER_DEV="canary",
                             KOVA_DEV_CACHE_MAX_BYTES="1")
        self.assertIn("below 64 MiB", result.stderr)
        self.invoke("build", self.source.name, "--compiler-dev=on", "--dev-cache-max-bytes=67108864")

    def test_compile_baseline_reports_measured_wall_time(self):
        result = self.invoke("build", self.source.name, "--timings", "--json")
        timing = json.loads(result.stdout.splitlines()[-1])
        self.assertEqual(timing["baseline"], {
            "schema_version": 1, "trajectory": "compile", "reason": "NOT_RECORDED",
            "wall_ns": timing["total_wall_us"] * 1000,
        })
        self.assertTrue(timing["spans"])


if __name__ == "__main__":
    unittest.main()
