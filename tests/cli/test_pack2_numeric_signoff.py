"""KOV-2044 numeric sign-off against the pack2 differential oracle."""

from __future__ import annotations

import unittest

from _pack2_harness import DiffOracle, Pack2TestCase, assert_seed_compat, load_baseline


PROBE = r"""package pack2_numeric

import std.math.arith.{
    checked_add,
    checked_mul,
    checked_sub,
    saturating_add,
    saturating_sub,
    wrapping_add,
    wrapping_mul,
    wrapping_sub,
}
import std.math.{total_cmp_f64}
import std.text.{parse_f64}

fn main() {
    let max: i64 = 9223372036854775807
    let min: i64 = -9223372036854775807 - 1
    print_i64(wrapping_add(max, 1))
    print_i64(wrapping_sub(min, 1))
    print_i64(wrapping_mul(max, 2))
    print_i64(saturating_add(max, 1))
    print_i64(saturating_sub(min, 1))
    print_i64(saturating_add(max, max))
    match checked_add(max, 1) {
        Some(_) => print_i64(1),
        None => print_i64(0),
    }
    match checked_add(1, 2) {
        Some(value) => print_i64(value),
        None => print_i64(1),
    }
    match checked_sub(min, 1) {
        Some(_) => print_i64(1),
        None => print_i64(0),
    }
    match checked_sub(7, 2) {
        Some(value) => print_i64(value),
        None => print_i64(1),
    }
    match checked_mul(max, 2) {
        Some(_) => print_i64(1),
        None => print_i64(0),
    }
    match checked_mul(6, 7) {
        Some(value) => print_i64(value),
        None => print_i64(1),
    }
    print_i64(-7 / 2)
    print_i64(-7 % 2)
    let nan = parse_f64("NaN") ?? { 0.0 }
    let inf = parse_f64("Inf") ?? { 0.0 }
    let neg_zero = parse_f64("-0.0") ?? { 0.0 }
    print_i64(total_cmp_f64(nan, nan))
    print_i64(total_cmp_f64(inf, 1.0))
    print_i64(total_cmp_f64(neg_zero, 0.0))
}
"""


class NumericSignoffTests(Pack2TestCase):
    def test_numeric_contract_and_seed_cleanliness(self) -> None:
        assert_seed_compat(PROBE)
        probe = self.runner.write("numeric.kova", PROBE)
        result = self.runner.compile_and_run(probe, timeout=20.0)
        self.assertEqual(result.returncode, 0, result.output[-4000:])
        values = [int(line) for line in result.stdout.splitlines() if line.strip()]
        oracle = DiffOracle("numeric_diff_oracle.json")
        expected = [
            -9223372036854775808,
            9223372036854775807,
            -2,
            9223372036854775807,
            -9223372036854775808,
            9223372036854775807,
            0,
            3,
            0,
            5,
            0,
            42,
            -3,
            -1,
        ]
        self.assertEqual(values, expected)
        integer = oracle.baseline["integer"]
        self.assertEqual(values[0], integer["wrapping"]["add"]["i64::MAX + 1"])
        self.assertEqual(values[1], integer["wrapping"]["sub"]["i64::MIN - 1"])
        self.assertEqual(values[2], integer["wrapping"]["mul"]["i64::MAX * 2"])

    def test_baseline_schema_and_ticket_guard(self) -> None:
        baseline = load_baseline("numeric_diff_oracle.json")
        self.assertEqual(baseline["schema"], "kova.pack2.numeric_diff_oracle.v1")
        self.assertEqual(baseline["ticket"], "KOV-2044")
        self.assertIn("implicit_narrowing", baseline["casts"])


if __name__ == "__main__":
    unittest.main()
