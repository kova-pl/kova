"""End-to-end metadata checks. Run with the path to the kova compiler."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


COMPILER = Path(sys.argv.pop(1)).resolve()
ROOT = Path(__file__).resolve().parents[2]

SOURCE = """\
package upstream

pub struct Value {
    pub number: i64,
    private_storage: STORAGE,
}

pub fn entry(value: Value) -> i64 {
    return helper(value.number)
}

pub fn generic[T](value: T) -> T {
    let _number = helper(1)
    return value
}

fn helper(number: i64) -> i64 {
    return number + INCREMENT
}
"""


class Fingerprints(unittest.TestCase):
    def emit(self, storage="i64", increment="1", source_text=SOURCE, dependencies=None):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, "api.kova")
            source.write_text(source_text.replace("STORAGE", storage).replace("INCREMENT", increment))
            for name, contents in (dependencies or {}).items():
                Path(directory, name).write_text(contents.replace("STORAGE", storage))
            result = subprocess.run(
                [COMPILER, "check", source, "--emit-bmeta"],
                env={**os.environ, "KEEL_SOURCE_ROOT": str(ROOT), "KEEL_FRONTEND_CACHE": "0"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)["summary"]

    def test_c_abi_rejects_implicit_layout_and_buffer_conversions(self):
        cases = [
            ('struct S { n: i32 }\nextern "C" fn take(v: S)', "@repr(.c)"),
            ('@repr(.transparent)\nstruct S { n: i32 }\nextern "C" fn take(v: S)', "@repr(.c)"),
            ('@repr(.c)\nstruct S { text: String }', "E0225"),
            ('@repr(.c)\nstruct S { text: String }\nextern "C" fn take(v: *const S)', "E0226"),
            ('@repr(.c)\nstruct S { text: String }\nextern "C" fn take(v: S)', "E0226"),
            ('extern "C" fn take(v: []u8)', ".as_ptr() and .len()"),
            ('extern "C" fn take(p: *const u8, n: i64)\n'
             'fn bad(v: []u8) { unsafe { take(v, v.len()) } }', ".as_ptr() and .len()"),
            ('@export\nfn bad(mut v: i64) { v += 1 }', "E0817"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, "invalid.kova")
            for program, diagnostic in cases:
                with self.subTest(program=program):
                    source.write_text(program + "\n")
                    result = subprocess.run([COMPILER, "check", source], timeout=240,
                                            capture_output=True, text=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(diagnostic, result.stderr)

    def test_c_layout_and_slice_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            c = Path(directory, "probe.c")
            obj = c.with_suffix(".obj" if os.name == "nt" else ".o")
            c.write_text("""#include <stdint.h>
#include <stddef.h>
typedef struct { uint8_t tag; int32_t n; uint16_t tail; } Packet;
_Static_assert(sizeof(Packet) == 12 && _Alignof(Packet) == 4, "Packet ABI");
_Static_assert(offsetof(Packet, n) == 4 && offsetof(Packet, tail) == 8, "padding");
Packet exchange_packet(Packet p) {
    p.n += p.tag + p.tail;
    return p;
}
int64_t inspect_bytes(const uint8_t *p, int64_t n) {
    if (n == 0) return 0;
    return n == 3 && p[0] == 7 && p[1] == 0 && p[2] == 9;
}
""")
            command = (["cl", "/nologo", "/std:c11", "/Zl", "/c", c, f"/Fo{obj}"] if os.name == "nt"
                       else ["cc", "-std=c11", "-c", c, "-o", obj])
            subprocess.run(command, cwd=directory, check=True, timeout=240)
            source = c.with_suffix(".kova")
            source.write_text("""@repr(.c)
struct Packet { tag: u8, n: i32, tail: u16 }
extern "C" fn exchange_packet(p: Packet) -> Packet
extern "C" fn inspect_bytes(p: *const u8, n: i64) -> i64
fn inspect(v: []u8) -> i64 {
    unsafe { inspect_bytes(v.as_ptr(), v.len()) }
}
fn main() -> i64 {
    assert_eq(builtin.size_of[Packet](), 12)
    let p = Packet { tag: 3, n: 30, tail: 9 }
    let q = unsafe { exchange_packet(p) }
    assert(q.tag == 3 && q.n == 42 && q.tail == 9)
    let data: [3]u8 = [7, 0, 9]
    assert_eq(inspect(data[..]), 1)
    let empty: []u8 = []
    assert_eq(inspect(empty), 0)
    return 0
}
""")
            for opt, units in (("-O0", "1"), ("-O3", "2")):
                with self.subTest(opt=opt, units=units):
                    result = subprocess.run([COMPILER, "run", source, opt, f"--link-lib={obj}"],
                                            env={**os.environ, "KEEL_CGU_COUNT": units, "KEEL_CGU_JOBS": "2",
                                                 "KEEL_FRONTEND_CACHE": "0", "KEEL_NOOP_FASTPATH": "0"},
                                            capture_output=True, text=True, timeout=240)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_mut_field_and_reference_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, "alias.kova")
            for params, args in (("mut n: i64, r: ref mut Row", "mut r.x, r"),
                                 ("r: ref mut Row, mut n: i64", "r, mut r.x")):
                for opt in (0, 2):
                    with self.subTest(args=args, opt=opt):
                        source.write_text(f"""package sample
struct Row {{ x: i64 }}
fn update({params}) -> i64 {{ n += 1; return r.x }}
fn probe(mut r: ref mut Row) -> i64 {{ return update({args}) }}
""")
                        cmd = [COMPILER, "build", source, "--emit-obj", f"--opt={opt}",
                               "-o", source.with_suffix(".o")]
                        bad = subprocess.run(cmd, timeout=240, capture_output=True, text=True)
                        self.assertNotEqual(bad.returncode, 0)
                        self.assertIn("E0943", bad.stderr)
                        if opt == 0:
                            source.write_text(source.read_text().replace("return update", "let mut x: i64 = 0; return update")
                                              .replace("mut r.x", "mut x"))
                            good = subprocess.run([*cmd, "--emit-llvm"], timeout=240, capture_output=True, text=True)
                            self.assertEqual(good.returncode, 0, good.stderr)
                            header = next(line for line in good.stdout.splitlines()
                                          if line.startswith("define ") and "update.$mut" in line)
                            self.assertNotIn("noalias", header)

    def test_mut_entry_borrows_one_pointer_per_place(self):
        program = """package sample
pub fn add(mut left: i64, mut right: i64, delta: i64) {
    left += delta
    right += left
}
fn main() -> i64 {
    let mut a: i64 = 1
    let mut b: i64 = 2
    add(mut a, mut b, 3)
    assert_eq(a, 4)
    assert_eq(b, 6)
    return 0
}
"""
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, "api.kova")
            kir = source.with_suffix(".kir")
            output = Path(directory, "sample.exe")
            source.write_text(program)
            result = subprocess.run([COMPILER, "build", source, "--emit-cbpir", kir, "--emit-llvm",
                                     "--opt=0", "-o", output], timeout=240, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("FN add.$mut void $scoped_mut.left:ptr_mut:i64 $scoped_mut.right:ptr_mut:i64 delta:i64\n",
                          kir.read_text())
            self.assertNotIn("$mut.output", kir.read_text())
            header = next(line for line in result.stdout.splitlines()
                          if line.startswith("define ") and "add.$mut" in line)
            self.assertEqual(header.count("noalias"), 2)
            self.assertEqual(header.count("nonnull"), 2)
            subprocess.run([output], timeout=240, check=True)
            source.write_text(program.replace("add(mut a, mut b", "add(mut a, mut a"))
            bad = subprocess.run([COMPILER, "check", source], timeout=240, capture_output=True, text=True)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("E0909", bad.stderr)

    def test_v3_type_and_signature_records(self):
        summary = self.emit(source_text="""package upstream
@repr(.c, align: 16)
pub struct Packet { pub tag: u8, reserved: i64 }
@unique
pub struct Token { pub value: i64 }
pub fn update(mut n: i64) { n += 1 }
pub fn window(data: []u8) -> []u8 { return [] }
""")
        self.assertEqual(summary["bmeta_layers"]["abi"], "l3_abi_v3")
        types = {row["name"]: row for row in summary["structs"]}
        packet = types["Packet"]
        self.assertEqual((packet["stability"], packet["align"], packet["drop_glue"]), ("c", 16, "none"))
        self.assertEqual([field["type"] for field in packet["layout"]], ["u8", "i64"])
        self.assertEqual(types["Token"]["drop_glue"], "drop_in_place")
        functions = {row["name"]: row for row in summary["fns"]}
        self.assertEqual(functions["update"]["param_abi"], ["noalias nonnull ptr"])
        self.assertEqual(functions["update"]["return_borrow_mask"], 0)
        self.assertEqual(functions["window"]["return_borrow_mask"], 1)

    def test_impl_visibility(self):
        source = """package upstream
pub trait Label { fn label(self) -> i64 }
struct Local { pub n: i64 }
impl Label for Local { fn label(self) -> i64 { return INCREMENT } }
"""
        before = self.emit(source_text=source)
        after = self.emit(source_text=source, increment="2")
        self.assertEqual(before["impls"], [])
        old, new = before["bmeta_layers"], after["bmeta_layers"]
        self.assertNotEqual(old["l2_private_impl_summary"], new["l2_private_impl_summary"])
        for key in ("l1_public_contract", "l3_entry_abi"):
            self.assertEqual(old[key], new[key])
        public = self.emit(source_text=source.replace("struct Local", "pub struct Local"))
        self.assertIn("siv_trait_coherence_v1", public["required_extensions"])
        [record] = public["impls"]
        for field in ("trait_pkg", "type_pkg", "impl_pkg"):
            self.assertEqual(record[field], "upstream")
        self.assertEqual(record["canonical_key"], ["$pkg.8_upstream5_Label", ["$pkg.8_upstream5_Local", []]])
        self.assertRegex(record["canonical_key_hash"], r"^[0-9a-f]{16}$")

    def test_private_helper_changes_only_l2(self):
        before = self.emit()
        after = self.emit(increment="2")
        old = before["bmeta_layers"]
        new = after["bmeta_layers"]
        self.assertEqual(old["l1_public_contract"], new["l1_public_contract"])
        self.assertNotEqual(old["l2_private_impl_summary"], new["l2_private_impl_summary"])
        self.assertEqual(old["l3_entry_abi"], new["l3_entry_abi"])
        for summary in (before, after):
            entry = next(fn for fn in summary["fns"] if fn["name"] == "entry")
            self.assertEqual(entry["l3_entry_abi"], "resumable_l1_anchored")

    def test_private_value_layout_changes_l3(self):
        old = self.emit()["bmeta_layers"]
        new = self.emit(storage="u8")["bmeta_layers"]
        self.assertEqual(old["l1_public_contract"], new["l1_public_contract"])
        self.assertNotEqual(old["l3_entry_abi"], new["l3_entry_abi"])

    def test_public_field_moving_between_identical_slots_changes_l3(self):
        public = "    pub number: i64,\n"
        private = "    private_storage: STORAGE,\n"
        source = SOURCE.replace(public + private, private + public)
        before = self.emit()
        after = self.emit(source_text=source)
        self.assertEqual(before["structs"][0]["layout_fingerprint"], after["structs"][0]["layout_fingerprint"])
        old = before["bmeta_layers"]
        new = after["bmeta_layers"]
        self.assertEqual(old["l1_public_contract"], new["l1_public_contract"])
        self.assertNotEqual(old["l3_entry_abi"], new["l3_entry_abi"])

    def test_private_field_reordering_keeps_l1(self):
        first = "    private_storage: STORAGE,\n"
        second = "    other: u8,\n"
        old = self.emit(source_text=SOURCE.replace(first, first + second))["bmeta_layers"]
        new = self.emit(source_text=SOURCE.replace(first, second + first))["bmeta_layers"]
        self.assertEqual(old["l1_public_contract"], new["l1_public_contract"])
        self.assertNotEqual(old["l3_entry_abi"], new["l3_entry_abi"])

    def test_embedded_private_value_layout_changes_l3(self):
        source = SOURCE.replace("private_storage: STORAGE", "private_storage: [2]Payload")
        source += "\nstruct Payload { count: STORAGE }\n"
        old = self.emit(source_text=source)["bmeta_layers"]
        new = self.emit(storage="u8", source_text=source)["bmeta_layers"]
        self.assertEqual(old["l1_public_contract"], new["l1_public_contract"])
        self.assertEqual(old["l2_private_impl_summary"], new["l2_private_impl_summary"])
        self.assertNotEqual(old["l3_entry_abi"], new["l3_entry_abi"])

    def test_non_embedded_private_value_layout_keeps_l3(self):
        source = SOURCE.replace("private_storage: STORAGE", "private_storage: *const Payload")
        source += "\nstruct Payload { count: STORAGE }\n"
        old = self.emit(source_text=source)["bmeta_layers"]
        new = self.emit(storage="u8", source_text=source)["bmeta_layers"]
        self.assertEqual(old, new)

    def test_imported_payload_layout_changes_l3_for_by_value_exports(self):
        dependencies = {"payload.kova": """\
package payload
pub struct Payload { storage: STORAGE }
pub enum Envelope { Item(Payload) }
"""}
        header = "package upstream\nimport payload.{Payload, Envelope}\n"
        exports = {
            "enum payload": "pub enum Event { Empty, Item(Payload) }",
            "function parameter": "pub fn accept(_item: Option[Envelope]) {}",
            "function result": "pub fn make() -> Option[Payload] { return None }",
        }
        for kind, declaration in exports.items():
            with self.subTest(kind=kind):
                source = header + declaration + "\n"
                old = self.emit(storage="u8", source_text=source, dependencies=dependencies)["bmeta_layers"]
                new = self.emit(storage="i64", source_text=source, dependencies=dependencies)["bmeta_layers"]
                self.assertEqual(old["l1_public_contract"], new["l1_public_contract"])
                self.assertNotEqual(old["l3_entry_abi"], new["l3_entry_abi"])

    def test_imported_payload_behind_pointer_keeps_l3(self):
        source = """\
package upstream
import payload.{Payload}
pub enum Event { Item(*const Payload) }
pub fn accept(_item: *const Payload) {}
"""
        dependencies = {"payload.kova": "package payload\npub struct Payload { storage: STORAGE }\n"}
        old = self.emit(storage="u8", source_text=source, dependencies=dependencies)["bmeta_layers"]
        new = self.emit(storage="i64", source_text=source, dependencies=dependencies)["bmeta_layers"]
        self.assertEqual(old, new)

    def test_private_helper_outside_shared_bodies_keeps_metadata(self):
        source = SOURCE.replace("    let _number = helper(1)\n", "")
        self.assertEqual(self.emit(source_text=source), self.emit(increment="2", source_text=source))

    def test_same_named_methods_on_different_receivers_change_l2_when_swapped(self):
        source = """\
package upstream
struct A { number: i64 }
struct B { number: i64 }

impl A {
    fn helper(self) -> i64 { return self.number + A_INCREMENT }
}
impl B {
    fn helper(self) -> i64 { return self.number + B_INCREMENT }
}

pub fn generic[T](value: T) -> T {
    let a = A { number: 0 }
    let b = B { number: 0 }
    let _sum = a.helper() + b.helper()
    return value
}
"""
        old = self.emit(source_text=source.replace("A_INCREMENT", "1").replace("B_INCREMENT", "2"))["bmeta_layers"]
        new = self.emit(source_text=source.replace("A_INCREMENT", "2").replace("B_INCREMENT", "1"))["bmeta_layers"]
        self.assertEqual(old["l1_public_contract"], new["l1_public_contract"])
        self.assertNotEqual(old["l2_private_impl_summary"], new["l2_private_impl_summary"])
        self.assertEqual(old["l3_entry_abi"], new["l3_entry_abi"])

    def cached_layers(self, source_text):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory, "project")
            (project / "src").mkdir(parents=True)
            (project / "mod.kova").write_text('Mod {name: "upstream", version: "0.1.0", paths: ["src"]}\n')
            (project / "src" / "main.kova").write_text(source_text + "\nfn main() -> i64 { return generic(0) }\n")
            cache = Path(directory, "cache")
            result = subprocess.run(
                [COMPILER, "build", project, "--emit-obj", "-o", Path(directory, "main.o")],
                env={**os.environ, "KEEL_SOURCE_ROOT": str(ROOT), "KEEL_FRONTEND_CACHE": "1",
                     "KEEL_NO_CACHE": "0", "KEEL_CACHE_DIR": str(cache)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            entries = list((cache / "frontend-v1" / "entries").glob("*/*.json"))
            self.assertEqual(len(entries), 1, result.stderr)
            record = entries[0].read_bytes()
            manifest = json.loads(record.split(b"\n", 1)[1] if record.startswith(b"keel.cache.v2\t") else record)
            digest = next(pkg["bmeta"] for pkg in manifest["packages"] if pkg["name"] == "upstream")
            blob = (cache / "cas" / digest[:2] / digest).read_bytes()
            self.assertEqual(blob[:4], b"KBM3")
            # The JSON payload precedes the 32-byte checksum in KBM3.
            size = int.from_bytes(blob[16:20], "little")
            return json.loads(blob[-32 - size:-32])["summary"]["bmeta_layers"]

    def test_package_cache_l2_tracks_shared_generic_body(self):
        before = SOURCE.replace("helper(1)", "1").replace("STORAGE", "i64").replace("INCREMENT", "1")
        shared_edit = before.replace("let _number = 1", "let _number = 2")
        private_edit = before.replace("return number + 1", "return number + 2")
        old = self.cached_layers(before)
        new = self.cached_layers(shared_edit)
        self.assertNotEqual(old["l2_private_impl_summary"], new["l2_private_impl_summary"])
        self.assertEqual(old, self.cached_layers(private_edit))
        for text, layers in ((before, old), (shared_edit, new)):
            self.assertEqual(layers, self.emit(source_text=text)["bmeta_layers"])


if __name__ == "__main__":
    unittest.main()
