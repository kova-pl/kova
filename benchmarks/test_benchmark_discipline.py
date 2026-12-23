import unittest

from benchmarks.benchmark_discipline import (
    abba_schedule,
    paired_status,
    stdout_sha256,
    verify_stdout_sha256,
)


class BenchmarkDisciplineTest(unittest.TestCase):
    def test_abba_schedule_balances_each_pair(self):
        schedule = abba_schedule("kova", "rust", 6)
        self.assertEqual(len(schedule), 12)
        self.assertEqual(schedule[:4], ["kova", "rust", "rust", "kova"])
        self.assertEqual(schedule.count("kova"), 6)
        self.assertEqual(schedule.count("rust"), 6)

    def test_stdout_digest_is_exact_and_verifiable(self):
        digest = stdout_sha256(b"checksum 42\n")
        self.assertEqual(verify_stdout_sha256(b"checksum 42\n", digest), digest)
        with self.assertRaises(ValueError):
            verify_stdout_sha256(b"checksum 43\n", digest)

    def test_short_measurement_is_inconclusive(self):
        self.assertEqual(paired_status(5)["status"], "Inconclusive")
        self.assertEqual(paired_status(6)["status"], "Pass")


if __name__ == "__main__":
    unittest.main()
