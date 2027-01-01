"""Live compiler checks for text descriptor loans and cross-package projections."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
IMPORT = "import std.text.{TextView, TextSliceError}\n"


class TextViewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kov2049-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "mod.kova").write_text('Mod { name: "text_views", paths: ["src"] }\n', encoding="utf-8")
        (self.root / "src" / "parts").mkdir(parents=True)
        (self.root / "src" / "parts" / "parts.kova").write_text(
            "package parts\n" + IMPORT + """
pub fn prefix(v: TextView, end: i64) -> Result[TextView, TextSliceError] {
    return v.slice(0..end)
}
""", encoding="utf-8")

    def compile_case(self, source, error=None, run=False):
        path = self.root / "src" / "main.kova"
        path.write_text("package main\n" + IMPORT + source, encoding="utf-8")
        args = ["run", "--opt=0"] if run else ["check"]
        proc = subprocess.run(
            [os.environ["KOVA_BIN"], *args, str(path)], cwd=self.root,
            env=dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
                     KOVA_NO_CACHE="1"), text=True, capture_output=True, timeout=120, encoding="utf-8")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1 if error else 0, output)
        if error:
            self.assertIn(error, output)

    def test_escape_and_invalidation(self):
        for text in ("abc", "abcdefghijklmnopqrstuvwxyz0123456789"):
            with self.subTest(temporary=text):
                self.compile_case(f"""
fn bad() -> Result[TextView, TextSliceError] {{ return "{text}".slice(0..3) }}
fn main() {{}}
""", "E0712")
            for expr in ("v", "v.bytes()"):
                with self.subTest(text=text, expr=expr):
                    self.compile_case(f"""
fn main() {{
    let mut s = "{text}"
    let result = s.slice(0..3)
    if let Ok(v) = result {{
        let copy = {expr}
        s = "replacement"
        assert_eq(copy.len(), 3)
    }}
}}
""", "E0712")

    def test_parameter_storage_cannot_escape(self):
        # A by-value String parameter may contain inline storage in this frame.
        self.compile_case("""
fn bad(s: String) -> Result[TextView, TextSliceError] { return s.slice(0..3) }
fn main() {}
""", "E0712")

    def test_direct_and_nested_loans(self):
        for projection in ("s.slice(1..4)", "parent.slice(1..4)"):
            with self.subTest(projection=projection):
                self.compile_case(f"""
fn main() {{
    let mut s = "abcdef"
    if let Ok(parent) = s.slice(0..5) {{
        if let Ok(v) = {projection} {{
            s = "changed"
            assert_eq(v.len(), 3)
        }}
    }}
}}
""", "E0712")

    def test_cross_package(self):
        source = """
import parts.{prefix}
fn main() {
    let mut s = "abcdef"
    if let Ok(parent) = s.slice(1..5) {
        match prefix(parent, 3) {
            Ok(v) => {
                let snapshot = v.to_owned()
                s = "changed"
                assert_eq(snapshot, "bcd")
            },
            Err(error) => {
                s = "released"
                match error {
                    TextSliceError.OutOfRange => assert_eq(s, "released"),
                    TextSliceError.InvalidBoundary => assert(false),
                }
            },
        }
    }
}
"""
        self.compile_case(source, run=True)
        self.compile_case(source.replace("prefix(parent, 3)", "prefix(parent, 9)"), run=True)
        self.compile_case(source.replace("v.to_owned()", "v").replace(
            'assert_eq(snapshot, "bcd")', "assert_eq(snapshot.len(), 3)"), "E0712")

    def test_deep_local_projection(self):
        for count in (5, 12, 18):
            expr = "s"
            for _ in range(count - 1):
                expr = f"({expr}.slice(0..2)?)"
            self.compile_case(f"""
fn bad() -> Result[TextView, TextSliceError] {{
    let s = "abc"
    return {expr}.slice(0..1)
}}
fn main() {{}}
""", "E0712")

    def test_inline_field_does_not_borrow_sibling(self):
        source = """
struct T {
    s: String,
    other: []u8,
}
fn bad(other: []u8) -> Result[TextView, TextSliceError] {
    let t = T { s: "abc", other: other }
    return t.s.slice(0..2)
}
fn main() {}
"""
        self.compile_case(source, "E0712")
        self.compile_case(source.replace("Result[TextView, TextSliceError]", "[]u8")
                          .replace("t.s.slice(0..2)", "t.other"))

    def test_endpoint_mutation(self):
        source = """
fn change(mut s: String) -> i64 {
    s = ""
    return 2
}
fn main() {
    let mut s = "abc"
    let mut other = "abc"
    let Ok(v) = s.slice(0..change(mut other)) else { return }
    assert_eq(v.to_owned(), "ab")
}
"""
        self.compile_case(source)
        for bounds in ("change(mut s)..3", "0..change(mut s)"):
            self.compile_case(source.replace("0..change(mut other)", bounds), "E0712")

    def test_arena_lifetime(self):
        for manager, release in (("ArenaMgr", "arena.destroy()"),
                                 ("BudgetArenaMgr", "unsafe { arena.reset() }")):
            source = f"""
import std.mem.{{{manager}, ByteSize, MemManager}}
import std.text.{{repeat}}
fn main() {{
    let arena = {manager}.new(ByteSize.b(4096))
    let s = with (mem: arena) {{ repeat("x", 80) }}
    let Ok(v) = s.slice(0..2) else {{ return }}
    let keep = v.to_owned()
    {release}
    assert_eq(keep.len(), 2)
}}
"""
            self.compile_case(source)
            for loan in ("v", "v.bytes()", "s.bytes()"):
                with self.subTest(manager=manager, loan=loan):
                    case = source.replace("v.to_owned()", loan)
                    self.compile_case(case.replace("let keep = s.bytes()", "let keep = s.bytes()[0..2]"), "E0712")

    def test_temporary_and_loop_storage(self):
        source = """
import std.collections.{Vec}
fn make(i: i64) -> String { return if i == 0 { "a" } else { "b" } }
fn main() {
    let mut out = Vec[TextView].new()
    let outer = make(0)
    for i in 0..2 {
        let inner = make(i)
        if let Ok(v) = outer.slice(0..1) { out.push(v) }
    }
}
"""
        self.compile_case(source)
        for expr in ("make(i)", "inner"):
            self.compile_case(source.replace("outer.slice", expr + ".slice"), "E0712")
        self.compile_case("""
fn make() -> String { return "abc" }
fn main() {
    let held = make().slice(0..1)
    assert(held.is_ok())
}
""", "E0712")

    def test_mut_output_escape(self):
        bad = """
pub fn leak(mut out: Result[TextView, TextSliceError]) {
    let s = "abc"
    out = s.slice(0..2)
}
"""
        self.compile_case(bad + "fn main() {}", "E0712")
        self.compile_case("""
import std.collections.{Vec}
fn leak(mut out: Vec[TextView]) {
    let s = "abc"
    if let Ok(v) = s.slice(0..2) { out.push(v) }
}
fn main() {}
""", "E0712")
        with (self.root / "src/parts/parts.kova").open("a", encoding="utf-8") as parts:
            parts.write(bad)
        self.compile_case("""
import parts.{leak}
fn main() {
    let s = "abc"
    let mut out = s.slice(0..1)
    leak(mut out)
    assert(out.is_ok())
}
""", "E0712")

    def test_output_sources(self):
        helper = """
pub fn save(mut out: Result[TextView, TextSliceError], v: TextView, unused: TextView) {
    out = v.slice(0..2)
}
"""
        with (self.root / "src/parts/parts.kova").open("a", encoding="utf-8") as parts:
            parts.write(helper)
        for decl in (helper, "import parts.{save}"):
            source = decl + """
fn main() {
    let mut s = "abc"
    let mut other = "def"
    let seed = "ghi"
    let mut out = seed.slice(0..1)
    let Ok(v) = s.slice(0..3) else { return }
    let Ok(w) = other.slice(0..3) else { return }
    save(mut out, v, w)
    other = "replaced"
    if let Ok(saved) = out { assert_eq(saved.len(), 2) }
}
"""
            self.compile_case(source)
            self.compile_case(source.replace('other = "replaced"', 's = "replaced"'), "E0712")

    def test_forwarded_mut_output(self):
        with (self.root / "src/parts/parts.kova").open("a", encoding="utf-8") as parts:
            parts.write("""
pub fn forward(mut out: Result[TextView, TextSliceError], v: TextView) {
    write_view(mut out, v)
}
fn write_view(mut out: Result[TextView, TextSliceError], v: TextView) {
    out = v.slice(0..2)
}
""")
        self.compile_case("""
import parts.{forward}
fn main() {
    let mut s = "abc"
    let seed = "ghi"
    let mut out = seed.slice(0..1)
    let Ok(v) = s.slice(0..3) else { return }
    forward(mut out, v)
    s = "changed"
    if let Ok(saved) = out { assert_eq(saved.len(), 2) }
}
""", "E0712")

    def test_temporary_bytes(self):
        source = """
fn make() -> String { return "abc" }
fn main() {
    let bytes = make().bytes()
    assert_eq(bytes.len(), 3)
}
"""
        self.compile_case(source, "E0712")
        self.compile_case(source.replace("let bytes = make().bytes()",
                                         "let s = make()\n    let bytes = s.bytes()"))

    def test_field_in_external_slice(self):
        self.compile_case("""
struct Entry { text: String }
struct Cursor { entries: []mut Entry }
impl Cursor {
    pub fn read(self) -> []u8 { return self.entries[0].text.as_bytes() }
}
fn main() {}
""")

    def test_indirect_receiver_field(self):
        self.compile_case("""
struct Span {
    start: i64,
    end: i64,
    source: String,
}
impl Span {
    pub fn as_bytes(self) -> []u8 {
        let input = self.source.as_bytes()
        return input[self.start..self.end]
    }
}
fn main() {}
""")

    def test_invalid_calls(self):
        for expr, error in (
            ("s.slice(0..=1)", "E0101"), ("s.slice(..1)", "E0101"),
            ("s.slice(0..)", "E0101"), ("s.slice(true..1)", "E0202"),
            ("s.slice(0..false)", "E0202"), ("s.slice(0..1, 2)", "E0101"),
            ("TextView { data: s.bytes() }", "E0212"),
        ):
            with self.subTest(expr=expr):
                self.compile_case('fn main() { let s = "abc"\n let _ = ' + expr + ' }', error)
        self.compile_case('fn main() { let s = "abc"\n let mut b = s.bytes()\n b[0] = 0 }', "E0203")


if __name__ == "__main__":
    unittest.main()
