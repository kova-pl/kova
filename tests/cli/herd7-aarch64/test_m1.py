"""M1 contract tests run without a system Herd7 installation."""
import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[3] / "tools/baselines/herd7-aarch64"
sys.path.insert(0, str(BASE))
import matrix


class InventoryTests(unittest.TestCase):
    def test_complete(self):
        data = matrix.read_json(BASE / "matrix-v1.json")
        self.assertEqual(len(matrix.validate(data)), 17)
        self.assertIn("migration-local", data["unmapped"])
        self.assertIn("channel-match", data["unmapped"])

    def test_missing_duplicate_drift_conflict(self):
        for mutate in (lambda rows: rows.pop(),
                       lambda rows: rows.append(rows[0]),
                       lambda rows: rows[0].update(expected="Sometimes"),
                       lambda rows: rows[0].update(events="none"),
                       lambda rows: rows[0].update(sha256=""),
                       lambda rows: rows[0].update(reachable="")):
            data = matrix.read_json(BASE / "matrix-v1.json")
            mutate(data["cases"])
            with self.assertRaises(ValueError):
                matrix.validate(data)
