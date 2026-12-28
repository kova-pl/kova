"""KOV-2058 collection behavior and located diagnostics."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if __package__:
    from .test_diag_agent_format import Compiler
else:
    from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]


class HashCollectionContracts(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(TemporaryDirectory(prefix="kova-kov2058-"))
        binary = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        self.compiler = Compiler(binary, Path(work))

    def test_conformance_programs(self):
        for name in ("borrowed_keys", "col_10_keys"):
            with self.subTest(name=name):
                self.compiler.run("run", ROOT / "tests/conformance" / f"{name}.kova")

    def test_float_keys_require_total_equality_and_hashing(self):
        for name, args in (("HashMap", "f64, i64"), ("HashSet", "f64"),
                           ("IndexMap", "f64, i64"), ("IndexSet", "f64")):
            with self.subTest(collection=name):
                source = self.compiler.source("float_key.kova",
                    f"import std.collections.{{{name}}}\n"
                    f"fn main() {{ let _ = {name}[{args}].new() }}\n")
                diagnostics = self.compiler.diagnostics(source)
                self.assertTrue(any(d["code"] == "E0210" and d["line"] == 2
                                    and d["col"] > 0 and "f64" in d["message"]
                                    and "Eq" in d["message"] for d in diagnostics),
                                diagnostics)

    def test_keys_and_set_members_cannot_be_borrowed_mutably(self):
        for name, args, seed in (("HashMap", "i64, i64", "1, 2"),
                                 ("IndexMap", "i64, i64", "1, 2"),
                                 ("HashSet", "i64", "1"),
                                 ("IndexSet", "i64", "1")):
            with self.subTest(collection=name):
                source = self.compiler.source("immutable_key.kova",
                    f"import std.collections.{{{name}}}\n"
                    f"fn main() {{\n"
                    f"    let mut collection = {name}[{args}].new()\n"
                    f"    let _ = collection.insert({seed})\n"
                    f"    let Some(key) = collection.key_at(0) else {{ return }}\n"
                    f"    let view = key.as_slice()\n"
                    f"    view[0] = 3\n"
                    f"}}\n")
                diagnostics = self.compiler.diagnostics(source)
                self.assertTrue(any(d["line"] == 7 and d["code"] == "E0203"
                                    and "read-only slice" in d["message"]
                                    for d in diagnostics), diagnostics)


    def test_rehash_invalidates_a_borrowed_key(self):
        source = self.compiler.source("key_loan.kova", """\
import std.collections.{HashMap}
fn main() {
    let mut map = HashMap[i64, i64].new()
    let _ = map.insert(1, 2)
    let Some(key) = map.key_at(0) else { return }
    let view = key.as_slice()
    map.reset()
    println(view[0])
}
""")
        diagnostics = self.compiler.diagnostics(source)
        self.assertTrue(any(d["code"] == "E0712" and "borrowed" in d["message"]
                            for d in diagnostics), diagnostics)

    def test_eq_hash_does_not_grant_copy(self):
        for access in ("let _ = map.get_index(0)", "let _ = map.keys()",
                       "let _ = map.iter_get(0)", "for entry in map { println(entry.value) }"):
            with self.subTest(access=access):
                source = self.compiler.source("owner_copy.kova", """\
import std.cmp.{Eq, PartialEq}
import std.collections.{HashMap}
import std.hash.{Hash, Hasher}
@unique
struct Owner { id: i64 }
impl PartialEq for Owner {
    @no_suspend
    fn eq(self, other: Owner) -> bool { return self.id == other.id }
}
impl Eq for Owner {}
impl Hash for Owner {
    fn hash_into[H: Hasher](self, mut state: H) -> void { state.write_u64(self.id as u64) }
}
fn main() {
    let mut map = HashMap[Owner, i64].new()
    let _ = map.insert(Owner { id: 1 }, 2)
    """ + access + """
}
""")
                diagnostics = self.compiler.diagnostics(source)
                self.assertTrue(any(d["line"] == 17 and "Copy" in d["message"]
                                    and "Owner" in d["message"] for d in diagnostics), diagnostics)

    def test_decimal_lookup_links_and_runs(self):
        self.enterContext(patch.dict(os.environ, {"KOVA_NO_CACHE": "1"}))
        self.compiler.run("run", ROOT / "tests/collections/kov2058_decimal_lookup.kova")


if __name__ == "__main__":
    unittest.main()
