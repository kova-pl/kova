"""Exercise graph admission through the production compiler driver."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
LEDGER = HERE.parents[2] / "fixtures/verify_obs_conflict/v1/base_ledger_v1.json"


class Reconcile(unittest.TestCase):
    def test_effective_facts_require_graph_authorization(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "facts.json"
            command = [os.environ["KOVA"], "verify", "reconcile", "--ledger", LEDGER,
                       "--emit-effective-facts", out]
            missing = subprocess.run(command, capture_output=True, timeout=270)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn(b"requires --evidence-graph", missing.stderr)
            self.assertFalse(out.exists())
            command.extend(["--evidence-graph", HERE / "tlc_graph.json"])
            result = subprocess.run(command, capture_output=True, timeout=270)
            self.assertEqual(result.returncode, 12, result.stderr)
            self.assertEqual(json.loads(out.read_bytes())["functions"], [])
            out.unlink()
            stale = Path(folder) / "stale.json"
            stale.write_text(command[-1].read_text().replace("Inconclusive", "Proved"))
            command[-1] = stale
            self.assertNotEqual(subprocess.run(command, capture_output=True, timeout=270).returncode, 0)
            self.assertFalse(out.exists())


if __name__ == "__main__":
    unittest.main()
