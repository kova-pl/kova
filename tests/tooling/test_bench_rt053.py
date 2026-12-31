import unittest

from scripts.bench_rt053 import CPU, PIN, fairness, gates


class RuntimeGates(unittest.TestCase):
    def setUp(self):
        self.rows = []
        self.modes = ("interactive", "timer_250")
        self.cal = {}
        for mode in self.modes:
            self.cal[mode] = dict(capacity=10000, overloaded=12000, trials=[
                dict(rate=10000, offered=10000, completed_in_window=10000),
                dict(rate=12000, offered=12000, completed_in_window=11000)])
        for rep in range(7):
            for mode in (*CPU, "pinned", "candidate", *self.modes):
                row = dict(workload=mode, seconds=60, warmup=10, repetition=rep, rate=7000)
                if mode in CPU:
                    weights = [4, 3, 1] if mode == "mixed_431" else [1, 2, 4]
                    row.update(weights=weights, cpu_ns=[weights] * 60)
                    row.update(fairness(row))
                elif mode in self.modes:
                    row.update(load_pct=70, offered=420000, channel_samples=100000,
                               timer_samples=420000, channel_rejected=0, precise=True, fallback=0)
                    for key in ("channel_internal_ns", "timer_internal_ns", "firing_ns", "timer_resume_ns"):
                        row[key] = [100, 150000, 500000]
                elif mode == "pinned":
                    row.update(revision=PIN, batches_s=100)
                else:
                    row.update(revision="candidate", batches_s=97)
                self.rows.append(row)

    def failures(self):
        return {k for k, v in gates(self.rows, self.cal, self.modes).items() if not v["passed"]}

    def test_inclusive_boundaries_and_weight_normalization(self):
        self.assertFalse(self.failures())
        self.assertEqual(self.rows[2]["weighted_jain"], [1] * 60)
        unequal = fairness(dict(weights=[1, 2, 4], seconds=1, cpu_ns=[[100, 100, 100]]))
        self.assertLess(unequal["weighted_jain"][0], .8)
        self.assertGreater(unequal["max_relative_error"], .05)

    def test_latency_gates_are_independent(self):
        self.rows[-1]["timer_resume_ns"][2] = 1000000
        self.rows[-1]["firing_ns"][1] += 1
        self.rows[-2]["channel_internal_ns"][2] += 1
        self.assertEqual(self.failures(), {
            "timer_250.timer_resume_ns.primary_p99.9", "timer_250.timer_resume_ns.p99.9",
            "timer_250.firing_ns.p99", "interactive.channel_internal_ns.p99.9"})

    def test_missing_evidence_and_regressions(self):
        self.rows[-1].update(timer_samples=0, rate=8000, early=1, timer_internal_ns=None)
        self.rows[-2].update(channel_samples=99999, warmup=9, seconds=59)
        self.cal["interactive"]["trials"] = []
        for row in self.rows:
            if row["workload"] == "candidate":
                row["batches_s"] = 96
        self.rows.pop(2)
        self.assertTrue({"historical_l0_ratio", "early", "timer_250.calibrated",
                         "interactive.calibrated", "timer_250.timer_internal_ns.p99",
                         "warmup_s", "measurement_s", "interactive.resumed_samples",
                         "groups_1_2_4.repetitions", "timer_250.missing_returns"} <= self.failures())
