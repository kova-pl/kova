"""Exercise the same cross-package view checks as KOV-2100."""

import os
from pathlib import Path
import tempfile
import unittest

if __package__:
    from .test_diag_agent_format import Compiler
else:
    from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
CLIENTS = ROOT / "tests/kov2102"
PRELUDE = (CLIENTS / "owners.kova").read_text(encoding="utf-8").split("fn exercise(")[0]
PROJECTIONS = {
    "HashMap": ("let Some(v) = m.entry_at(0) else { return }", "v.key[0]"),
    "IndexMap": ("let Some(v) = m.entry_at(0) else { return }", "v.key[0]"),
    "HashSet": ("let Some(v) = m.member_at(0) else { return }", "v[0]"),
    "BTreeMap": ("let v = m.key_slot_at(0)", "v[0]"),
    "BTreeSet": ("let v = m.key_slot_at(0)", "v[0]"),
}


class AssociativeIteration(unittest.TestCase):
    def test_runtime(self):
        with tempfile.TemporaryDirectory() as work:
            compiler = Compiler(BIN, Path(work))
            compiler.run("run", CLIENTS / "order.kova")
            compiler.run("run", CLIENTS / "owners.kova", "--sanitize=mem")

    def reject(self, name, key, body, code, reason, value="i64"):
        args = key if name.endswith("Set") else f"{key}, {value}"
        with self.subTest(collection=name, body=body), tempfile.TemporaryDirectory() as work:
            compiler = Compiler(BIN, Path(work))
            source = PRELUDE + f"fn bad(mut m: {name}[{args}]) {{\n{body}\n}}\n"
            path = compiler.source("invalid.kova", source)
            errors = [d for d in compiler.diagnostics(path) if d["severity"] == "error"]
            self.assertTrue(any(d["code"] == code and reason in d["message"]
                                for d in errors), errors)

    def test_key_permissions(self):
        for name, (borrow, key) in PROJECTIONS.items():
            replacement = "None" if name.startswith("BTree") else "1"
            self.reject(name, "i64", f"{borrow}\n{key} = {replacement}",
                        "E0203", "read-only slice")
            self.reject(name, "i64", f"{borrow}\nm.clear()\nlet _ = {key}",
                        "E0712", "borrowed")

    def test_borrowed_pattern_payload(self):
        for name in ("BTreeMap", "BTreeSet"):
            for slot in ("slot", "m.key_slot_at(0)"):
                self.reject(name, "Owner", "let slot = m.key_slot_at(0)\n"
                            f"if let Some(key) = {slot}[0] {{ m.clear(); let _ = key.id }}",
                            "E0712", "borrowed")

    def test_exclusive_values(self):
        for name in ("HashMap", "IndexMap", "BTreeMap"):
            borrow = "let Some(v) = m.value_at_mut(0) else { return }"
            for change in ("m.clear()", "let _ = m.value_at_mut(0)"):
                self.reject(name, "i64", f"{borrow}\n{change}\nv[0] += 1",
                            "E0712", "borrow")

    def test_tree_snapshots_require_copy(self):
        for name in ("BTreeMap", "BTreeSet"):
            for method in ("keys", "rev_keys", "first", "last"):
                self.reject(name, "Owner", f"let _ = m.{method}()", "E0210", "Copy")
            for method in ("range", "range_inclusive"):
                self.reject(name, "Owner", "let slot = m.key_slot_at(0)\nif let Some(k) = slot[0] {\n"
                            f"let _ = m.{method}(k, k) }}", "E0210", "Copy")
        for method in ("entries", "rev_entries", "values"):
            body = f"let _ = m.{method}()"
            self.reject("BTreeMap", "Owner", body, "E0210", "Copy")
            self.reject("BTreeMap", "i64", body, "E0210", "Copy", value="Owner")

    def test_stable_key_requires_equality_evidence(self):
        # Matching method names alone must not satisfy a generic bound.
        for trait in ("Eq", "PartialEq"):
            with self.subTest(trait=trait), tempfile.TemporaryDirectory() as work:
                compiler = Compiler(BIN, Path(work))
                source = """package main
import std.cmp.{Eq, PartialEq}
import std.collections.{StableKey}
struct Unsupported { id: i64 }
impl Unsupported {
    fn stable_equal(self, other: Unsupported) -> bool { return self.id == other.id }
}
fn require[T: BOUND](x: T) -> void {}
fn bad(x: StableKey[Unsupported]) -> void { require[StableKey[Unsupported]](x) }
""".replace("BOUND", trait)
                errors = compiler.diagnostics(compiler.source("unsupported.kova", source))
                self.assertTrue(any(d["code"] == "E0210" and "StableKey" in d["message"]
                                    and f"std.cmp.{trait}" in d["message"] for d in errors), errors)

    def test_no_implicit_snapshot(self):
        for name in PROJECTIONS:
            self.reject(name, "Owner", "let _ = m.iter_get(0)", "E0210", "Copy")
            if name.startswith("BTree"):
                self.reject(name, "Owner", "let _ = m.next()", "E0210", "Copy")
        self.reject("HashMap", "Owner", "let Some(v) = m.entry_at(0) else { return }\n"
                    "let _ = v.key[0].clone()", "E0201", "clone")


if __name__ == "__main__":
    unittest.main()
