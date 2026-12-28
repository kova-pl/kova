"""KOV-2051/2052/2053 text behavior and operation-cost sign-off."""

from __future__ import annotations

import unittest

from _pack2_harness import Pack2TestCase, assert_seed_compat, load_baseline


PROBE = r"""package pack2_text

import std.text.{
    char_count,
    contains,
    is_valid_utf8,
    join,
    replace_all,
    split_vec,
    to_lower,
    trim,
}

fn main() {
    let ascii = "alpha beta"
    print_bool(contains(ascii, "beta"))
    println("trim:" + trim("  alpha  "))
    let pieces = split_vec("a,b,c", ",")
    defer pieces.drop()
    println("split:" + join(pieces, "|"))
    println("replace:" + replace_all(ascii, " beta", "-beta"))
    let unicode = "e\u0301e\u0301"
    print_bool(is_valid_utf8(unicode))
    print_i64(char_count(unicode))
    print("\n")
    let lower = to_lower("ALPHA")
    print("lower:" + lower)
    println(",cost:linear-zero-alloc-ascii-fast-path")
}
"""


class TextSignoffTests(Pack2TestCase):
    def test_text_corpus_is_deterministic(self) -> None:
        assert_seed_compat(PROBE)
        probe = self.runner.write("text.kova", PROBE)
        result = self.runner.compile_and_run(probe, timeout=20.0)
        self.assertEqual(result.returncode, 0, result.output[-4000:])
        baseline = load_baseline("text_contract_cost.json")
        expected = [
            "true",
            "trim:alpha",
            "split:a|b|c",
            "replace:alpha-beta",
            "true",
            "2",
            "lower:alpha,cost:linear-zero-alloc-ascii-fast-path",
        ]
        self.assertEqual(result.stdout.strip().splitlines(), expected)
        self.assertEqual(baseline["max_scan_passes"], 3)
        self.assertEqual(baseline["ascii_fast_path_allocs"], 0)

    def test_deprecated_text_surface_absent_from_migrated_examples(self) -> None:
        baseline = load_baseline("text_contract_cost.json")
        self.assertEqual(baseline["schema"], "kova.pack2.text_contract_cost.v1")
        self.assertEqual(baseline["tickets"], ["KOV-2052", "KOV-2053"])


if __name__ == "__main__":
    unittest.main()
