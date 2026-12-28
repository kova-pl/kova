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

    def test_indexed_bindings(self):
        template = """
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
fn probe(move items: [2]Item) -> i64 {
    return match SOURCE { PAT => x.id }
}
"""
        for source in ("items", "move items"):
            self.check(template.replace("SOURCE", source).replace("PAT", "[move x, _]"), "E0713")
        self.check(template.replace("SOURCE", "items").replace("PAT", "[x, _]"))
        self.check(template.replace("SOURCE", "items").replace("PAT", "[_, move x]")
                   .replace("[2]Item", "[2]i64").replace("x.id", "x"))
        self.check(template.replace("SOURCE", "items").replace("PAT", "[.., move x]")
                   .replace("move items: [2]", "items: []").replace("x.id }", "x.id, _ => 0 }"), "E0713")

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

    def test_destructive_guard_intrinsics(self):
        for op in ("builtin.forget(item)", "builtin.drop_in_place(item)", "drop(item)",
                   "ptr_store[i64](addr, 0, 1)", "atomic_store_u64(addr, 1, 0)"):
            with self.subTest(op=op):
                self.check("""
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
fn probe(move item: Item, addr: i64) -> bool {
    return match true { _ if unsafe { """ + op + """; false } => true, _ => false }
}
""", "E0845")

    def test_guard_subslice(self):
        source = """
fn probe(xs: []mut i64) -> bool {
    return match true {
        _ if { let view = xs[..]; view.len() > 0 } => true,
        _ => false,
    }
}
"""
        self.check(source, "E0845")
        self.check(source.replace("[]mut", "[]"))

    def test_fixed_width_coverage(self):
        template = """
fn classify(xs: []u8) -> i64 {
    return match xs { [] => 0, PAT => 1, EXTRA }
}
"""
        for pat in ("[head: 4, ..]", "[.., tail: 4]", "[head: 2, .., tail: 2]"):
            source = template.replace("PAT", pat)
            self.check(source.replace("EXTRA", ""), "E0846")
            self.check(source.replace("EXTRA", "[_] => 2, [_, _] => 3, [_, _, _] => 4,"))
        self.check(template.replace("PAT", "[head: 4294967295, ..]").replace("EXTRA", ""), "E0846")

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

    def test_projected_loan(self):
        template = """
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
struct Pair { a: Item, b: Item }
fn probe(move p: Pair) -> i64 {
    return match p { Pair { a: move x, b: y } => { BODY } }
}
"""
        self.check(template.replace("BODY", "drop(move p.b); y.id"), "E0712")
        guarded = template.replace("} => { BODY", "} if y.id > 0 => { BODY").replace(
            "BODY } }", "BODY }, _ => 0 }")
        self.check(guarded.replace("BODY", "drop(move p.b); y.id"), "E0712")
        self.check(template.replace("BODY", "let n = y.id; drop(move p.b); n"))
        self.check(template.replace("a: move x, b: y", "b: y, ..")
                   .replace("BODY", "drop(move p.a); y.id"))
        self.check(template.replace("move p: Pair", "mut p: Pair")
                   .replace("a: move x, b: y", "b: y, ..")
                   .replace("BODY", "p.b.id = 2; y.id"), "E0712")

    def test_struct_choice_join(self):
        source = """
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
struct Pair { tag: bool, a: Item, b: Item }
fn probe(move p: Pair) -> i64 {
    match p {
        Pair { tag: true, a: move x, .. } |
        Pair { tag: false, a: move x, .. } => drop(move x),
    }
    return p.b.id
}
"""
        self.check(source)
        self.check(source.replace("false, a:", "false, b:"), "E0208")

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

    def test_return_view_owner(self):
        template = """
import std.collections.{Vec}
fn view(PARAM) -> []i64 {
    INIT
    return match SOURCE { Some(xs) if xs.len() > 0 => xs.as_slice(), _ => [] }
}
"""
        param = "p: Option[Vec[i64]]"
        self.check(template.replace("PARAM", param).replace("INIT", "").replace("SOURCE", "p"))
        owned = template.replace("PARAM", "").replace("INIT", "let " + param + " = Some(Vec[i64].new())")
        self.check(owned.replace("SOURCE", "move p"), "E0712")
        self.check(owned.replace("SOURCE", "p"), "E0712")

    def test_guard_false_does_not_move(self):
        self.check("""
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
fn probe(move p: Option[Item]) -> i64 {
    match p { Some(move x) if false => drop(move x), _ => {} }
    return match p { Some(y) => y.id, None => 0 }
}
""")

    def test_nested_drop_contract(self):
        template = """
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
struct Pair { a: Item, b: Item }
impl Drop for Pair { fn drop(move self) {} }
fn probe(move p: Option[Pair]) -> i64 {
    return match SOURCE { Some(Pair { a: BIND, .. }) => x.id, _ => 0 }
}
"""
        self.check(template.replace("SOURCE", "p").replace("BIND", "x"))
        self.check(template.replace("SOURCE", "p").replace("BIND", "move x"), "E0713")
        self.check(template.replace("SOURCE", "move p").replace("BIND", "x"), "E0713")

    def test_guard_suspension_and_capture(self):
        self.check("""
extern "C" fn keel_io_reactor_sleep_ns(reactor: i64, ns: i64) -> i64
fn probe(r: i64) -> i64 {
    return match r { _ if unsafe { keel_io_reactor_sleep_ns(r, 1) == 0 } => 1, _ => 0 }
}
""", "E0845")
        self.check("""
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
fn probe(move item: Item) -> bool {
    return match true {
        _ if { let cb = move || { item.id == 0 }; true } => true,
        _ => false,
    }
}
""", "E0845")

    def test_copy_requires_proof(self):
        template = """
fn probe[T](p: Option[T], fallback: T) -> T {
    return match p { Some(x) => x, _ => fallback }
}
"""
        self.check(template, "E0713")
        self.check(template.replace("probe[T]", "probe[T: Copy]"))
        mixed = """
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
enum Mixed { Number(i64), Unique(Item) }
fn take(move m: Mixed) {}
fn probe(n: i64) -> i64 {
    let m = Mixed.Number(n)
    let result = match m {
        Mixed.Number(move value) => value + value,
        Mixed.Unique(obj) => obj.id,
    }
    take(move m)
    return result
}
"""
        self.check(mixed)
        self.check(mixed.replace("return result", "take(move m); return result"), "E0208")

    def test_temporary_payload_view(self):
        self.check("""
import std.collections.{Vec}
fn make() -> Option[Vec[i64]] { return Some(Vec[i64].new()) }
fn bad() -> []i64 {
    return match make() { Some(v) => v.as_slice(), _ => [] }
}
""", "E0712")

    def test_borrowed_field_and_nested_move(self):
        template = """
@unique
struct Item { id: i64 }
impl Drop for Item { fn drop(move self) {} }
struct Holder { pair: Option[Option[Item]] }
fn probe(p: Holder) -> i64 {
    return match SOURCE { Some(Some(BIND)) => x.id, _ => 0 }
}
"""
        self.check(template.replace("SOURCE", "p.pair").replace("BIND", "x"))
        self.check(template.replace("SOURCE", "move p.pair").replace("BIND", "x"), "E0713")
        self.check(template.replace("SOURCE", "p.pair").replace("BIND", "move x"), "E0713")
