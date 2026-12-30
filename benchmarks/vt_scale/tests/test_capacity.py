import importlib.util
from pathlib import Path
import sys
import unittest

path = Path(__file__).resolve().parents[1] / 'capacity' / 'core.py'
spec = importlib.util.spec_from_file_location('capacity_core', path)
core = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = core
spec.loader.exec_module(core)


class CapacityTests(unittest.TestCase):
    def test_schedule_and_lag(self):
        self.assertEqual(core.scheduled_arrivals(10, 2, 3), [10, 500000010, 1000000010])
        clean = [core.Arrival(10, 11, 20, True)]
        self.assertTrue(core.generator_valid(clean, 1))
        self.assertFalse(core.generator_valid(clean, 0))

    def test_open_loop_retains_rejections(self):
        import time
        results, valid = core.run_open_loop(lambda: (time.sleep(.02) or True), 1000, 10, 1, 100_000_000)
        self.assertTrue(valid)
        self.assertEqual(len(results), 10)
        self.assertGreater(sum(not a.success for a in results), 0)

    def test_debt_growth_invalidates_low_latency(self):
        arrivals = [core.Arrival(0, 0, 1, True)] * 10
        summary = core.summarize(arrivals, 1, 10)
        sla = dict(throughput=10, p99_ns=10, p999_ns=10)
        self.assertFalse(core.sustainable(summary, True, [{'bytes': 1}, {'bytes': 2}, {'bytes': 3}], ['bytes'], sla))
        self.assertTrue(core.sustainable(summary, True, [{'bytes': 3}, {'bytes': 2}, {'bytes': 1}], ['bytes'], sla))
        self.assertFalse(core.sustainable(summary, True, [], ['bytes'], sla))


if __name__ == '__main__':
    unittest.main()
