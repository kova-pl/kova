"""Regression coverage for snapshot scopes and with operand evaluation."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BINARY = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class SnapshotAndWithTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="kova-snapshot-order-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def source(self, text):
        path = self.directory / "main.kova"
        path.write_text(text, encoding="utf-8")
        return path

    def invoke(self, *args):
        return subprocess.run([str(BINARY), *map(str, args)], cwd=self.directory,
                              text=True, capture_output=True, timeout=180)

    def ok(self, *args):
        result = self.invoke(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_island_root_does_not_capture_later_scope(self):
        source = self.source('''package snapshot_order
extern "C" fn keel_island_get_root(handle: i64) -> i64
fn main() {
    let _root = unsafe { keel_island_get_root(0) }
    with (budget: 42) { let _value = context.budget }
}
''')
        snapshot = json.loads(self.ok("check", source, "--emit-sema-json").stdout)
        graph = snapshot["mgr_graph"]
        scope = next(n for n in graph["nodes"] if n["function"] == "snapshot_order.main"
                     and n["kind"] == "scope" and n["name"] == "budget")
        parents = [e["from"] for e in graph["edges"] if e["to"] == scope["id"]
                   and e["kind"] == "contains"]
        self.assertEqual(parents, ["fn:snapshot_order.main"])

    def test_nested_mem_none_and_allocation_sites(self):
        source = self.source('''package snapshot_order
import std.mem.{ByteSize, ArenaMgr}
extern "C" fn keel_str_concat(a: String, b: String) -> String
fn allocations(arena: ArenaMgr) {
    with (mem: arena) {
        let _slice: []mut i64 = [1, 2]
        let _text = unsafe { keel_str_concat("a", "b") }
        let _value = { let _inner: []mut i64 = [3, 4]; 42 }
    }
}
fn evacuate(arena: ArenaMgr) -> String {
    return with (mem: arena) { arena.evacuate(unsafe { keel_str_concat("a", "b") }) }
}
fn main() {}
''')
        snapshot = json.loads(self.ok("check", source, "--emit-sema-json").stdout)
        facts = next(f for f in snapshot["inferred_effects"]
                     if f["function"] == "snapshot_order.allocations")
        sites = facts["allocations"]
        slices = [s for s in sites if s["kind"] == "slice"]
        self.assertEqual(len(slices), 2, sites)
        self.assertTrue(all(s["managed"] for s in slices), sites)
        self.assertTrue(any(s["kind"] == "keel_str_concat" for s in sites), sites)
        evacuation = next(f for f in snapshot["inferred_effects"]
                          if f["function"] == "snapshot_order.evacuate")
        self.assertTrue(evacuation["may_evacuate"], evacuation)
        self.assertTrue(any(s["kind"] == "keel_str_concat" and s["managed"]
                            for s in evacuation["allocations"]), evacuation)

    def test_empty_slice_has_no_allocation_effect(self):
        source = self.source('''package snapshot_order
fn empty() { let _values: []mut i64 = [] }
fn nonempty() { let _values: []mut i64 = [1] }
fn main() {}
''')
        snapshot = json.loads(self.ok("check", source, "--emit-sema-json").stdout)
        effects = {f["function"]: f for f in snapshot["inferred_effects"]}
        empty = effects["snapshot_order.empty"]
        nonempty = effects["snapshot_order.nonempty"]
        self.assertFalse(empty["may_allocate"], empty)
        self.assertEqual(empty["allocations"], [])
        self.assertTrue(nonempty["may_allocate"], nonempty)
        self.assertEqual([s["kind"] for s in nonempty["allocations"]], ["slice"])

    def test_with_operands_checked_and_emitted_before_memory_binding(self):
        source = self.source('''package snapshot_order
import std.mem.{ByteSize, ArenaMgr}
import std.collections.{Vec}
import std.err.{AnyError}
fn join(a: String, b: String) -> String { return a + b }
fn main() {
    let arena = ArenaMgr.create(ByteSize.b(4096))
    defer arena.destroy()
    let before = arena.used()
    with (mem: arena, budget: {
        let errors = Vec[AnyError].new()
        let text = join("abcdefghijklmnopqrst", "uvwxyz")
        assert(text.len() == 26)
        42
    }) {
        assert_eq(arena.used(), before)
        let _value = context.budget
    }
}
''')
        self.ok("check", source)
        kir = self.directory / "out.kir"
        self.ok("build", source, "-o", self.directory / "app", f"--emit-cbpir={kir}")
        text = kir.read_text(encoding="utf-8")
        main = re.search(r"(?m)^FN main\b[^\n]*\n(.*?)^ENDFN\s*$", text, re.DOTALL)
        self.assertIsNotNone(main, "main function missing from emitted KIR")
        body = main.group(1)
        constructor = re.search(r"\(call \$impl\.Vec\.new\$[^\s()]+", body)
        binding = re.search(r"\(with_expr\s+\S+\s+\(mem\s+\(", body)
        self.assertIsNotNone(constructor, body)
        self.assertIsNotNone(binding, body)
        self.assertLess(constructor.start(), binding.start(), body)
        self.assertLess(body.index("(call join "), binding.start(), body)
        result = subprocess.run([str(self.directory / "app")], cwd=self.directory,
                                text=True, capture_output=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        source = self.source('''package snapshot_order
import std.mem.{ByteSize, ArenaMgr}
import std.collections.{Vec}
import std.err.{AnyError}
fn main() {
    let arena = ArenaMgr.create(ByteSize.b(4096))
    with (mem: arena, budget: 42) { let errors = Vec[AnyError].new() }
}
''')
        result = self.invoke("check", "--format=json", source)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("E0907", [d["code"] for d in json.loads(result.stdout)["targets"][0]["diagnostics"]])

    def test_nested_blocks_and_explicit_manager_switches_at_runtime(self):
        source = self.source('''package snapshot_order
import std.mem.{ByteSize, ArenaMgr}
fn join(a: String, b: String) -> String { return a + b }
fn main() {
    let outer = ArenaMgr.create(ByteSize.b(65536))
    defer outer.destroy()
    let inner = ArenaMgr.create(ByteSize.b(65536))
    defer inner.destroy()
    with (mem: outer) {
        let before = outer.used()
        let value = { let slice: []mut i64 = [1, 2]; slice[0] }
        assert_eq(value, 1)
        assert(outer.used() > before)
        let outer_before = outer.used()
        let inner_before = inner.used()
        let copied = with (mem: inner) {
            let none_before = inner.used()
            let value = { let slice: []mut i64 = [3, 4]; slice[0] }
            assert_eq(value, 3)
            assert(inner.used() > none_before)
            inner.evacuate(join("abcdefghijklmnopqrst", "uvwxyz"))
        }
        assert(inner.used() > inner_before)
        assert(outer.used() > outer_before)
        assert(copied == "abcdefghijklmnopqrstuvwxyz")
        let empty_before = outer.used()
        let empty: []mut i64 = []
        assert_eq(empty.len(), 0)
        assert_eq(outer.used(), empty_before)
        let nonempty: []mut i64 = [7]
        assert_eq(nonempty[0], 7)
        assert(outer.used() > empty_before)
    }
}
''')
        app = self.directory / "app"
        self.ok("build", source, "-o", app)
        result = subprocess.run([str(app)], cwd=self.directory, text=True,
                                capture_output=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
