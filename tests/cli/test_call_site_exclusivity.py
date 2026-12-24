"""Call arguments may share a place until a writer or move overlaps it."""

import pytest


TYPES = """import std.collections.{Vec}
@unique
struct Item { n: i64 }
struct Large { a: i64, b: i64, c: i64 }
struct Pair { a: i64, b: i64 }
"""


@pytest.mark.parametrize("program,operation", [
    ("""
fn danger(item: Item, mut cols: Vec[Item]) {}
fn bad(mut cols: Vec[Item]) { danger(cols[0], mut cols) }
""", "mutably borrow"),
    ("""
impl Vec[Large] {
    fn push_from(mut self, item: Large) {}
}
fn bad(mut cols: Vec[Large]) { cols.push_from(cols[0]) }
""", "mutably borrow"),
    ("""
fn take_both(item: Item, move cols: Vec[Item]) {}
fn bad(move cols: Vec[Item]) { take_both(cols[0], move cols) }
""", "move"),
    ("""
struct Batch { cols: Vec[Large] }
fn danger(mut cols: Vec[Large], item: Large) {}
fn bad(mut batch: Batch, i: i64) { danger(mut batch.cols, batch.cols[i]) }
""", "mutably borrow"),
])
def test_overlapping_place(kova, program, operation):
    errors = kova.diagnostics(kova.source("conflict.kova", TYPES + program))
    assert any(d["code"] == "E0944" and f"cannot {operation}" in d["message"]
               and "borrowed as a place argument in the same call" in d["message"]
               for d in errors), errors


def run_program(kova, program):
    source = kova.source("allowed.kova", TYPES + program)
    kova.run("check", source)
    kova.run("run", source)


def test_shared_places(kova):
    run_program(kova, """
fn compare(x: Item, y: Item) -> i64 { return x.n + y.n }
fn main() -> i64 {
    let mut cols = Vec[Item].new()
    defer cols.drop()
    cols.push(Item { n: 20 })
    cols.push(Item { n: 22 })
    assert_eq(compare(cols[0], cols[1]), 42)
    assert_eq(compare(cols[0], cols[0]), 40)
    return 0
}
""")


def test_disjoint_fields(kova):
    run_program(kova, """
struct Split { a: i64, b: Item }
fn foo(mut a: i64, b: Item) { a += b.n }
fn main() -> i64 {
    let mut s = Split { a: 20, b: Item { n: 22 } }
    foo(mut s.a, s.b)
    assert_eq(s.a, 42)
    return 0
}
""")


def test_small_copy_arguments(kova):
    run_program(kova, """
fn read_pair(mut pairs: Vec[Pair], p: Pair) -> i64 { return p.a + p.b }
fn main() -> i64 {
    let mut v = Vec[i64].new()
    defer v.drop()
    v.push(42)
    v.push(v[0])
    assert_eq(v[1], 42)
    let mut pairs = Vec[Pair].new()
    defer pairs.drop()
    pairs.push(Pair { a: 20, b: 22 })
    assert_eq(read_pair(mut pairs, pairs[0]), 42)
    return 0
}
""")


def test_slice_iteration_borrows_items(kova):
    run_program(kova, """
fn read(item: Item) -> i64 { return item.n }
fn total(slice: []Item) -> i64 {
    let mut sum: i64 = 0
    for item in slice {
        sum += read(item) + read(item)
    }
    return sum + read(slice[0])
}
fn main() -> i64 {
    let mut cols = Vec[Item].new()
    defer cols.drop()
    cols.push(Item { n: 10 })
    cols.push(Item { n: 6 })
    assert_eq(total(cols.as_slice()), 42)
    return 0
}
""")
