"""Ordinary immutable parameters borrow named owners just like fn(T)."""

import pytest

HEADER = """import std.collections.{Vec}
import std.bytes.{Bytes}
@unique
struct Item { n: i64 }
impl Drop for Item { fn drop(move self) { println(f"drop {self.n}") } }
struct Row { item: Item }
fn inspect(v: Item) -> i64 { return v.n }
fn forward(v: Item) -> i64 { return inspect(v) }
fn inspect_vec[T](v: Vec[T]) -> i64 { return v.len() }
fn inspect_bytes(v: Bytes) -> i64 { return v.len() }
fn take(move v: Item) -> i64 { return v.n }
fn pair(a: Item, b: i64) -> i64 { return a.n + b }
fn mutate(a: Item, mut b: Item) { b.n = a.n }
fn reverse(mut b: Item, a: Item) { b.n = a.n }
"""


@pytest.mark.parametrize("opt", [0, 2])
def test_lend_named_owner_and_projection_then_consume(kova, opt):
    src = kova.source("read.kova", HEADER + """
fn main() {
    let owned = Item { n: 2 }
    let mut rows = Vec[Row].new()
    rows.push(Row { item: Item { n: 1 } })
    let bytes = Bytes.with_capacity(32)
    assert_eq(inspect_bytes(bytes), 0)
    assert_eq(inspect_vec(rows), 1)
    assert_eq(inspect_vec[Row](rows), 1)
    let view = rows.as_slice()
    assert_eq(forward(view[0].item), 1)
    assert_eq(pair(owned, inspect(owned)), 4)
    assert_eq(take(move owned), 2)
    assert_eq(bytes.len(), 0)
    rows.drop()
}
""")
    result = kova.run("run", src, "--verify-llvm", f"--opt={opt}", "--sanitize=mem")
    assert result.stdout.splitlines() == [b"drop 2", b"drop 1"]


@pytest.mark.parametrize("operation,code", [
    ("let n = inspect(move owned)", "E0713"),
    ("let n = inspect(Item { n: 3 })", "E0713"),
    ("let n = pair(owned, take(move owned))", "E0712"),
    ("let n = pair(owned, take(owned))", "E0712"),
    ("mutate(owned, mut owned)", "E0712"),
    ("reverse(mut owned, owned)", "E0712"),
    ("let n = take(move owned)\nlet again = inspect(owned)", "E0208"),
])
def test_owner_cannot_be_invalidated_during_call(kova, operation, code):
    src = kova.source("invalid.kova", HEADER + """
fn main() {
    let mut owned = Item { n: 1 }
    """ + operation + "\n}\n")
    errors = kova.diagnostics(src)
    assert code in {e["code"] for e in errors}, errors


@pytest.mark.parametrize("escape", [
    "fn bad(v: Item) -> Item { return move v }",
    "fn bad(v: Item) -> Row { return Row { item: move v } }",
    "fn bad(v: Item) { v.drop() }",
    "fn bad(v: Item) -> fn() { return || { let n = inspect(v) } }",
    "fn bad(v: Item) { let alias = v }",
])
def test_callee_cannot_keep_or_release_borrow(kova, escape):
    errors = kova.diagnostics(kova.source("escape.kova", HEADER + escape + "\nfn main() {}\n"))
    assert "E0713" in {e["code"] for e in errors}, errors


def test_lent_owner_does_not_extend_short_view_across_suspend(kova):
    source = """import std.collections.{Vec}
fn read(v: Vec[i64]) -> i64 {
    let slice = v.as_slice()
    let _ = select { tick_ns(0) => 0 }
    return slice[0]
}
fn main() {
    let mut v = Vec[i64].new()
    v.push(1)
    assert_eq(read(v), 1)
}
"""
    errors = kova.diagnostics(kova.source("suspend.kova", source))
    assert "E0912" in {e["code"] for e in errors}, errors


@pytest.mark.parametrize("operation", [
    "append(v)",
    "let write: fn(Vec[i64]) = append",
    "let write = append",
])
def test_mutable_unique_formal_requires_explicit_exclusive_place(kova, operation):
    src = kova.source("mut.kova", HEADER + """
fn append(mut values: Vec[i64]) { values.push(1) }
fn main() {
    let mut v = Vec[i64].new()
    append(mut v)
    """ + operation + "\n}\n")
    errors = kova.diagnostics(src)
    assert [e["code"] for e in errors] == ["E0713"], errors


@pytest.mark.parametrize("argument", ["v", "mut v"])
def test_dyn_value_slot_cannot_copy_a_mutable_owner(kova, argument):
    src = kova.source("dyn.kova", HEADER + """
trait Writer { fn append(self, mut values: Vec[i64]) }
struct W {}
impl Writer for W { fn append(self, mut values: Vec[i64]) { values.push(1) } }
fn main() {
    let writer: dyn Writer = W {}
    let mut v = Vec[i64].new()
    writer.append(""" + argument + """)
}
""")
    errors = kova.diagnostics(src)
    assert "E0713" in {e["code"] for e in errors}, errors
