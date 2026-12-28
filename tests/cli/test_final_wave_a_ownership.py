#!/usr/bin/env python3
# verify_cmd: KOVA_BIN="${KOVA_BIN:-/tmp/v-gfwa2/kova}" PYTHONPATH="$PWD/tests/cli:$PWD" python3 -B -m unittest -v tests/cli/test_final_wave_a_ownership.py
"""KOV-2141 ownership acceptance coverage for move-only container values."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import sys
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from _final_wave_a_harness import (
    assert_clean_pass,
    assert_diag_code,
    run_kova,
    write_fixture,
)


class FinalWaveAOwnershipTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="gfwa2-ownership-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def check(self, rel: str, source: str):
        path = write_fixture(self.tmp, rel, source)
        return run_kova(["check", str(path)], cwd=self.tmp)

    def test_vec_push_marks_move_only_value_moved(self) -> None:
        proc = self.check(
            "vec_move.kova",
            """package ownership_fixture

import std.collections.{Vec}

@unique
struct NonCopyVal {
    id: i64,
}

fn use_after_push() -> i64 {
    let value = NonCopyVal { id: 7 }
    let mut items = Vec[NonCopyVal].with_capacity(1)
    items.push(value)
    return value.id
}
""",
        )
        assert_diag_code(proc, "E0208")
        self.assertIn("moved field `id`", proc.stdout + proc.stderr)

    def test_hashmap_and_hashset_non_copy_rejected_before_escape(self) -> None:
        proc = self.check(
            "non_copy_map.kova",
            """package ownership_fixture

import std.collections.{HashMap, HashSet}

@unique
struct NonCopyVal {
    id: i64,
}

fn map_get_returns_view() -> i64 {
    let mut m = HashMap[String, NonCopyVal].with_capacity(2)
    m.insert("k", NonCopyVal { id: 1 })
    let view = m.get("k")
    return view.index(0).id
}

fn set_requires_hash_key() -> i64 {
    let mut s = HashSet[NonCopyVal].with_capacity(2)
    s.insert(NonCopyVal { id: 2 })
    return 0
}
""",
        )
        assert_diag_code(proc, "E0210")
        combined = proc.stdout + proc.stderr
        self.assertIn("std.cmp.Eq", combined)
        self.assertIn("std.hash.Hash", combined)
        self.assertNotIn("E0507", combined)

    def test_escape_borrow_from_local_collection_rejected(self) -> None:
        proc = self.check(
            "escape_ref.kova",
            """package ownership_fixture

import std.collections.{HashMap}

fn escaping_value() -> []String {
    let mut map = HashMap[String, String].with_capacity(2)
    map.insert("k", "payload")
    return map.get("k")
}
""",
        )
        assert_diag_code(proc, "E0712")
        self.assertIn("cannot return a borrowed slice from `map`", proc.stdout + proc.stderr)

    def test_owned_remove_and_pop_passes(self) -> None:
        proc = self.check(
            "owned_transfer.kova",
            """package ownership_fixture

import std.collections.{HashMap, Vec}

@unique
struct NonCopyVal {
    id: i64,
}

fn transfer_owned() -> i64 {
    let mut map = HashMap[String, NonCopyVal].with_capacity(2)
    map.insert("k", NonCopyVal { id: 11 })
    let removed = map.remove("k")
    let mut items = Vec[NonCopyVal].with_capacity(2)
    items.push(NonCopyVal { id: 13 })
    let popped = items.pop()
    if removed.is_some() && popped.is_some() { return 1 }
    return 0
}
""",
        )
        assert_clean_pass(proc)
        self.assertNotIn("warning[", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
