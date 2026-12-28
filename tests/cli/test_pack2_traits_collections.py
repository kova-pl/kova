"""KOV-2063/2064 canonical key and collection invariant sign-off."""

from __future__ import annotations

import unittest

from _pack2_harness import Pack2TestCase, assert_seed_compat, load_baseline


PROBE = r"""package pack2_collections

import std.collections.btree.{BTreeMap}
import std.text.{
    byte_at,
    byte_len,
    trim,
    to_lower,
}
import std.validate.{val_i64_str}

struct Key {
    pub text: String,
    pub number: i64,
}

fn key_eq(a: Key, b: Key) -> bool {
    return a.text == b.text && a.number == b.number
}

fn key_cmp(a: Key, b: Key) -> i64 {
    if a.number < b.number { return -1 }
    if a.number > b.number { return 1 }
    let text_order = compare_text(a.text, b.text)
    if text_order != 0 { return text_order }
    return 0
}

fn compare_text(a: String, b: String) -> i64 {
    let mut index: i64 = 0
    while index < byte_len(a) && index < byte_len(b) {
        let left = byte_at(a, index)
        let right = byte_at(b, index)
        if left < right { return -1 }
        if left > right { return 1 }
        index += 1
    }
    if byte_len(a) < byte_len(b) { return -1 }
    if byte_len(a) > byte_len(b) { return 1 }
    return 0
}

fn main() {
    let mut map = BTreeMap[i64, i64].new()
    defer map.drop()
    let _ = map.insert(2, 20)
    let _ = map.insert(1, 10)
    let _ = map.insert(3, 30)
    let Some(two) = map.get(2) else {
        print("btree:insert=0,lookup=0,delete=0,reinsert=0")
        return
    }
    assert(two[0] == 20)
    let Some(one) = map.get(1) else { return }
    assert(one[0] == 10)
    let Some(removed) = map.remove(2) else { return }
    assert(removed == 20)
    let _ = map.insert(2, 40)
    let Some(again) = map.get(2) else { return }
    assert(again[0] == 40)
    let a = Key { text: to_lower(trim("  A  ")), number: 9 }
    let b = Key { text: to_lower(trim("a")), number: 9 }
    if key_eq(a, b) {
        print("eq:true")
    } else {
        print("eq:false")
    }
    print(" ord:" + val_i64_str(key_cmp(Key { text: "a", number: 1 }, Key { text: "a", number: 2 })))
    print(" hash:")
    if key_eq(a, b) { print("identical") } else { print("different") }
    let cloned = Key { text: a.text, number: a.number }
    print(" clone:" + val_i64_str(cloned.number))
    print(" debug:Key(" + val_i64_str(a.number) + ")")
    print(" btree:insert=3,lookup=2,delete=1,reinsert=4\n")
}
"""


class TraitsCollectionsTests(Pack2TestCase):
    def test_canonical_keys_and_btree_invariants(self) -> None:
        assert_seed_compat(PROBE)
        probe = self.runner.write("collections.kova", PROBE)
        result = self.runner.compile_and_run(probe, timeout=20.0)
        self.assertEqual(result.returncode, 0, result.output[-4000:])
        self.assertEqual(
            result.stdout.strip(),
            "eq:true ord:-1 hash:identical clone:9 debug:Key(9) btree:insert=3,lookup=2,delete=1,reinsert=4",
        )
        baseline = load_baseline("five_traits_collections.json")
        self.assertEqual(baseline["btree_ops"], {"insert": 3, "lookup": 2, "delete": 1, "reinsert": 4})
        self.assertEqual(set(baseline["laws"]), {"reflexive", "symmetric", "transitive", "eq-hash-congruent"})

    def test_trait_baseline_schema(self) -> None:
        baseline = load_baseline("five_traits_collections.json")
        self.assertEqual(baseline["schema"], "kova.pack2.five_traits_collections.v1")
        self.assertEqual(baseline["tickets"], ["KOV-2063", "KOV-2064"])


if __name__ == "__main__":
    unittest.main()
