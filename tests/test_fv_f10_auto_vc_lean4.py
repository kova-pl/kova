import unittest

from tools.fv_verify.auto_vc_lean4 import I64_MIN, verify_keel_function_end_to_end


class TestFvF10AutoVcLean4(unittest.TestCase):
    def test_std_math_abs_i64_auto_proved_in_z3_and_lean4_kernel(self) -> None:
        keel_src = """
        @ensures(result >= 0)
        pub fn abs_i64(value: i64) -> i64 {
            if value == -9223372036854775807 - 1 { return 9223372036854775807 }
            return if value < 0 { -value } else { value }
        }
        """
        res = verify_keel_function_end_to_end(keel_src)
        self.assertTrue(res["accepted"], msg=str(res))
        self.assertEqual(res["verdict"], "proved")
        self.assertEqual(res["evidence_kind"], "kernel_checked")
        self.assertGreater(res["z3_proof_audit"]["sexpr_bytes"], 20)

    def test_clamp_and_old_snapshot_contract_auto_proved(self) -> None:
        clamp_src = """
        @requires(lo <= hi)
        @ensures(result >= lo && result <= hi)
        pub fn clamp_i64(x: i64, lo: i64, hi: i64) -> i64 {
            if x < lo { return lo }
            if x > hi { return hi }
            return x
        }
        """
        res1 = verify_keel_function_end_to_end(clamp_src)
        self.assertTrue(res1["accepted"], msg=str(res1))
        self.assertEqual(res1["evidence_kind"], "kernel_checked")

        deposit_src = """
        @requires(bal >= 0 && delta > 0 && bal <= 1000000 && delta <= 1000000)
        @ensures(result == old(bal) + delta && result > old(bal))
        pub fn checked_deposit(bal: i64, delta: i64) -> i64 {
            let next_bal: i64 = bal + delta
            return next_bal
        }
        """
        res2 = verify_keel_function_end_to_end(deposit_src)
        self.assertTrue(res2["accepted"], msg=str(res2))
        self.assertEqual(res2["evidence_kind"], "kernel_checked")

    def test_buggy_abs_without_i64_min_guard_refuted_with_exact_counterexample(self) -> None:
        buggy_src = """
        @ensures(result >= 0)
        pub fn buggy_abs_i64(value: i64) -> i64 {
            return if value < 0 { -value } else { value }
        }
        """
        res = verify_keel_function_end_to_end(buggy_src)
        self.assertFalse(res["accepted"])
        self.assertEqual(res["verdict"], "refuted")
        self.assertEqual(res["counterexample"]["value"], I64_MIN)

    def test_intermediate_and_conditional_return_overflow_are_refuted(self) -> None:
        for body in (
            "return (x + 1) - 1",
            "if x > 0 { return (x + 1) - 1 }\nreturn x",
        ):
            with self.subTest(body=body):
                source = f"@ensures(result == x)\nfn f(x: i64) -> i64 {{\n{body}\n}}"
                result = verify_keel_function_end_to_end(source)
                self.assertEqual(result["verdict"], "refuted", result)
                self.assertEqual(result["counterexample"]["x"], (1 << 63) - 1)

    def test_extractor_divergence_gate_rejects_skew(self) -> None:
        src = """
        @ensures(result >= a && result >= b)
        pub fn max_i64(a: i64, b: i64) -> i64 {
            return if a > b { a } else { b }
        }
        """
        res = verify_keel_function_end_to_end(src, inject_extractor_skew=True)
        self.assertFalse(res["accepted"])
        self.assertEqual(res["verdict"], "extractor_divergence")


if __name__ == "__main__":
    unittest.main()
