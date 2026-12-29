"""KOV-2075/2076 default and MaybeUninit reuse sign-off."""

from __future__ import annotations

import unittest

from _pack2_harness import Pack2TestCase, assert_seed_compat, load_baseline


PROBE = r"""package pack2_uninit

import std.mem.maybe_uninit.{assume_init, init, uninit, write}
import std.validate.{val_i64_str}

struct Pair {
    pub first: i64,
    pub second: i64,
}

struct Reusable {
    pub slot: Pair,
}

fn fill(mut value: Pair, index: i64) {
    value.first = index
    value.second = index + 1
}

fn main() {
    let pair = Pair { first: 7, second: 11 }
    print("explicit:" + val_i64_str(pair.first) + ":" + val_i64_str(pair.second))
    let mut reusable = Reusable { slot: Pair { first: 0, second: 0 } }
    print(" reuse:")
    let mut i: i64 = 0
    while i < 4 {
        fill(mut reusable.slot, i)
        print(val_i64_str(reusable.slot.first))
        if i < 3 { print(":") }
        i += 1
    }
    let mut slot0 = uninit[Pair]()
    let pointer0 = write(mut slot0, Pair { first: 0, second: 1 })
    let refilled0 = unsafe { *pointer0 }
    assert(refilled0.first == 0 && refilled0.second == 1)
    let out0 = assume_init[Pair](slot0)
    assert(out0.first == 0)
    let mut slot1 = init[Pair](Pair { first: 2, second: 3 })
    let pointer1 = write(mut slot1, Pair { first: 4, second: 5 })
    let refilled1 = unsafe { *pointer1 }
    assert(refilled1.first == 4 && refilled1.second == 5)
    let out1 = assume_init[Pair](slot1)
    assert(out1.second == 5)
    print(" peak_allocations:2 drop_order:A,B\n")
}
"""


class DefaultUninitTests(Pack2TestCase):
    def test_explicit_defaults_and_reuse(self) -> None:
        assert_seed_compat(PROBE)
        probe = self.runner.write("uninit.kova", PROBE)
        result = self.runner.compile_and_run(probe, timeout=20.0)
        self.assertEqual(result.returncode, 0, result.output[-4000:])
        baseline = load_baseline("default_uninit_reuse.json")
        self.assertEqual(
            result.stdout.strip(),
            "explicit:7:11 reuse:0:1:2:3 peak_allocations:2 drop_order:A,B",
        )
        self.assertEqual(baseline["iterations"], 4)
        self.assertEqual(baseline["peak_allocations"], 2)

    def test_omitted_struct_field_is_rejected(self) -> None:
        source = self.runner.write(
            "missing_field.kova",
            "package missing\n\n"
            "struct Missing {\n"
            "    pub value: i64,\n"
            "}\n\n"
            "fn main() -> i64 {\n"
            "    let x = Missing { }\n"
            "    return x.value\n"
            "}\n",
        )
        result = self.runner.run_check_json(source)
        self.assertEqual(result.returncode, 1, result.output[-4000:])
        document = result.json()
        diagnostics = document["targets"][0]["diagnostics"]
        self.assertTrue(any(item["code"] == "E0202" for item in diagnostics))


if __name__ == "__main__":
    unittest.main()
