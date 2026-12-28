"""Ownership and read-only guard checks for KOV-2081."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

if __package__:
    from .test_diag_agent_format import Compiler
else:
    from test_diag_agent_format import Compiler


class MatchOwnership(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix="kov2081-"))
        self.kova = Compiler(Path(os.environ["KOVA_BIN"]).resolve(), Path(directory))

    def check(self, text, code=None):
        source = self.kova.source("probe.kova", text)
        if code is None:
            self.kova.run("check", source)
        else:
            errors = self.kova.diagnostics(source)
            self.assertEqual([d["code"] for d in errors if d["code"].startswith("E")], [code])

    def test_guard_effects(self):
        for guard in ("move flag", "{ n += 1; true }", "{ obj.x = n; true }",
                      "change(mut n)", "obj.change()", "take(item)", "flag && cb()"):
            with self.subTest(guard=guard):
                self.check("""
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
struct Obj { x: i64 }
impl Obj { fn change(mut self) -> bool { self.x += 1; return true } }
fn change(mut x: i64) -> bool { x += 1; return true }
fn take(move v: Item) -> bool { return v.id > 0 }
fn probe(mut n: i64, mut obj: Obj, move item: Item, cb: fn() -> bool) -> bool {
    return match true { flag if """ + guard + """ => true, _ => false }
}
""", "E0845")

    def test_read_only(self):
        self.check("""
struct Obj { x: i64 }
impl Obj { fn read(self) -> bool { return self.x > 0 } }
fn probe(obj: Obj, cb: @no_suspend fn() -> bool) -> bool {
    return match obj { x if x.read() && cb() => true, _ => false }
}
""")

    def test_mixed_bindings(self):
        template = """
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
enum Pair { Both(Item, Item, i64) }
fn probe(move p: Pair) -> Item {
    return match p { Pair.Both(move x, y, n) => { let k = n + n; RESULT } }
}
"""
        self.check(template.replace("RESULT", "y"), "E0713")
        self.check(template.replace("RESULT", "x"))

    def test_borrowed_or(self):
        self.check("""
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
enum Pair { A(Item), B(Item) }
fn probe(p: Pair) -> i64 {
    return match p { Pair.A(move x) | Pair.B(move x) => x.id }
}
""", "E0713")

    def test_field_join(self):
        template = """
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
struct Pair { a: Item, b: Item }
fn probe(move p: Pair, ok: bool) -> i64 {
    match p { Pair { a: move x, .. } if ok => { BODY }, _ => {} }
    return p.FIELD.id
}
"""
        normal = template.replace("BODY", "drop(move x)")
        self.check(normal.replace("FIELD", "b"))
        self.check(normal.replace("FIELD", "a"), "E0208")
        self.check(template.replace("BODY", "return x.id").replace("FIELD", "a"))
        self.check(normal.replace("FIELD", "b") + "impl Drop for Pair { fn drop(move self) {} }", "E0713")
