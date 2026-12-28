"""Compile each capability violation alone so an unrelated error cannot mask it."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BIN = os.environ.get("KOVA_BIN", str(ROOT / "build/kova"))
PRELUDE = """
import std.collections.{HashKey, HashMap, HashSet, IndexMap, Map, hash_get_bytes}
import std.collections.btree.{BTreeKey, BTreeMap, BTreeSet, btree_get_bytes}
import std.hash.{XxHash3Builder}

@unique
struct Resource { id: i64 }
impl Drop for Resource {
    fn drop(move self) -> void {}
}
impl HashKey for Resource {
    @no_suspend
    fn hash(self) -> i64 { return self.id }
    @no_suspend
    fn equal(self, other: Resource) -> bool { return self.id == other.id }
}
impl BTreeKey for Resource {
    @no_suspend
    fn compare(self, other: Resource) -> i64 { return self.id - other.id }
}
fn id(x: Option[[]mut i64]) -> Option[[]mut i64] { return x }
fn require_copy[T: Copy](x: T) -> void {}
"""
MAPS = ("HashMap", "IndexMap", "BTreeMap")
SETS = ("HashSet", "BTreeSet")


class MapSetCapabilities(unittest.TestCase):
    def reject(self, body, diagnostic, detail):
        with self.subTest(body=body), tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "case.kova"
            src.write_text(PRELUDE + "\nfn main() -> void {\n" + body + "\n}\n")
            result = subprocess.run(
                [BIN, "check", str(src)], cwd=tmp, timeout=90,
                env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT),
                         KOVA_STD_DIR=str(ROOT / "std"), KOVA_NO_CACHE="1"),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(diagnostic, result.stdout)
            self.assertIn(detail, result.stdout)

    def test_unique_owners(self):
        constructors = [f"{m}[i64, i64].new()" for m in MAPS]
        constructors.extend(f"{s}[i64].new()" for s in SETS)
        constructors.append("Map[i64, i64, XxHash3Builder].new(XxHash3Builder.new())")
        for ctor in constructors:
            self.reject(f"require_copy({ctor})", "E0210", "trait `Copy`")

    def test_non_clone_snapshots(self):
        for m in MAPS:
            for call in ("values()", "index_get(1)", "get_or_insert(1, Resource { id: 0 })"):
                self.reject(f"let mut m = {m}[i64, Resource].new()\nlet _ = m.{call}",
                            "E0210", "trait `Clone`")
            self.reject(f"let m = {m}[Resource, i64].new()\nlet _ = m.keys()",
                        "E0210", "trait `Clone`")
        for call in ("entries()", "range(0, 2)", "range_inclusive(0, 2)"):
            self.reject(f"let m = BTreeMap[i64, Resource].new()\nlet _ = m.{call}",
                        "E0210", "trait `Clone`")
        for s in SETS:
            for op in ("union", "intersection", "difference"):
                self.reject(f"let s = {s}[Resource].new()\nlet _ = s.{op}(s)",
                            "E0210", "trait `Clone`")

    def test_by_value_projection_cannot_drop_a_live_entry(self):
        for m in MAPS:
            self.reject(f"let m = {m}[i64, Resource].new()\nlet _ = m.iter_get(0)",
                        "E0210", "trait `Copy`")
        for s in SETS:
            self.reject(f"let s = {s}[Resource].new()\nlet _ = s.iter_get(0)",
                        "E0210", "trait `Copy`")

    def test_by_value_projection_cannot_duplicate_mutable_slice(self):
        for m in MAPS:
            extra = ("first()", "lower_bound(0)") if m == "BTreeMap" else ("get_index(0)",)
            for call in ("iter_get(0)", *extra):
                self.reject(f"let m = {m}[i64, []mut i64].new()\nlet _ = m.{call}",
                            "E0210", "trait `Copy`")

        for m, lookup in (("HashMap", "hash_get_bytes"), ("BTreeMap", "btree_get_bytes")):
            self.reject(f'let mut m = {m}[String, []mut i64].new()\n'
                        f'let _ = {lookup}[[]mut i64](mut m, "key".as_bytes())',
                        "E0210", "trait `Copy`")

    def test_lookup_does_not_survive_mutation(self):
        constructors = [f"{m}[i64, i64].new()" for m in MAPS]
        constructors.append("Map[i64, i64, XxHash3Builder].new(XxHash3Builder.new())")
        for ctor in constructors:
            for method in ("get", "get_mut"):
                self.reject(f"""
let mut m = {ctor}
let _ = m.insert(0, 1)
let Some(view) = m.{method}(0) else {{ return }}
let _ = m.insert(1, 2)
assert(view[0] == 1)
""", "E0712", "borrowed")

    def test_nested_mut_lookup_does_not_survive_mutation(self):
        self.reject("""
let mut m = HashMap[i64, i64].new()
let _ = m.insert(0, 1)
let v = id(m.get_mut(0))
let _ = m.insert(1, 2)
let Some(view) = v else { return }
assert(view[0] == 1)
""", "E0712", "borrowed")

    def test_inline_tree_slots_reject_move_only_keys(self):
        for ctor, args in (("BTreeSet[Resource]", "Resource { id: 1 }"),
                           ("BTreeMap[Resource, i64]", "Resource { id: 1 }, 2")):
            self.reject(f"let mut t = {ctor}.new()\nlet _ = t.insert({args})",
                        "E0713", "non-Copy")

    def test_set_keys_have_no_mutable_lookup(self):
        for s in SETS:
            self.reject(f"let mut s = {s}[i64].new()\nlet _ = s.get_mut(0)",
                        "E0201", "get_mut")


if __name__ == "__main__":
    unittest.main()
