"""A concrete callback owns its moved resources until invoked or destroyed."""

import pytest


HEADER = """
@unique
struct Ticket { id: i64 }
impl Drop for Ticket {
    fn drop(move self) { println(f"drop {self.id}") }
}
fn invoke[J](move job: J) { job() }
fn skip[J](move job: J) {}
"""


def test_drop_and_invoke(kova):
    source = kova.source("ownership.kova", HEADER + """
fn main() {
    let a = Ticket { id: 1 }
    let unused = move || { println(f"unreachable {a.id}") }
    let b = Ticket { id: 2 }
    let f = move || { println(f"run {b.id}") }
    f()
    let c = Ticket { id: 3 }
    let g = move || { c.drop() }
    invoke(move g)
    let d = Ticket { id: 4 }
    let h = move || { d.drop() }
    skip(move h)
    let n = 5
    let repeat = move || { println(f"again {n}") }
    repeat()
    repeat()
}
""")
    result = kova.run("run", "--verify-llvm", "--sanitize=mem", source)
    assert result.stdout.decode().splitlines() == [
        "run 2", "drop 2", "drop 3", "drop 4", "again 5", "again 5", "drop 1",
    ]


def test_conditional_and_nested_cleanup(kova):
    source = kova.source("nested.kova", HEADER + """
fn main() {
    let a = Ticket { id: 1 }
    let early = move |stop: bool| {
        if stop { return }
        a.drop()
    }
    early(true)
    let b = Ticket { id: 2 }
    let outer = move || {
        let inner = move || { defer println(f"defer {b.id}") }
        inner()
    }
    outer()
    let c = Ticket { id: 3 }
    let take = move || c
    let received = take()
    println("returned")
    received.drop()
}
""")
    result = kova.run("run", "--verify-llvm", "--sanitize=mem", source)
    assert result.stdout.decode().splitlines() == ["drop 1", "defer 2", "drop 2", "returned", "drop 3"]


@pytest.mark.parametrize("use, code", [
    ("f(); f()", "E0208"),
    ("f(); invoke(move f)", "E0208"),
    ("invoke(move f); f()", "E0208"),
    ("a.drop()", "E0208"),
    ("let copy = f", "E0713"),
    ("borrow(f)", "E0713"),
    ("repeat(move f)", "E0713"),
])
def test_unique_call_rejections(kova, use, code):
    source = kova.source("invalid.kova", HEADER + """
fn borrow[J](job: J) { job() }
fn repeat(job: fn()) { job(); job() }
fn main() {
    let a = Ticket { id: 1 }
    let f = move || { println(f"run {a.id}") }
    """ + use + """
}
""")
    errors = kova.diagnostics(source)
    assert code in {error["code"] for error in errors}, errors


def test_fallible_argument_keeps_receiver_armed(kova):
    source = kova.source("argument.kova", HEADER + """
fn fail() -> Result[i64, i64] { return Err(7) }
fn run() -> Result[i64, i64] {
    let ticket = Ticket { id: 12 }
    let job = move |n: i64| { println(f"unexpected {n}"); ticket.drop() }
    job(fail()?)
    return Ok(0)
}
fn main() {
    let _ = run() catch { println("caught"); 0 }
}
""")
    result = kova.run("run", "--verify-llvm", "--sanitize=mem", source)
    assert result.stdout.decode().splitlines() == ["drop 12", "caught"]
