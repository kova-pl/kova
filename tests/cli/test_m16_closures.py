"""M16 Track C1 (M14.1-M14.4): Orthogonal closure capture vs callability,
repeatable read-only `@unique` move closures, `mut fn(...)` exclusive closures
with static/runtime reentrancy safety, and `once fn(...)` consuming closures.
"""

import pytest


TICKET_HEADER = """@unique
struct Ticket { id: i64 }
impl Drop for Ticket {
    fn drop(move self) { println(f"drop {self.id}") }
}
fn invoke[J](move job: J) { job() }
fn invoke_twice[J](move job: J) { job(); job() }
"""


def test_m14_2_repeatable_readonly_unique_move_closure(kova):
    source = kova.source("m14_2_repeat.kova", TICKET_HEADER + """
fn main() {
    let a = Ticket { id: 10 }
    let read = move || -> i64 {
        println(f"read {a.id}")
        return a.id
    }
    assert_eq(read(), 10)
    assert_eq(read(), 10)
    assert_eq(read(), 10)

    let b = Ticket { id: 20 }
    let early = move |skip: bool| -> i64 {
        if skip { return 0 }
        println(f"body {b.id}")
        return b.id
    }
    assert_eq(early(true), 0)
    assert_eq(early(false), 20)
    assert_eq(early(true), 0)

    let c = Ticket { id: 30 }
    let transferred = move || { println(f"gen {c.id}") }
    invoke_twice(move transferred)

    let d = Ticket { id: 40 }
    let inner = move || { println(f"nested {d.id}") }
    let outer = move || { inner(); inner() }
    outer()
    outer()
}
""")
    result = kova.run("run", "--verify-llvm", "--sanitize=mem", source)
    assert result.stdout.decode().splitlines() == [
        "read 10", "read 10", "read 10",
        "body 20",
        "gen 30", "gen 30", "drop 30",
        "nested 40", "nested 40", "nested 40", "nested 40",
        "drop 40", "drop 20", "drop 10",
    ]


@pytest.mark.parametrize("body, code", [
    ("let g = move || { a.drop() }\n    g()\n    g()", "E0208"),
    ("let h = move || -> Ticket { return move a }\n    let x = h()\n    x.drop()\n    let y = h()\n    y.drop()", "E0208"),
    ("let early = move |stop: bool| { if stop { return }; a.drop() }\n    early(true)\n    early(false)", "E0208"),
    ("let f = move || { println(f\"read {a.id}\") }\n    invoke(move f)\n    f()", "E0208"),
    ("let f = move || { println(f\"read {a.id}\") }\n    a.drop()", "E0208"),
    ("let f = move || { println(f\"read {a.id}\") }\n    let copy = f", "E0713"),
    ("let f = move || { println(f\"read {a.id}\") }\n    repeat(move f)", "E0713"),
    ("let f = move || { println(f\"read {a.id}\") }\n    let g = move || { f() }\n    let h = move || { a.drop() }", "E0208"),
])
def test_m14_2_consuming_and_ownership_rejections(kova, body, code):
    source = kova.source("m14_2_invalid.kova", TICKET_HEADER + """
fn repeat(job: fn()) { job(); job() }
fn main() {
    let a = Ticket { id: 1 }
    """ + body + """
}
""")
    errors = kova.diagnostics(source)
    assert code in {error["code"] for error in errors}, errors


def test_m14_3_mut_exclusive_closure_stateful_and_repeatable(kova):
    source = kova.source("m14_3_mut.kova", """
fn apply_twice(mut cb: mut fn(i64) -> i64, x: i64) -> i64 {
    let first = cb(x)
    return cb(first)
}
fn add_one(x: i64) -> i64 { return x + 1 }
fn main() {
    let mut count: i64 = 0
    let mut bump: mut fn(i64) -> i64 = mut |delta: i64| -> i64 {
        count += delta
        return count
    }
    assert_eq(bump(3), 3)
    assert_eq(bump(7), 10)
    assert_eq(apply_twice(mut bump, 5), 30)
    assert_eq(bump(2), 32)

    let mut zero_cap: mut fn() -> i64 = || -> i64 { return 99 }
    assert_eq(zero_cap(), 99)
    assert_eq(zero_cap(), 99)

    let mut promoted: mut fn(i64) -> i64 = add_one
    assert_eq(apply_twice(mut promoted, 10), 12)
    println("mut_ok")
}
""")
    result = kova.run("run", "--verify-llvm", "--sanitize=mem", source)
    assert result.stdout.decode().splitlines() == ["mut_ok"]


@pytest.mark.parametrize("snippet, code", [
    ("""let mut count: i64 = 0
    let imm: mut fn() -> i64 = mut || -> i64 { count += 1; return count }
    let _ = imm()""", "E0203"),
    ("""let mut count: i64 = 0
    let mut bump: mut fn() -> i64 = mut || -> i64 { count += 1; return count }
    let alias = bump""", "E0713"),
    ("""let mut count: i64 = 0
    let mut bump: mut fn() -> i64 = mut || -> i64 { count += 1; return count }
    let shared: fn() -> i64 = move bump""", "E0202"),
    ("""let mut count: i64 = 0
    let mut cb: mut fn(fn()) = mut |trigger: fn()| { count += 1; trigger() }
    cb(|| { let _ = cb })""", "E0943"),
    ("""let mut count: i64 = 0
    let mut bump: mut fn() -> i64 = mut || -> i64 { count += 1; return count }
    both(mut bump, mut bump)""", "E0909"),
])
def test_m14_3_mut_exclusive_static_rejections(kova, snippet, code):
    source = kova.source("m14_3_invalid.kova", """
fn both(mut a: mut fn() -> i64, mut b: mut fn() -> i64) -> i64 {
    return a() + b()
}
fn main() {
    """ + snippet + """
}
""")
    errors = kova.diagnostics(source)
    codes = {error["code"] for error in errors}
    if code == "E0909":
        assert codes & {"E0909", "E0943", "E0712"}, errors
    else:
        assert code in codes, errors


def test_m14_3_mut_exclusive_runtime_reentrancy_trap(kova):
    source = kova.source("m14_3_reenter_runtime.kova", """
struct Host {
    depth: i64,
    cb: @no_suspend mut fn(*mut Host),
}
extern "C" fn malloc(n: i64) -> i64
extern "C" fn free(p: i64)
fn main() {
    let mut count: i64 = 0
    let raw = unsafe { malloc(builtin.size_of[Host]()) }
    defer unsafe { free(raw) }
    let p = unsafe { ptr.from_addr[*mut Host](builtin.lossy_to[usize](raw)) }
    let mut f: @no_suspend mut fn(*mut Host) = move mut |q: *mut Host| {
        count += 1
        unsafe {
            let d = (*q).depth
            if d == 0 {
                ((*q).cb)(q)
            }
        }
    }
    unsafe {
        *p = Host { depth: 0, cb: move f }
        ((*p).cb)(p)
    }
}
""")
    result = kova.run("run", source, status=None)
    assert result.returncode != 0, result.stdout.decode() + result.stderr.decode()
    combined = (result.stdout + result.stderr).decode(errors="replace")
    assert "reentrant invocation of exclusive mut closure" in combined, combined


def test_m14_4_once_fn_single_call_and_move_out(kova):
    source = kova.source("m14_4_once.kova", TICKET_HEADER + """
fn run_once_ticket(move cb: once fn() -> Ticket) -> Ticket {
    return cb()
}
fn run_once_void(move cb: once fn()) {
    cb()
}
fn run_once_i64(move cb: once fn(i64) -> i64, x: i64) -> i64 {
    return cb(x)
}
fn main() {
    let t1 = Ticket { id: 1 }
    let cb1: once fn() -> Ticket = move || -> Ticket { return move t1 }
    let out1 = cb1()
    println(f"got {out1.id}")
    out1.drop()

    let t2 = Ticket { id: 2 }
    let out2 = run_once_ticket(move || -> Ticket { return move t2 })
    println(f"got {out2.id}")
    out2.drop()

    let t3 = Ticket { id: 3 }
    let concrete_consume = move || -> Ticket { return move t3 }
    let out3 = run_once_ticket(move concrete_consume)
    println(f"got {out3.id}")
    out3.drop()

    let t4 = Ticket { id: 4 }
    let concrete_read = move || { println(f"read_once {t4.id}") }
    run_once_void(move concrete_read)

    let shared: fn(i64) -> i64 = |x: i64| -> i64 { return x * 3 }
    assert_eq(run_once_i64(shared, 7), 21)
}
""")
    result = kova.run("run", "--verify-llvm", "--sanitize=mem", source)
    assert result.stdout.decode().splitlines() == [
        "got 1", "drop 1",
        "got 2", "drop 2",
        "got 3", "drop 3",
        "read_once 4", "drop 4",
    ]


@pytest.mark.parametrize("extra_fn, snippet, code", [
    ("", """let t = Ticket { id: 1 }
    let cb: once fn() = move || { t.drop() }
    cb()
    cb()""", "E0208"),
    ("", """let t = Ticket { id: 1 }
    let cb: once fn() = move || { t.drop() }
    let g = cb
    cb()""", "E0713"),
    ("", """let t = Ticket { id: 1 }
    let cb: once fn() = move || { t.drop() }""", "E0709"),
    ("", """let t = Ticket { id: 1 }
    let cb: once fn() = move || { t.drop() }
    let shared: fn() = move cb""", "E0202"),
    ("", """let t = Ticket { id: 1 }
    let cb: once fn() = move || { t.drop() }
    let mut excl: mut fn() = move cb""", "E0202"),
    ("fn borrow_once(cb: once fn()) { cb() }", """let t = Ticket { id: 1 }
    let cb: once fn() = move || { t.drop() }
    borrow_once(cb)
    cb()""", "E0713"),
])
def test_m14_4_once_fn_rejections(kova, extra_fn, snippet, code):
    source = kova.source("m14_4_invalid.kova", TICKET_HEADER + "\n" + extra_fn + """
fn main() {
    """ + snippet + """
}
""")
    errors = kova.diagnostics(source)
    assert code in {error["code"] for error in errors}, errors


def test_m14_4_generic_send_closure_transfer(kova):
    source = kova.source("m14_4_send.kova", TICKET_HEADER + """
fn submit[T: Send](move value: T) {
    value()
}
fn main() {
    let t1 = Ticket { id: 77 }
    let consume_job = move || { t1.drop() }
    submit(move consume_job)

    let t2 = Ticket { id: 88 }
    let read_job = move || { println(f"send_read {t2.id}") }
    submit(move read_job)
}
""")
    result = kova.run("run", "--verify-llvm", "--sanitize=mem", source)
    assert result.stdout.decode().splitlines() == [
        "drop 77",
        "send_read 88",
        "drop 88",
    ]


def test_m14_4_generic_send_rejects_thread_bound_closure(kova):
    source = kova.source("m14_4_send_reject.kova", """
@thread_bound
@unique
struct LocalOnly { id: i64 }
impl Drop for LocalOnly {
    fn drop(move self) {}
}
fn submit[T: Send](move value: T) {
    value()
}
fn main() {
    let local = LocalOnly { id: 1 }
    let job = move || { local.drop() }
    submit(move job)
}
""")
    errors = kova.diagnostics(source)
    assert any("Send" in e["message"] for e in errors), errors
