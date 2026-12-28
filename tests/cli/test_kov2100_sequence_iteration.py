"""Cross-package sequence traversal. Compile each rejection in its own package."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

if __package__:
    from .test_diag_agent_format import Compiler
else:
    from test_diag_agent_format import Compiler


ROOT = Path(__file__).resolve().parents[2]
BIN = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()
PRELUDE = """package client
import std.collections.{Vec}
import std.iter.generic
import std.fs.{File}
@unique
struct Resource { id: i64 }
"""


class SequenceIteration(unittest.TestCase):
    def test_runtime(self):
        with tempfile.TemporaryDirectory() as work:
            compiler = Compiler(BIN, Path(work))
            (Path(work) / "input").write_bytes(b"ABCD")
            for client in sorted((ROOT / "tests/kov2100").glob("*.kova")):
                with self.subTest(client=client.name):
                    compiler.run("run", client)
            compiler.run("run", ROOT / "tests/dwu/004/disposal_test.kova", "--sanitize=mem")

    def reject(self, source, code, reason, line=1, package="client", *, preceding=()):
        with self.subTest(package=package, source=source), tempfile.TemporaryDirectory() as work:
            compiler = Compiler(BIN, Path(work))
            prelude = PRELUDE.replace("package client", f"package {package}")
            path = compiler.source("invalid.kova", prelude + source + "\n")
            errors = [d for d in compiler.diagnostics(path) if d["severity"] == "error"]
            expected = [*preceding, (code, reason)]
            self.assertEqual([d["code"] for d in errors], [c for c, _ in expected], errors)
            for error, (_, message) in zip(errors, expected):
                self.assertEqual(Path(error["file"]).resolve(), (Path(work) / path).resolve())
                self.assertEqual(error["line"], len(PRELUDE.splitlines()) + line, error)
                self.assertIn(message, error["message"])

    def reject_indexed_read(self, source, read, line=1, package="client"):
        # Vec's explicit accessors require Copy during type checking, before
        # borrow checking can diagnose a consuming index expression.
        if read == "v[0]":
            self.reject(source, "E0713", "indexed container", line, package)
        else:
            method = read.split(".")[1].split("(")[0]
            self.reject(source, "E0210", f"trait `Copy` required by `{method}`", line, package)

    def test_snapshot_capability(self):
        for name in ("from_slice[File]", "from_values[File]", "SliceIter[File].new"):
            self.reject(f"fn bad(v: []File) {{ let _ = {name}(v) }}", "E0210", "Copy")
        self.reject("fn bad(mut it: SliceIter[File]) { let _ = it.next() }", "E0210", "Copy")
        self.reject("fn bad[T](v: []T) { let _ = from_slice[T](v) }", "E0913", "Copy")
        for element in ("File", "i64"):
            self.reject(f"fn bad(v: Vec[{element}]) -> Vec[{element}] {{ return v }}",
                        "E0713", "borrowed non-Copy parameter")

    def test_indexed_transfers(self):
        for kind in ("[]Resource", "[]mut Resource", "Vec[Resource]"):
            self.reject(f"fn bad(v: {kind}) -> Resource {{ return v[0] }}", "E0713", "indexed container")
        for value in ("v[0]", "v.index_get(0)", "v.iter_get(0)"):
            self.reject_indexed_read(
                f"fn bad(v: Vec[Resource], mut out: Vec[Resource]) {{ out.push({value}) }}", value)
        self.reject("fn bad[T](v: []T) -> T { return v[0] }", "E0713", "indexed container")
        self.reject("""fn bad(mut out: Vec[Resource]) {
    let v = Vec[Resource].new()
    for item in v { out.push(item) }
}""", "E0713", "indexed container", 3,
                    preceding=(("E0210", "trait `Copy` required by `iter_get`"),))
        for generic, ty in (("", "Resource"), ("[T]", "T")):
            self.reject(f"fn bad{generic}(v: []{ty}, mut out: Vec[{ty}]) {{ for item in v {{ out.push(item) }} }}",
                        "E0713", "borrowed")

    def test_noncopy_descriptors(self):
        self.reject("fn bad(v: []String) -> String { return v[0] }",
                    "E0713", "indexed container")
        self.reject("""fn bad(v: [][]mut i64) {
    let mut it = iter[[]mut i64](v)
    let Some(x) = it.next() else { return }
    let y = x[0]
    y[0] = 9
}""", "E0713", "indexed container", 4)
        for value in ("v.index_get(0)", "v.iter_get(0)"):
            self.reject_indexed_read(f"""fn bad(v: Vec[[]mut i64]) {{
    let mut out = Vec[[]mut i64].new()
    out.push({value})
}}""", value, 3)
        self.reject("""fn bad(v: [][]mut i64) {
    let mut out = Vec[[]mut i64].new()
    for item in v { out.push(item) }
}""", "E0713", "borrowed binding", 3)

    def test_noncopy_indexed_transfers(self):
        for package in ("client", "kova_stage1", "stage1.client"):
            for ty in ("[]mut i64", "String", "Record"):
                for arg, read in (
                    (f"[]{ty}", "v[0]"),
                    (f"Vec[{ty}]", "v.index_get(0)"),
                    (f"Vec[{ty}]", "v.iter_get(0)"),
                ):
                    self.reject_indexed_read(f"""struct Record {{ text: String }}
fn bad(v: {arg}) {{
    let mut out = Vec[{ty}].new()
    out.push({read})
}}""", read, 4, package=package)

    def test_stage1_descriptor_reads_preserve_exclusive_ownership(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            (root / "compiler").mkdir()
            (root / "std").mkdir()
            compiler = Compiler(BIN, root / "compiler")
            path = compiler.source("probe.kova", """package kova_stage1
struct Entry { label: String, id: i64 }
struct Exclusive { label: String, data: []mut i64 }
@unique
struct Unique { label: String }
fn snapshot(v: []Entry) -> Entry { return v[0] }
fn exclusive(v: []Exclusive) -> Exclusive { return v[0] }
fn unique_entry(v: []Unique) -> Unique { return v[0] }
fn main() {}
""")
            with patch.dict(os.environ, KOVA_INSTALLED_ROOT=str(root)):
                errors = [d for d in compiler.diagnostics(path) if d["severity"] == "error"]
            self.assertEqual([(d["line"], d["code"]) for d in errors],
                             [(7, "E0713"), (8, "E0713")], errors)

    def test_element_reborrows(self):
        with tempfile.TemporaryDirectory() as work:
            compiler = Compiler(BIN, Path(work))
            path = compiler.source("valid.kova", PRELUDE + """fn read(v: []i64) -> i64 { return v[0] }
fn good(v: [][]mut i64, r: []Resource) -> i64 {
    let mut sum = r[0].id + read(v[0])
    for item in v { sum += read(item) }
    return sum
}
""")
            compiler.run("check", path)

    def test_loans(self):
        # A second pull on the same receiver lacks the proof supplied by
        # split_at_mut in the two-cursor positive client.
        self.reject("""fn bad(v: []mut i64) {
    let mut cursor = iter_mut[i64](v)
    let Some(first) = cursor.next() else { return }
    let Some(second) = cursor.next() else { return }
    first[0] += second[0]
}""", "E0712", "while its slice is borrowed")
        for constructor, projection in (("iter", "as_slice"), ("iter_mut", "as_mut_slice")):
            for change in ("v.push(1)", "let _ = v.remove(0)", "v.reserve(10)", "v.clear()",
                           "v.reverse()", "let _ = into_iter[i64](move v)"):
                self.reject(f"""fn bad() {{
    let mut v = Vec[i64].new()
    v.push(7)
    let mut cursor = {constructor}[i64](v.{projection}())
    let Some(item) = cursor.next() else {{ return }}
    {change}
    assert_eq(item[0], 7)
}}""", "E0712", "while its slice is borrowed")
        self.reject("""fn bad(mut v: Vec[i64]) {
    let mut it = iter[i64](v.as_slice())
    v.clear()
    let _ = it.next()
}""", "E0712", "while its slice is borrowed")
        self.reject("""fn bad(v: []mut i64) {
    let mut a = iter_mut[i64](v)
    let mut b = iter_mut[i64](v)
    let _ = a.next()
    let _ = b.next()
}""", "E0712", "while its slice is borrowed")
        self.reject("fn bad(c: SliceMutIter[i64]) -> SliceMutIter[i64] { return c }",
                    "E0713", "borrowed non-Copy parameter")
        self.reject("""fn bad(v: []i64) {
    let mut it = iter[i64](v)
    if let Some(x) = it.next() { x[0] = 5 }
}""", "E0203", "read-only slice", 3)

        self.reject("""fn bad(v: []mut i64) {
    let mut a = iter_mut[i64](v)
    let mut b = a
    let _ = a.next()
    let _ = b.next()
}""", "E0208", "moved", 4)

    def test_temporary_reassignment(self):
        for ctor, projection in (("iter", "as_slice"), ("iter_mut", "as_mut_slice")):
            self.reject(f"""fn make() -> Vec[i64] {{
    let mut v = Vec[i64].new()
    v.push(1)
    return v
}}
fn bad(mut src: Vec[i64]) -> i64 {{
    let mut it = {ctor}[i64](src.{projection}())
    it = {ctor}[i64](make().{projection}())
    let Some(x) = it.next() else {{ return 0 }}
    return x[0]
}}""", "E0712", "temporary", 8)

    def test_collect_retains_backing_storage(self):
        self.reject("""fn bad() -> Vec[[]i64] {
    let mut v = Vec[i64].new()
    v.push(1)
    let it = iter[i64](v.as_slice())
    return collect[[]i64, SliceViewIter[i64]](it)
}""", "E0712", "cannot return a borrowed", 5)
        self.reject("""fn bad() -> i64 {
    let mut v = Vec[i64].new()
    v.push(1)
    let it = iter[i64](v.as_slice())
    let views = collect[[]i64, SliceViewIter[i64]](it)
    v.reserve(1000)
    return views[0][0]
}""", "E0712", "while its slice is borrowed")

    def test_borrowed_outputs(self):
        self.reject("""fn save(mut out: Vec[[]i64], v: Vec[i64]) {
    let mut it = iter[i64](v.as_slice())
    if let Some(x) = it.next() { out.push(x) }
}
fn bad() -> Vec[[]i64] {
    let mut out = Vec[[]i64].new()
    let mut v = Vec[i64].new()
    v.push(1)
    save(out, v)
    return out
}""", "E0712", "borrowed container", 3)
        for ty, place in (("[]mut []i64", "out[0]"), ("Holder", "out.view")):
            self.reject(f"""struct Holder {{ view: []i64 }}
fn saved(mut out: {ty}) {{
    let mut v = Vec[i64].new()
    v.push(1)
    let mut it = iter[i64](v.as_slice())
    if let Some(x) = it.next() {{ {place} = x }}
}}""", "E0712", "borrowed container", 6)

    def test_wrapped_parameter_stores(self):
        for ty, store in (
            ("Vec[Wrap]", "out.push(Wrap { view: s })"),
            ("[]mut Wrap", "out[0] = Wrap { view: s }"),
            ("Holder", "out.field = Wrap { view: s }"),
            ("Vec[Option[(Wrap, i64)]]", "out.push(Some((Wrap { view: s }, 1)))"),
        ):
            self.reject(f"""struct Wrap {{ view: []i64 }}
struct Holder {{ field: Wrap }}
fn save(mut out: {ty}, s: []i64) {{
    {store}
}}""", "E0712", "borrowed container", 4)

    def test_escape(self):
        self.reject("""fn bad(mut out: Vec[[]i64]) {
    let v = Vec[i64].new()
    let mut it = iter[i64](v.as_slice())
    if let Some(x) = it.next() { out.push(x) }
}""", "E0712", "borrowed container", 4)
        self.reject("""fn bad() -> i64 {
    let it = iter[i64](Vec[i64].new().as_slice())
    return it.len()
}""", "E0712", "temporary", 2)
        self.reject("""fn bad() -> fn() -> i64 {
    let v = Vec[i64].new()
    let mut it = iter[i64](v.as_slice())
    let Some(item) = it.next() else { return || { return 0 } }
    return || { return item[0] }
}""", "E0712", "captures a borrowed slice", 5)
        self.reject("""fn bad() -> SliceMutIter[i64] {
    let mut v = Vec[i64].new()
    return iter_mut[i64](v.as_mut_slice())
}""", "E0712", "cannot return a borrowed", 3)
        self.reject("""fn bad() -> SliceViewIter[i64] {
    return iter[i64](Vec[i64].new().as_slice())
}""", "E0712", "temporary", 2)
        self.reject("""fn bad() -> Option[[]i64] {
    let v = Vec[i64].new()
    let mut it = iter[i64](v.as_slice())
    return it.next()
}""", "E0712", "cannot return a borrowed", 4)
        self.reject("""fn bad() -> Vec[[]i64] {
    let mut out = Vec[[]i64].new()
    let v = Vec[i64].new()
    let mut it = iter[i64](v.as_slice())
    if let Some(x) = it.next() { out.push(x) }
    return out
}""", "E0712", "cannot return a borrowed", 6)

    def test_source_requirements(self):
        self.reject("fn bad(v: Vec[i64]) { let _ = into_iter[i64](move v) }", "E0713", "borrowed")
        self.reject("""fn bad(move v: Vec[i64]) -> i64 {
    let _ = into_iter[i64](move v)
    return v.len()
}""", "E0208", "moved", 3)
        self.reject("fn bad(v: []i64) { let _ = into_iter[i64](v) }", "E0202", "Vec")
        self.reject("fn bad(v: []i64) { let _ = iter_mut[i64](v) }", "E0202", "[]mut")
        self.reject("""fn bad() -> i64 {
    return filter[i64, SliceIter[i64]](from_slice[i64]([1]), |n| { return n > 0 }).len()
}""", "E0201", "no method `len`", 2)
        self.reject("""fn bad() -> i64 {
    return filter_map[i64, i64, SliceIter[i64]](from_slice[i64]([1]), |n| { return Some(n) }).len()
}""", "E0201", "no method `len`", 2)


if __name__ == "__main__":
    unittest.main()
