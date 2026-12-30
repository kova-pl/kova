"""View loans survive Copy, environment construction and dynamic dispatch."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
HEADER = """import std.collections.{Vec}
struct RowView { bytes: []u8 }
struct Box { cb: fn() -> i64 }
trait Read { fn read(self) -> i64 }
impl Read for Box { fn read(self) -> i64 { return (self.cb)() } }
"""
LOCAL = """let mut src = Vec[u8].new()
src.push(1)
let row = RowView { bytes: src.as_slice() }
"""


class ClosureViews(unittest.TestCase):
    def check(self, source, *expected, library=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root
            if library:
                (root / "mod.kova").write_text('Mod { name: "callbacks", paths: ["src"] }\n', encoding="utf-8")
                folder = root / "src"
                (folder / "adapter").mkdir(parents=True)
                (folder / "adapter/adapter.kova").write_text(library, encoding="utf-8")
            path = folder / "main.kova"
            path.write_text(source + "\nfn main() {}\n", encoding="utf-8")
            result = subprocess.run(
                [BIN, "check", path], cwd=root, capture_output=True, text=True,
                timeout=180, env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT),
                                      KOVA_STD_DIR=str(ROOT / "std")), encoding="utf-8")
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, int(bool(expected)), output)
            for part in expected:
                self.assertIn(part, output)

    def test_return_vec_borrowing_scalar(self):
        self.check(HEADER + """fn bad() -> Vec[fn() -> i64] {
    let x: i64 = 42
    let mut out = Vec[fn() -> i64].new()
    out.push(|| x)
    return out
}""", "E0713", "cannot return closure that borrows `x`")

    def test_owner_generation(self):
        for definition, use in (
            ("let cb = move || row.bytes.len()", "cb()"),
            ("let inner = move || row.bytes.len(); let cb = move || inner()", "cb()"),
            ("let cb: dyn Read = Box { cb: move || row.bytes.len() }", "cb.read()"),
        ):
            with self.subTest(definition=definition):
                self.check(HEADER + "fn bad() {\n" + LOCAL + definition +
                           "\nsrc.push(2)\nprintln(" + use + ")\n}",
                           "E0712", "view from `src`", "captured by `cb`", "used after invalidation")

    def test_cursor_advance(self):
        self.check(HEADER + """struct Cursor { buf: Vec[u8], pos: i64 }
impl Cursor {
    fn current(self) -> RowView { return RowView { bytes: self.buf.as_slice() } }
    fn advance(mut self) { self.pos += 1 }
}
fn bad(mut cursor: Cursor) {
    let row = cursor.current()
    let cb = move || row.bytes.len()
    cursor.advance()
    println(cb())
}""", "E0712", "view from `cursor`", "captured by `cb`", "used after invalidation")

    def test_free_function_writeback(self):
        self.check(HEADER + """fn save(cb: fn() -> i64, mut out: Box) {
    let alias = cb
    out.cb = alias
}
fn bad(row: RowView, mut out: Box) { save(move || row.bytes.len(), mut out) }
""", "E0712", "transfer closure", "from `row`")
        self.check(HEADER + """fn compare(cb: fn() -> i64, mut out: Box) -> bool {
    return cb() == (out.cb)()
}
fn good(row: RowView, mut out: Box) -> bool { return compare(move || row.bytes.len(), mut out) }
""")

    def test_method_writeback(self):
        self.check(HEADER + """struct Writer { id: i64 }
impl Writer {
    fn save(self, cb: fn() -> i64, mut out: Box) { out.cb = cb }
}
fn bad(w: Writer, row: RowView, mut out: Box) {
    w.save(move || row.bytes.len(), mut out)
}""", "E0712", "transfer closure", "from `row`")

    def test_indirect_writeback(self):
        for body, expected in (
            ("out.cb = cb", ("E0712", "transfer closure", "from `row`")),
            ("println(cb())", ()),
        ):
            with self.subTest(body=body):
                self.check(HEADER + "fn use_cb(cb: fn() -> i64, mut out: Box) { " + body + """ }
fn invoke(row: RowView, mut out: Box) {
    let f = use_cb
    f(move || row.bytes.len(), mut out)
}""", *expected)
        self.check(HEADER + """fn bad(f: fn(fn() -> i64, mut Box) -> void, row: RowView, mut out: Box) {
    f(move || row.bytes.len(), mut out)
}""", "E0712", "transfer closure", "from `row`")

    def test_for_writeback(self):
        self.check(HEADER + """fn save(cb: fn() -> i64, mut out: Box) {
    for _ in 0..1 { out.cb = cb }
}
fn bad(row: RowView, mut out: Box) { save(move || row.bytes.len(), mut out) }
""", "E0712", "transfer closure", "from `row`")

    def test_loop_carried_callback_writeback(self):
        self.check(HEADER + """fn other_cb() -> i64 { return 0 }
fn save(cb: fn() -> i64, mut out: Box) {
    let mut saved: fn() -> i64 = other_cb
    for _ in 0..2 {
        out.cb = saved
        saved = cb
    }
}
fn bad(row: RowView, mut out: Box) { save(move || row.bytes.len(), mut out) }
""", "E0712", "transfer closure", "from `row`")

    def test_deep_copy_capture(self):
        wrappers = HEADER + """struct A { row: RowView }
struct B { a: A }
struct C { b: B }
struct D { c: C, count: i64 }
"""
        self.check(wrappers + """fn bad(d: D) -> fn() -> i64 {
    return move || d.c.b.a.row.bytes.len()
}""", "E0712", "return closure", "from `d`")
        self.check(wrappers + "fn good(d: D) -> fn() -> i64 { return move || d.count }")

    def test_inline_callback_across_suspend(self):
        header = HEADER + """extern "C" fn keel_coro_yield()
fn apply(cb: fn() -> i64, n: i64) -> i64 { return cb() + n }
fn read_box(b: dyn Read, n: i64) -> i64 { return b.read() + n }
"""
        for call in (
            "apply(move || row.bytes.len(),",
            "read_box(Box { cb: move || row.bytes.len() },",
            "let f = apply; f(move || row.bytes.len(),",
        ):
            with self.subTest(call=call):
                self.check(header + "fn bad(row: RowView) { " + call +
                           " unsafe { keel_coro_yield(); 1 }) }", "E0912", "suspension point")
        self.check(header + """fn good(n: i64) {
    apply(move || n, unsafe { keel_coro_yield(); 1 })
}""")

    def test_local_derived_return(self):
        self.check(HEADER + "fn bad() -> fn() -> i64 {\n" + LOCAL +
                   "let part = row.bytes[0..1]\nreturn move || part.len()\n}",
                   "E0712", "return closure", "from `part`")

    def test_copy_parameter_escape(self):
        for case in (
            "fn bad(row: RowView) -> fn() -> i64 { return move || row.bytes.len() }",
            "fn bad(row: RowView, mut out: Box) { out.cb = move || row.bytes.len() }",
            "fn bad(row: RowView, mut out: Vec[fn() -> i64]) { out.push(move || row.bytes.len()) }",
            "fn bad(row: RowView) -> dyn Read { let b: dyn Read = Box { cb: move || row.bytes.len() }; return b }",
            "fn bad(row: RowView) { spawn(move || { let _ = row.bytes.len() }) }",
            "fn bad(row: RowView) -> fn() -> i64 { let cb = move || row.bytes.len(); return move || cb() }",
        ):
            with self.subTest(case=case):
                self.check(HEADER + case, "E0712", "captures", "from `row`", "source lifetime")

    def test_suspend(self):
        self.check(HEADER + """extern "C" fn keel_coro_yield()
fn bad(row: RowView) {
    let cb = move || row.bytes.len()
    unsafe { keel_coro_yield() }
    println(cb())
}""", "E0912", "view from `row`", "captured by `cb`", "used afterwards")

    def test_scoped_and_snapshot(self):
        self.check(HEADER + """fn apply(cb: scoped fn() -> i64) -> i64 { return cb() }
fn good() -> fn() -> u8 {
""" + LOCAL + """let byte = row.bytes[0]
    let lease = move || row.bytes.len()
    assert(apply(lease) == 1)
    src.push(2)
    return move || byte
}""")

    def test_forwarded_cleanup_callback(self):
        self.check("""import std.collections
fn clear(mut items: HashSet[i64], cleanup: fn(i64) -> void) {
    items.clear_with(|value| { cleanup(value) })
}""")

    def test_owned_clone(self):
        self.check(HEADER + """fn good() {
    let mut src = Vec[u8].new()
    src.push(1)
    let owned = src.clone()
    let cb = move || owned.len()
    src.push(2)
    assert(cb() == 1)
}""")

    def test_cross_package_lazy_adapter(self):
        library = """package adapter
pub struct Lazy { pub cb: fn() -> i64 }
pub fn later(cb: fn() -> i64) -> Lazy { return Lazy { cb: cb } }
pub fn now(cb: scoped fn() -> i64) -> i64 { return cb() }
"""
        header = "import adapter.{Lazy, later, now}\n" + HEADER
        self.check(header + "fn bad(row: RowView) -> Lazy { return later(move || row.bytes.len()) }",
                   "E0712", "closure", "from `row`", library=library)
        self.check(header + "fn good(row: RowView) -> i64 { return now(move || row.bytes.len()) }",
                   library=library)


if __name__ == "__main__":
    unittest.main()
