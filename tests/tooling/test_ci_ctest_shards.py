"""Coverage contracts for the macOS build and its CTest shards."""

import unittest

from scripts.run_ctest_shard import macos_shards


class MacosShardTests(unittest.TestCase):
    def setUp(self):
        self.abi = "kova_llvm_bridge_abi_tests"
        self.exclusive = ["kova_cgu_codegen_tests", "kova_llvm_zero_ll_bootstrap"]
        self.harness = "kova_coro_verifier_harness"
        self.names = [self.abi, *self.exclusive, self.harness, self.harness + "_2",
                      *(f"test_{i}" for i in range(177))]
        self.tests = [{"name": name, "properties": [
            {"name": "COST", "value": 640 if name.startswith(self.harness) else 6},
        ]} for name in self.names]

    def test_exact_partition_is_independent_of_inventory_order(self):
        shards = macos_shards(self.tests, 3)
        self.assertEqual(shards, macos_shards(self.tests[::-1], 3))
        first, second, third = shards
        self.assertEqual(first, self.exclusive)
        self.assertIn(self.harness, second)
        self.assertIn(self.harness + "_2", third)
        self.assertCountEqual([self.abi, *first, *second, *third], self.names)

    def test_incomplete_or_ambiguous_inventory_fails(self):
        for tests in (self.tests[1:], self.tests + self.tests[:1]):
            with self.assertRaises(ValueError):
                macos_shards(tests, 3)
