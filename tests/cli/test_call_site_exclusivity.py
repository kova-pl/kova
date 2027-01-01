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
    # Bug 2: Field.borrow ref T, transitive loan_owner_local, as_slice(), and computed slice bases
    ("""
struct Outer { big: Large, tag: i64 }
impl Large {
    fn read_and_mut(self, mut o: Outer) -> i64 {
        o.big.a = 99
        return self.a
    }
}
fn bad(mut o: Outer) -> i64 {
    let r = field(Outer.big).borrow(o)
    return r.read_and_mut(mut o)
}
""", "mutably borrow"),
    ("""
struct Outer { big: Large, tag: i64 }
impl Large {
    fn read_and_mut(self, mut o: Outer) -> i64 {
        o.big.a = 99
        return self.a
    }
}
fn bad(mut o: Outer) -> i64 {
    let r = field(Outer.big).borrow(o)
    let r2 = r
    return r2.read_and_mut(mut o)
}
""", "mutably borrow"),
    ("""
struct Outer { big: Large, tag: i64 }
impl Large {
    fn read_with(self, x: i64) -> i64 { return self.a + x }
}
fn bad(mut o: Outer) -> i64 {
    let r = field(Outer.big).borrow(o)
    return r.read_with({ o.big.a = 99; 1 })
}
""", "mutably borrow"),
    ("""
fn read_and_grow(item: Large, mut v: Vec[Large]) -> i64 {
    v.push(Large { a: 99, b: 0, c: 0 })
    return item.a
}
fn bad(mut v: Vec[Large]) -> i64 {
    let sl = v.as_slice()
    return read_and_grow(sl[0], mut v)
}
""", "mutably borrow"),
    ("""
fn read_and_grow(item: Large, mut v: Vec[Large]) -> i64 {
    v.push(Large { a: 99, b: 0, c: 0 })
    return item.a
}
fn bad(mut v: Vec[Large]) -> i64 {
    return read_and_grow(v.as_slice()[0], mut v)
}
""", "mutably borrow"),
    ("""
fn read_and_grow(item: Item, mut v: Vec[Item]) -> i64 {
    v.push(Item { n: 99 })
    return item.n
}
fn bad(cond: bool, mut v1: Vec[Item], v2: Vec[Item]) -> i64 {
    return read_and_grow((if cond { v1.as_slice() } else { v2.as_slice() })[0], mut v1)
}
""", "mutably borrow"),
    # Bug 3: dynamic-bound subslices vs constant indices
    ("""
fn read_and_write(item: Large, sl: []mut Large) -> i64 {
    sl[0].a = 99
    return item.a
}
fn bad(sl: []mut Large, n: i64) -> i64 { return read_and_write(sl[0], sl[..n]) }
""", "mutably borrow"),
    ("""
fn read_and_write(item: Large, sl: []mut Large) -> i64 {
    sl[0].a = 99
    return item.a
}
fn bad(sl: []mut Large, k: i64) -> i64 { return read_and_write(sl[0], sl[k..2]) }
""", "mutably borrow"),
    # Bug 5: []mut T escaping via aggregates and sibling-block let copies
    ("""
struct Holder { buf: []mut Large, p1: i64, p2: i64 }
fn read_and_write_holder(item: Large, h: Holder) -> i64 {
    h.buf[0].a = 99
    return item.a
}
fn bad(h: Holder) -> i64 { return read_and_write_holder(h.buf[0], h) }
""", "mutably borrow"),
    ("""
fn read_and_write_opt(item: Large, opt: Option[[]mut Large]) -> i64 {
    if let Some(sl) = opt { sl[0].a = 99 }
    return item.a
}
fn bad(sl: []mut Large) -> i64 { return read_and_write_opt(sl[0], Some(sl)) }
""", "mutably borrow"),
    ("""
fn write_slice(sl: []mut Large) -> i64 {
    sl[0].a = 99
    return 1
}
fn read_big(item: Large, n: i64) -> i64 { return item.a + n }
fn bad(sl: []mut Large) -> i64 {
    return read_big(sl[0], {
        let s2 = sl
        write_slice(s2)
    })
}
""", "mutably borrow"),
    ("""
struct Holder { buf: []mut Large, p1: i64, p2: i64 }
fn write_holder(h: Holder) -> i64 {
    h.buf[0].a = 99
    return 1
}
fn read_big(item: Large, n: i64) -> i64 { return item.a + n }
fn bad(h: Holder) -> i64 {
    return read_big(h.buf[0], {
        let h2 = h
        write_holder(h2)
    })
}
""", "mutably borrow"),
    # R3 Blocker 2: projected field loan-owner assignment + pattern-binding propagation
    ("""
struct Holder { buf: []mut Large, p1: i64, p2: i64 }
fn read_and_grow(item: Large, mut v: Vec[Large]) -> i64 {
    v.push(Large { a: 99, b: 0, c: 0 })
    return item.a
}
fn bad(mut v1: Vec[Large], mut v2: Vec[Large]) -> i64 {
    let mut h = Holder { buf: v2.as_mut_slice(), p1: 0, p2: 0 }
    h.buf = v1.as_mut_slice()
    return read_and_grow(h.buf[0], mut v1)
}
""", "mutably borrow"),
    ("""
fn read_and_grow(item: Large, mut v: Vec[Large]) -> i64 {
    v.push(Large { a: 99, b: 0, c: 0 })
    return item.a
}
fn bad(mut v: Vec[Large]) -> i64 {
    let opt = Some(v.as_slice())
    return match opt {
        Some(sl) => read_and_grow(sl[0], mut v),
        None => 0,
    }
}
""", "mutably borrow"),
    ("""
fn read_and_grow(item: Large, mut v: Vec[Large]) -> i64 {
    v.push(Large { a: 99, b: 0, c: 0 })
    return item.a
}
fn bad(mut v: Vec[Large]) -> i64 {
    if let Some(sl) = Some(v.as_slice()) {
        return read_and_grow(sl[0], mut v)
    }
    return 0
}
""", "mutably borrow"),
    ("""
fn read_and_grow(item: Large, mut v: Vec[Large]) -> i64 {
    v.push(Large { a: 99, b: 0, c: 0 })
    return item.a
}
fn bad(mut v: Vec[Large]) -> i64 {
    let opt = Some(v.as_slice())
    while let Some(sl) = opt {
        return read_and_grow(sl[0], mut v)
    }
    return 0
}
""", "mutably borrow"),
    ("""
fn read_and_grow(item: Large, mut v: Vec[Large]) -> i64 {
    v.push(Large { a: 99, b: 0, c: 0 })
    return item.a
}
fn bad(mut v: Vec[Large]) -> i64 {
    for item in v.as_slice() {
        return read_and_grow(item, mut v)
    }
    return 0
}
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
    return apply(cols[0], mut || { cols.push(Item { n: 1 }) })
}
""",
    """
fn bad(mut cols: Vec[Item]) -> i64 {
    let mut cb = mut |item: Item| -> i64 {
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
    # Bug 4a: closures wrapped in Option, struct, tuple, array, and sibling-arg mut closure
    """
fn apply_opt(item: Item, mut opt: Option[mut fn()]) -> i64 {
    if let Some(mut cb) = opt { cb() }
    return item.n
}
fn bad(mut cols: Vec[Item]) -> i64 {
    return apply_opt(cols[0], Some(mut || { cols.push(Item { n: 1 }) }))
}
""",
    """
struct CbWrap { cb: mut fn() }
fn apply_wrap(item: Item, mut w: CbWrap) -> i64 {
    let mut f = w.cb
    f()
    return item.n
}
fn bad(mut cols: Vec[Item]) -> i64 {
    return apply_wrap(cols[0], CbWrap { cb: mut || { cols.push(Item { n: 1 }) } })
}
""",
    """
fn apply_tup(item: Item, mut pair: (mut fn(), i64)) -> i64 {
    let (mut f, n) = pair
    f()
    return item.n + n
}
fn bad(mut cols: Vec[Item]) -> i64 {
    return apply_tup(cols[0], (mut || { cols.push(Item { n: 1 }) }, 1))
}
""",
    """
fn apply_arr(item: Item, mut arr: [1]mut fn()) -> i64 {
    let mut f = arr[0]
    f()
    return item.n
}
fn bad(mut cols: Vec[Item]) -> i64 {
    return apply_arr(cols[0], mut [mut || { cols.push(Item { n: 1 }) }])
}
""",
    """
fn use_pair(item: Item, n: i64) -> i64 { return item.n + n }
fn bad(mut cols: Vec[Item]) -> i64 {
    return use_pair(cols[0], {
        let mut cb: mut fn() = mut || { cols.push(Item { n: 1 }) }
        cb()
        1
    })
}
""",
    # Bug 4b: reassigned and branch-initialized closure locals
    """
fn apply(item: Item, mut cb: mut fn()) -> i64 {
    cb()
    return item.n
}
fn bad(mut cols: Vec[Item]) -> i64 {
    let mut cb: mut fn() = || {}
    cb = mut || { cols.push(Item { n: 1 }) }
    return apply(cols[0], mut cb)
}
""",
    """
fn apply(item: Item, mut cb: mut fn()) -> i64 {
    cb()
    return item.n
}
fn bad(cond: bool, mut cols: Vec[Item]) -> i64 {
    let mut cb: mut fn() = if cond { || {} } else { mut || { cols.push(Item { n: 1 }) } }
    return apply(cols[0], mut cb)
}
""",
    """
fn use_pair(item: Item, n: i64) -> i64 { return item.n + n }
fn bad(mut cols: Vec[Item]) -> i64 {
    let mut cb: mut fn() = || {}
    cb = mut || { cols.push(Item { n: 1 }) }
    return use_pair(cols[0], { cb(); 1 })
}
""",
    # Bug 4c: []mut T field assignment inside closure marks outer local by_mut
    """
struct Holder { buf: []mut Large, p1: i64, p2: i64 }
fn apply_mut(item: Large, mut cb: mut fn()) -> i64 {
    cb()
    return item.a
}
fn bad(h: Holder) -> i64 {
    return apply_mut(h.buf[0], mut || { h.buf[0].a = 99 })
}
""",
    """
struct Holder { buf: []mut Large, p1: i64, p2: i64 }
fn apply_ro(item: Large, cb: fn()) -> i64 {
    cb()
    return item.a
}
fn bad(h: Holder) -> i64 {
    return apply_ro(h.buf[0], mut || { h.buf[0].a = 99 })
}
""",
    # Bug 5: closure capturing struct containing []mut T
    """
struct Holder { buf: []mut Large, p1: i64, p2: i64 }
fn write_holder(h: Holder) { h.buf[0].a = 99 }
fn apply_ro(item: Large, cb: fn()) -> i64 {
    cb()
    return item.a
}
fn bad(h: Holder) -> i64 {
    return apply_ro(h.buf[0], mut || { write_holder(h) })
}
""",
    # R3 Blocker 2: if let / while let unwrap of closure local
    """
fn apply(item: Item, mut cb: mut fn()) -> i64 {
    cb()
    return item.n
}
fn bad(mut cols: Vec[Item]) -> i64 {
    let opt: Option[mut fn()] = Some(mut || { cols.push(Item { n: 1 }) })
    if let Some(mut cb) = opt {
        return apply(cols[0], mut cb)
    }
    return 0
}
""",
    """
fn apply(item: Item, mut cb: mut fn()) -> i64 {
    cb()
    return item.n
}
fn bad(mut cols: Vec[Item]) -> i64 {
    let opt: Option[mut fn()] = Some(mut || { cols.push(Item { n: 1 }) })
    while let Some(mut cb) = opt {
        return apply(cols[0], mut cb)
    }
    return 0
}
""",
])
def test_closure_and_indirect_call_overlap(kova, program):
    errors = kova.diagnostics(kova.source("closure_conflict.kova", TYPES + program))
    assert any(d["code"] == "E0944" and "CALLBACK_ARGUMENT_LOAN" in d["message"]
               and "borrowed as a place argument in the same call" in d["message"]
               for d in errors), errors


def test_dynamic_subslice_vs_subslice_overlap(kova):
    program = """
fn take_two(a: []mut Large, b: []mut Large) -> i64 {
    a[0].a = 99
    return b[0].a
}
fn bad(sl: []mut Large, k: i64, n: i64) -> i64 {
    return take_two(sl[..n], sl[k..2])
}
"""
    errors = kova.diagnostics(kova.source("subslice_conflict.kova", TYPES + program))
    assert any(d["code"] == "E0944" and "overlapping exclusive `mut` arguments" in d["message"]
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


@pytest.mark.parametrize("fields", ["a: i64", "a: i64, b: i64, c: i64"])
def test_copy_snapshot_before_sibling_effect(kova, fields):
    program = f"struct P {{ {fields} }}\n" + """
fn change(mut x: P) -> i64 { x.a = 9; return 0 }
fn observe(before: P, n: i64) -> i64 { return before.a }
fn probe(mut x: P) -> i64 { return observe(x, change(mut x)) }
fn disjoint(x: P, mut y: P) -> i64 { return observe(x, change(mut y)) }
"""
    kova.run("check", kova.source("copy_snapshot.kova", program))


def test_owned_copy_arguments(kova):
    run_program(kova, """
struct Batch { cols: Vec[Large] }
enum Tri[T] { Empty, Full(T, T, T) }

impl Vec[Large] {
    fn push_from(mut self, item: Large) -> i64 {
        self[0] = Large { a: 9, b: 0, c: 0 }
        return item.a
    }
}
fn update(mut cols: Vec[Large], item: Large) -> i64 {
    cols[0] = Large { a: 11, b: 0, c: 0 }
    return item.a
}
fn project(mut batch: Batch, i: i64) -> i64 {
    return update(mut batch.cols, batch.cols[i])
}
fn replace(item: Tri[i64], mut cols: Vec[Tri[i64]]) -> i64 {
    cols[0] = Tri[i64].Empty
    return match item { Tri.Full(a, b, c) => a + b + c, Tri.Empty => 0 }
}
fn main() -> i64 {
    let mut batch = Batch { cols: Vec[Large].new() }
    defer batch.cols.drop()
    batch.cols.push(Large { a: 7, b: 0, c: 0 })
    assert_eq(batch.cols.push_from(batch.cols[0]), 7)
    assert_eq(project(mut batch, 0), 9)
    assert_eq(batch.cols[0].a, 11)
    let mut cols = Vec[Tri[i64]].new()
    defer cols.drop()
    cols.push(Tri[i64].Full(10, 12, 20))
    assert_eq(replace(cols[0], mut cols), 42)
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
struct Holder { buf: []mut Large, p1: i64, p2: i64 }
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
    let k: i64 = 0
    let n: i64 = 3
    assert_eq(read_and_write(sl[2], sl[k..2]), 109)
    assert_eq(read_and_write(sl[0], sl[2..n]), 198)
    let mut vec_large = Vec[Large].new()
    defer vec_large.drop()
    vec_large.push(Large { a: 1, b: 2, c: 3 })
    vec_large.push(Large { a: 4, b: 5, c: 6 })
    vec_large.push(Large { a: 10, b: 11, c: 12 })
    let vsl = vec_large.as_mut_slice()
    assert_eq(read_and_write(vsl[2], vsl[0..2]), 109)
    let mut count: i64 = 10
    let (mut tag, ro_sl) = (count, vec_large.as_slice())
    assert_eq(read_with_len(ro_sl[0], inc(mut tag)), 110)
    let mut h = Holder { buf: vec_large.as_mut_slice(), p1: 0, p2: 0 }
    h.p1 = count
    assert_eq(read_with_len(h.buf[0], inc(mut count)), 110)
    return 0
}
""")
