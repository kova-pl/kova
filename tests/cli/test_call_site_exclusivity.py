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
fn take_both(item: Item, move cols: Vec[Item]) {}
fn bad(move cols: Vec[Item]) { take_both(cols[0], cols) }
""", "move"),
    ("""
fn take_both_rev(move cols: Vec[Item], item: Item) {}
fn bad(move cols: Vec[Item]) { take_both_rev(cols, cols[0]) }
""", "move"),
    ("""
struct Batch { cols: Vec[Large] }
fn danger(mut cols: Vec[Large], item: Large) {}
fn bad(mut batch: Batch, i: i64) { danger(mut batch.cols, batch.cols[i]) }
""", "mutably borrow"),
    ("""
fn grow(mut cols: Vec[Item]) -> i64 {
    cols.push(Item { n: 1 })
    return cols.len()
}
fn use_pair(item: Item, n: i64) -> i64 { return item.n + n }
fn bad(mut cols: Vec[Item]) -> i64 { return use_pair(cols[0], grow(mut cols)) }
""", "mutably borrow"),
    ("""
fn use_pair(item: Item, n: i64) -> i64 { return item.n + n }
fn bad(mut cols: Vec[Item]) -> i64 {
    return use_pair(cols[0], {
        cols.push(Item { n: 1 })
        cols.len()
    })
}
""", "mutably borrow"),
    ("""
fn consume(move cols: Vec[Item]) -> i64 {
    let n = cols.len()
    cols.drop()
    return n
}
fn use_pair(item: Item, n: i64) -> i64 { return item.n + n }
fn bad(move cols: Vec[Item]) -> i64 { return use_pair(cols[0], consume(cols)) }
""", "move"),
    ("""
fn use_pair(item: Item, n: i64) -> i64 { return item.n + n }
fn bad(mut cols: Vec[Item]) -> i64 {
    return use_pair(cols[0], {
        cols = Vec[Item].new()
        1
    })
}
""", "mutably borrow"),
    ("""
enum Tri[T] { Empty, Full(T, T, T) }
fn danger(item: Tri[i64], mut cols: Vec[Tri[i64]]) {}
fn bad(mut cols: Vec[Tri[i64]]) { danger(cols[0], mut cols) }
""", "mutably borrow"),
    ("""
fn read_and_write(item: Large, sl: []mut Large) -> i64 {
    sl[0].a = 99
    return item.a
}
fn bad(sl: []mut Large) -> i64 { return read_and_write(sl[0], sl) }
""", "mutably borrow"),
    ("""
fn read_and_write(item: Large, sl: []mut Large) -> i64 {
    sl[0].a = 99
    return item.a
}
fn bad(sl: []mut Large) -> i64 { return read_and_write(sl[0], sl[0..2]) }
""", "mutably borrow"),
])
def test_overlapping_place(kova, program, operation):
    errors = kova.diagnostics(kova.source("conflict.kova", TYPES + program))
    assert any(d["code"] == "E0944" and f"cannot {operation}" in d["message"]
               and "borrowed as a place argument in the same call" in d["message"]
               for d in errors), errors


@pytest.mark.parametrize("program", [
    """
fn apply(item: Item, mut cb: mut fn()) -> i64 {
    cb()
    return item.n
}
fn bad(mut cols: Vec[Item]) -> i64 {
    return apply(cols[0], || { cols.push(Item { n: 1 }) })
}
""",
    """
fn bad(mut cols: Vec[Item]) -> i64 {
    let mut cb = |item: Item| -> i64 {
        cols.push(Item { n: 1 })
        return item.n
    }
    return cb(cols[0])
}
""",
    """
fn apply_once(item: Item, move cb: once fn()) -> i64 {
    cb()
    return item.n
}
fn bad(move cols: Vec[Item]) -> i64 {
    return apply_once(cols[0], move || { cols.drop() })
}
""",
])
def test_closure_and_indirect_call_overlap(kova, program):
    errors = kova.diagnostics(kova.source("closure_conflict.kova", TYPES + program))
    assert any(d["code"] == "E0944" and "CALLBACK_ARGUMENT_LOAN" in d["message"]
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


def test_readonly_closure_and_disjoint_siblings_allowed(kova):
    run_program(kova, """
struct Split { a: i64, b: Item }
fn inc(mut a: i64) -> i64 { a += 1; return a }
fn use_pair(item: Item, n: i64) -> i64 { return item.n + n }
fn apply(item: Item, cb: fn() -> i64) -> i64 { return item.n + cb() }
fn read_and_write(item: Large, sl: []mut Large) -> i64 {
    sl[0].a = 99
    return item.a + sl[0].a
}
fn read_with_len(item: Large, n: i64) -> i64 { return item.a + n }
fn main() -> i64 {
    let mut cols = Vec[Item].new()
    defer cols.drop()
    cols.push(Item { n: 40 })
    cols.push(Item { n: 1 })
    assert_eq(apply(cols[0], || -> i64 { return cols.len() }), 42)
    let cb = |item: Item| -> i64 { return item.n + cols.len() }
    assert_eq(cb(cols[0]), 42)
    assert_eq(use_pair(cols[0], cols.len()), 42)

    let mut split = Split { a: 20, b: Item { n: 21 } }
    assert_eq(use_pair(split.b, inc(mut split.a)), 42)

    let sl: []mut Large = [
        Large { a: 1, b: 2, c: 3 },
        Large { a: 4, b: 5, c: 6 },
        Large { a: 10, b: 11, c: 12 },
    ]
    assert_eq(read_and_write(sl[2], sl[0..2]), 109)
    assert_eq(read_with_len(sl[2], sl.len()), 13)
    return 0
}
""")
