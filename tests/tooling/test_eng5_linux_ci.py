from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from run_ctest_shard import assign_shards

try:
    import yaml
except ImportError:
    yaml = None


class LinuxCITest(unittest.TestCase):
    def test_balance_is_independent_of_inventory_order(self):
        tests = [{"name": name, "properties": [{"name": "COST", "value": cost}]}
                 for name, cost in zip("abcd", [10, 9, 3, 2])]
        for inventory in (tests, reversed(tests)):
            self.assertEqual(assign_shards(inventory, 2, 1), [["a", "d"], ["b", "c"]])

    @unittest.skipUnless(yaml, "workflow checks require PyYAML")
    def test_linux_jobs(self):
        workflows = ROOT / ".github/workflows"
        jobs = yaml.safe_load((workflows / "ci.yml").read_text())["jobs"]
        linux = jobs["linux-x64-tests"]
        self.assertEqual(linux["strategy"]["matrix"]["shard"], [1, 2])
        step = next(s for s in linux["steps"] if "run_ctest_shard.py" in s.get("run", ""))
        self.assertEqual(step["env"]["SHARD"], "${{ matrix.shard }}")
        self.assertEqual(step["env"]["SHARD_COUNT"], "${{ strategy.job-total }}")
        self.assertIn('--shard "$SHARD" --count "$SHARD_COUNT"', step["run"])
        guard = yaml.safe_load((workflows / "cpp-loc-guard.yml").read_text())
        steps = guard["jobs"]["cpp-loc-guard"]["steps"]
        enforce = next(s for s in steps if s.get("run") ==
                       "python3 -B scripts/check_cpp_loc_guard.py --enforce --limit 15466")
        self.assertFalse(enforce.get("continue-on-error"))


if __name__ == "__main__":
    unittest.main()
