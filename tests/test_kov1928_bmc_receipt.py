import unittest

from test_kov1929_bmc_solver import counter
from tools.fv_verify.bmc_schedule import Schedule
from tools.fv_verify.bmc_receipt import matches, receipt


class ReceiptTests(unittest.TestCase):
    def test_isolation(self):
        schedule = Schedule(counter())
        context = dict(solver="z3-1", environment="linux", assumptions=[], dependencies="v1")
        results = {"below_two": dict(status="bounded_safe", completed_depth=1)}
        fresh = receipt(schedule, 1, results, **context)
        self.assertTrue(matches(fresh, fresh))
        self.assertFalse(fresh["may_eliminate_checks"])
        self.assertFalse(matches(dict(fresh, schema="kova.verify.receipt.v1"), fresh))
        for key in context:
            other = receipt(schedule, 1, results, **dict(context, **{key: "changed"}))
            self.assertFalse(matches(fresh, other))
        schedule.model["init"] = ["s1"]
        self.assertFalse(matches(fresh, receipt(schedule, 1, results, **context)))
        for partial in ({}, results, dict(results, extra={}), {"below_two": {"status": "unknown"}}):
            bad = receipt(schedule, 2, partial, **context)
            self.assertFalse(matches(bad, bad))
        schedule.targets.clear()
        self.assertFalse(receipt(schedule, 1, {}, **context)["status"] == "bounded_safe")
