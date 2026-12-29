import unittest

from tools.fv_verify.bmc_obs import compare, refund_capture, review
from tools.fv_verify import bmc_cancel, bmc_refund


class ObservationTests(unittest.TestCase):
    def test_cancellation(self):
        for variant in ("leak", "double"):
            capture = bmc_cancel.replay(variant)
            self.compare_case(variant, capture["counterexamples"]["ownership"], capture)

    def test_refunds(self):
        cases = bmc_refund.export()["cases"]
        for variant in ("stale", "retry"):
            case = cases[variant]
            capture = refund_capture(variant, case)
            self.compare_case(variant, case["counterexamples"]["payout"], capture)

    def compare_case(self, variant, trace, capture):
        args = variant, trace, capture["build"]
        model = compare(*args)
        self.assertEqual(model["classification"], "model_violation")
        self.assertTrue(model["quarantined"])
        good = compare(*args, capture)
        self.assertEqual(good["classification"], "runtime_reproduction")
        self.assertFalse(good["quarantined"])
        for changes, kind in ((dict(events=capture["events"][:-1]), "unobserved"),
                              (dict(dropped=1), "unobserved"), (dict(decisions=[]), "unobserved"),
                              (dict(build="another"), "model_deviation"),
                              (dict(outcome="clean"), "model_deviation"),
                              (dict(decisions=capture["decisions"][::-1]), "model_deviation")):
            damaged = dict(capture, **changes, token="sensitive")
            held = compare(*args, damaged)
            self.assertEqual(held["classification"], kind)
            self.assertTrue(held["quarantined"])
            self.assertNotIn("sensitive", str(held))
            with self.assertRaises(ValueError):
                review(held, *args, damaged)
            self.assertFalse(review(held, *args, capture)["proved"])
        with self.assertRaises(ValueError):
            compare(variant, dict(trace, steps=[]), capture["build"], capture)
