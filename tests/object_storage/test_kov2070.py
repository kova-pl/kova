"""KOV-2070 aggregate construction, ownership transfer and emitted IR."""
import os
from pathlib import Path
import platform
import re
import struct
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(sys.argv.pop(1) if len(sys.argv) > 1 and not sys.argv[1].startswith("-")
            else os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()

VALUES = """package app
struct Marker {}
struct Pair { left: i64, right: i64 }
struct Data { marker: Marker, maybe: Option[i64], number: i64 }
const FIXED: Pair = Pair { left: 0, right: 42 }
pub fn runtime_pair(x: i64) -> Pair { return Pair { left: x, right: 42 } }
fn main() {
    let p = runtime_pair(FIXED.left)
    let d = Data { marker: Marker {}, maybe: None, number: 0 }
    print_i64(p.left)
    print_i64(p.right)
    print_i64(FIXED.right)
    print_i64(d.maybe ?? 17)
    print_i64(d.number)
}
"""

UPDATE = """package app
struct Pair { a: i64, b: i64 }
fn base() -> Pair { print_i64(1) return Pair { a: 11, b: 12 } }
fn change() -> i64 { print_i64(2) return 22 }
fn main() {
    let result = Pair { b: change(), ..base() }
    print_i64(result.a)
    print_i64(result.b)
}
"""

FAILURE = """package app
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) { print_i64(-self.id) } }
@unique
struct Whole { a: Item, b: Item, c: Item }
impl Drop for Whole { fn drop(move self) { print_i64(999) } }
fn item(id: i64) -> Item { print_i64(id) return Item { id: id } }
fn fail() -> Result[Item, i64] { print_i64(3) return Err(7) }
fn construct() -> Result[Whole, i64] {
    let a = item(1)
    let w = Whole { a: move a, b: item(2), c: fail()? }
    return Ok(move w)
}
fn main() {
    match construct() {
        Ok(_w) => { print_i64(888) },
        Err(n) => { print_i64(n) },
    }
}
"""

VOID_ARRAY = """package app
fn effect(n: i64) { print_i64(n) }
fn main() {
    let xs: [3]void = [effect(1), void, effect(2)]
    print_i64(xs.len())
    let ys: [2]void = [effect(4); 2]
    print_i64(ys.len())
}
"""

ENUM_FAILURE = """package app
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) { print_i64(-self.id) } }
enum Message { Data(Item, i64), Empty }
fn item() -> Item { print_i64(1) return Item { id: 1 } }
fn fail() -> Result[i64, i64] { print_i64(2) return Err(7) }
fn construct() -> Result[Message, i64] {
    let m = Message.Data(item(), fail()?)
    return Ok(move m)
}
fn main() {
    match construct() {
        Ok(_) => { print_i64(888) },
        Err(n) => { print_i64(n) },
    }
}
"""

UPDATE_FAILURE = """package app
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) { print_i64(-self.id) } }
struct Group { a: Item, b: Item, c: i64 }
fn base() -> Group {
    print_i64(10)
    return Group { a: Item { id: 1 }, b: Item { id: 2 }, c: 0 }
}
fn fail() -> Result[i64, i64] { print_i64(3) return Err(7) }
fn construct() -> Result[Group, i64] {
    let g = Group { c: fail()?, ..base() }
    return Ok(g)
}
fn main() {
    match construct() {
        Ok(_g) => { print_i64(888) },
        Err(n) => { print_i64(n) },
    }
}
"""


def section(blob, index):
    _, size, offset, count = struct.unpack_from("<IIQQ", blob, 64 + index * 24)
    return [blob[p:p + size] for p in range(offset, offset + count * size, size)]


class AggregateConstruction(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kov2070-")
        self.addCleanup(tmp.cleanup)
        self.src = Path(tmp.name) / "main.kova"

    def invoke(self, source, command, *args, success=True):
        self.src.write_text(source, encoding="utf-8", newline="\n")
        result = subprocess.run(
            [KOVA, command, self.src, *args], cwd=self.src.parent, text=True,
            capture_output=True, timeout=240,
            env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
                     KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std")),
        )
        self.assertEqual(result.returncode == 0, success, (result.stdout + result.stderr)[-3000:])
        return result.stdout if success else result.stdout + result.stderr

    def test_runtime(self):
        for name, source, trace in [
            ("const_and_runtime", VALUES, [0, 42, 42, 17, 0]),
            ("update", UPDATE, [1, 2, 11, 22]),
            ("rollback", FAILURE, [1, 2, 3, -2, -1, 7]),
            ("enum_rollback", ENUM_FAILURE, [1, 2, -1, 7]),
            ("update_rollback", UPDATE_FAILURE, [10, 3, -2, -1, 7]),
        ]:
            for mode in ("-O0", "--release"):
                with self.subTest(case=name, mode=mode):
                    output = self.invoke(source, "run", mode)
                    self.assertEqual(output.split(), list(map(str, trace)))

    def test_void_array(self):
        modes = [("--backend=llvm", "-O0"), ("--backend=llvm", "--release")]
        if sys.platform == "darwin" and platform.machine() == "arm64":
            modes.append(("--backend=direct-strict",))
        for mode in modes:
            with self.subTest(mode=mode):
                self.assertEqual(self.invoke(VOID_ARRAY, "run", *mode).split(), ["1", "2", "3", "4", "2"])

    def test_builder_storage(self):
        src = """package app
struct Pair { a: i64, b: i64 = 42 }
fn build(ok: bool) -> Pair {
    let mut b = meta.builder[Pair]()
    comptime for (i, f) in meta.fields(comptime Pair) {
        comptime if i == 0 { b.set(f, 11) }
    }
    return b.finish()
}
fn main() {
    let p = build(true)
    print_i64(p.a)
    print_i64(p.b)
}
"""
        self.assertEqual(self.invoke(src, "run", "-O0").split(), ["11", "42"])
        path = self.src.with_suffix(".cbpir")
        self.invoke(src, "check", "--emit-cbpir", path)
        insts = [struct.unpack("<HH7I", row) for row in section(path.read_bytes(), 9)]
        self.assertTrue(any(i[0] == 23 for i in insts))  # ALLOCA
        self.assertFalse(any(i[0] == 15 and i[1] & 0x0800 for i in insts))
        conditional = src.replace("b.set(f, 11)", "if ok { b.set(f, 11) }")
        self.assertIn("missing builder value", self.invoke(conditional, "check", success=False))

    def test_array_element_width(self):
        src = """package app
pub fn narrow(x: i8) -> [1]i8 { return [x] }
fn main() {}
"""
        ir = self.invoke(src, "check", "-O0", "--emit-llvm")
        self.assertIn("store i8 ", ir)
        self.invoke(src.replace("x: i8", "x: i64"), "check", success=False)

    def test_missing_field(self):
        for binding in ("const BAD: Bad =", "fn main() { let bad ="):
            with self.subTest(binding=binding):
                src = "package app\nstruct Bad { x: Option[i64] }\n" + binding + " Bad {}"
                if binding.startswith("fn"):
                    src += " }"
                self.assertIn("missing field x", self.invoke(src, "check", success=False))

    def test_ir(self):
        ir = self.invoke(VALUES, "check", "-O0", "--emit-llvm")
        body = re.search(r"^define [^\n]*runtime_pair[^\n]*\n(.*?)^}", ir, re.M | re.S)
        self.assertIsNotNone(body)
        self.assertNotRegex(body[1], r"\b(poison|undef|zeroinitializer)\b|llvm\.memset")
        self.assertIn("i64 42", body[1])
        path = self.src.with_suffix(".cbpir")
        self.invoke(FAILURE, "check", "--emit-cbpir", path)
        blob = path.read_bytes()
        extra = section(blob, 10)
        insts = [struct.unpack("<HH7I", row) for row in section(blob, 9)]
        # CBPIR v1 AGGREGATE, DEFER and guarded BRANCH.
        aggregates = [ins for ins in insts if ins[0] == 15]
        self.assertTrue(aggregates)
        for _, flags, _, _, start, length, *_ in aggregates:
            self.assertFalse(flags & 0x0800)
            operands = extra[start:start + length]
            self.assertEqual(len(operands), length)
            self.assertNotIn(b"\xff" * 4, operands)
        self.assertGreaterEqual(sum(i[0] == 64 for i in insts), 2)
        self.assertGreaterEqual(sum(i[0] == 19 and bool(i[1] & 0x4000) for i in insts), 2)
        self.assertIn(b"$df_agg_", blob)


if __name__ == "__main__":
    unittest.main()
