import json
import unittest

from tools.fv_verify.bmc_refund import export, replay


class RefundTests(unittest.TestCase):
    def test_export(self):
        data = json.loads(json.dumps(export()))
        self.assertTrue(data["valid_single_amount"])
        for variant, case in data["cases"].items():
            rows = replay(variant, case["events"])
            self.assertEqual(rows, case["replay"])
            self.assertFalse(any(r["unknown"] and r["success"] for r in rows))
            if variant == "fixed":
                self.assertEqual(case["status"], "bounded_safe")
                self.assertEqual(rows[-1]["external"], 60)
                self.assertTrue(rows[-1]["success"])
                self.assertTrue(rows[-2]["unknown"])
            else:
                self.assertEqual(rows[-1]["external"], 120)
                self.assertEqual([r["event"] for r in rows], ["read", "read", "pay", "pay"]
                                 if variant == "stale" else ["reserve", "lost_ack", "retry"])

    def test_no_blind_confirmation(self):
        with self.assertRaises(ValueError):
            replay("fixed", [("a", "reserve"), ("a", "lost_ack"), ("b", "readback")])
