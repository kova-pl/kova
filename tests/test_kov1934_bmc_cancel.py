import unittest
from unittest.mock import patch

from tools.fv_verify.bmc_cancel import replay
from tools.fv_verify.bmc_solver import Failure


class CancellationTests(unittest.TestCase):
    def test_real_wait(self):
        for mode, balance in (("leak", 1), ("double", -1), ("clean", 0)):
            with self.subTest(mode=mode):
                result = replay(mode)
                self.assertEqual(result["events"], ["claim", "suspend", "cancel"] + ["return"] * (1 - balance))
                self.assertEqual(result["decisions"][-1]["kind"], "INJECT_CANCEL")
                if balance:
                    trace = result["counterexamples"]["ownership"]
                    self.assertEqual(trace["bindings"]["held"], balance)
                else:
                    self.assertEqual(result["status"], "bounded_safe")
                if mode != "double":
                    self.assertTrue(result["unmapped"][0]["action"].startswith("finish#"))

    @patch.dict("os.environ", Z3_BIN="/missing/z3")
    def test_no_solver(self):
        with self.assertRaises(Failure):
            replay("leak")
