"""Exercise the resource governor through the rebuilt compiler."""

import json
import os
from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KEELC_BIN", ROOT / "build" / "kova")).resolve()


class ResourcesCliTests(unittest.TestCase):
    def run_resources(self, *args, max_jobs=""):
        return subprocess.run(
            [str(COMPILER), "resources", *args],
            cwd=ROOT,
            env=dict(os.environ, KOVA_MAX_JOBS=max_jobs),
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_status_reports_host_and_effective_budget(self):
        result = self.run_resources("status", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(result.stdout)
        self.assertEqual(status["schema"], "kova.arg.status.v1")
        self.assertFalse(status["consumes_business_grant"])
        cpu, memory, policy = (status[key] for key in ("cpu_milli", "memory_bytes", "policy"))
        self.assertGreater(cpu["capacity"], 0)
        self.assertGreater(memory["capacity"], 0)
        self.assertGreaterEqual(memory["available"], 0)
        self.assertLessEqual(memory["test_budget"], memory["soft_ceiling"])
        self.assertEqual(
            status["test_jobs"],
            max(1, min(cpu["desired"] // 1000, memory["test_budget"] // policy["test_worker_memory_bytes"])),
        )

        capped = self.run_resources("status", "--json", max_jobs="1")
        self.assertEqual(capped.returncode, 0, capped.stderr)
        self.assertEqual(json.loads(capped.stdout)["test_jobs"], 1)

    def test_text_help_and_invalid_arguments(self):
        text = self.run_resources("status")
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("Adaptive test jobs", text.stdout)
        help_result = self.run_resources("--help")
        self.assertEqual(help_result.returncode, 0)
        self.assertIn("resources status [--json]", help_result.stdout)
        for args in ((), ("unknown",), ("status", "--invalid"), ("status", "--json", "extra")):
            result = self.run_resources(*args)
            self.assertEqual(result.returncode, 2, args)
            self.assertEqual(result.stdout, "")
            self.assertIn("resources status [--json]", result.stderr)


if __name__ == "__main__":
    unittest.main()
