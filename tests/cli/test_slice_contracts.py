"""Exercise the W-07 public contracts against the bundled standard library."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_diag_agent_format import Compiler
else:
    from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]


class SliceContractTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(TemporaryDirectory(prefix="kova-slices-"))
        binary = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
        self.kova = Compiler(binary, Path(work))

    def test_slice_transfers(self):
        self.kova.run("run", ROOT / "tests/conformance/slice_io.kova")

    def test_borrowed_lookup(self):
        self.kova.run("run", ROOT / "tests/conformance/borrowed_keys.kova")

    def test_borrowed_aggregate_does_not_extend_string_lifetime(self):
        for module, kind in (("io", "MemoryReader"), ("iter.generic", "SliceIter[u8]")):
            with self.subTest(kind=kind):
                source = self.kova.source("escape.kova", f"""
import std.{module}.{{{kind.split('[')[0]}}}
fn leak() -> {kind} {{
    let text = "abc"
    return {kind}.new(text.as_bytes())
}}
""")
                self.assertEqual([d["code"] for d in self.kova.diagnostics(source)], ["E0712"])

    def test_missing_key_effects(self):
        source = self.kova.source("effects.kova", """
import std.cmp.{Eq, Ord, Ordering, PartialEq, PartialOrd}
import std.collections.{StableEqKey, StableHashKey}
struct Missing { id: i64 }
impl StableHashKey for Missing {
    fn stable_hash(self) -> i64 { return self.id }
}

impl StableEqKey for Missing {
    fn stable_equal(self, other: Missing) -> bool { return self.id == other.id }
}
impl PartialEq for Missing {
    @no_suspend
    pub fn eq(self, other: Missing) -> bool { return self.id == other.id }
}
impl Eq for Missing {}
impl PartialOrd for Missing {
    @no_suspend
    pub fn partial_cmp(self, other: Missing) -> Option[Ordering] { return Some(Ordering.Equal) }
}
impl Ord for Missing {
    pub fn cmp(self, other: Missing) -> Ordering { return Ordering.Equal }
}
""")
        diagnostics = self.kova.diagnostics(source)
        self.assertEqual([d["code"] for d in diagnostics], ["E0724"] * 7)
        expected = {
            "stable_hash": ("no_suspend", "no_alloc", "pure"),
            "stable_equal": ("no_suspend", "no_alloc", "pure"),
            "cmp": ("no_suspend",),
        }
        for method, effects in expected.items():
            for effect in effects:
                self.assertTrue(any(f"`{method}`" in d["message"]
                                    and f"@{effect}" in d["message"] for d in diagnostics), diagnostics)
