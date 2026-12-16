"""Passing a named consuming environment never erases it into a thin fn."""
import pytest

PROGRAM = """
import std.task.{TaskMgr, TaskScope}
import std.time.{Deadline}

@unique
struct Ticket { id: i64 }
impl Drop for Ticket {
    fn drop(move self) { println(f"released {self.id}") }
}
fn main() {
    let mgr = TaskMgr.local(1)
    defer mgr.destroy()
    let scope = TaskScope.new(mgr, Deadline.none())
    defer scope.destroy()

    let one = Ticket { id: 1 }
    let admitted = move || { println(f"run {one.id}") }
    assert(mgr.spawn(move admitted).is_ok())
    let two = Ticket { id: 2 }
    let rejected = move || { println(f"unexpected {two.id}") }
    assert(scope.spawn(move rejected).is_err())
    assert(mgr.join(Deadline.none()))

    let three = Ticket { id: 3 }
    let reserved = move || { three.drop() }
    let permit = scope.try_spawn_permit[Ticket]() catch { assert(false); return }
    permit.spawn_with_permit(move reserved)
    assert(mgr.join(Deadline.none()))
    assert(scope.join().is_ok())
}
"""


def test_named_direct_and_permit_transfer(kova):
    source = kova.source("main.kova", PROGRAM)
    result = kova.run("run", source, "--verify-llvm", "--sanitize=mem")
    assert result.stdout.splitlines() == [
        b"released 2", b"run 1", b"released 1", b"released 3"
    ]


@pytest.mark.parametrize("name", ["admitted", "rejected", "reserved"])
def test_named_transfers_consume_once(kova, name):
    source = PROGRAM.replace("assert(scope.join", f"{name}()\n    assert(scope.join")
    errors = kova.diagnostics(kova.source("invalid.kova", source))
    assert {error["code"] for error in errors} == {"E0208"}, errors


def test_named_capture_still_requires_send(kova):
    source = kova.source("local.kova", """
import std.task.{TaskMgr}
@unique
struct Ticket { raw: *mut void }
impl Drop for Ticket { fn drop(move self) {} }
fn submit(mgr: TaskMgr, raw: *mut void) {
    let item = Ticket { raw: raw }
    let job = move || { item.drop() }
    assert(mgr.spawn(move job).is_ok())
}
fn main() {}
""")
    errors = kova.diagnostics(source)
    assert {error["code"] for error in errors} == {"E0905"}, errors
