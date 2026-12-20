"""Deadline observation cannot transfer a structured loan out of its scope."""

import pytest


SCOPE = """import std.task.{TaskMgr, CleanupDrain, scope, with_cancel_shield}
import std.time.{Deadline, Duration}
import std.sync.{Completion}

fn main() -> i64 {
    let workers = TaskMgr.isolated(2, 2)
    defer workers.destroy()
    let ready = Completion.create()
    defer ready.destroy()
    let release = Completion.create()
    defer release.destroy()
    let values: [2]i64 = [20, 22]
    let view = values[..]
    let outcome = scope[i64](workers, Deadline.none(), |group| {
        assert(group.spawn(move || {
            defer { println("child cleanup") }
            with_cancel_shield[void](Duration.from_ms(5000), || {
                ready.complete()
                assert(release.wait().is_ok())
                println(f"last read {view[0] + view[1]}")
            })
        }).is_ok())
        assert(ready.wait().is_ok())
        group.cancel()
        group.cancel()
        assert(workers.drain_until(Deadline.after(Duration.zero())) == Ok(CleanupDrain.Pending))
        assert(!group.poll())
        println("still pending")
        release.complete()
        return 1
    })
    assert(outcome.is_err())
    println("scope returned")
    assert(workers.drain_until(Deadline.none()) == Ok(CleanupDrain.Drained))
    return 42
}
"""


@pytest.mark.parametrize("opt", [0, 2])
def test_pending_does_not_release_a_loan(kova, opt):
    source = kova.source("pending.kova", SCOPE)
    result = kova.run("run", source, f"--opt={opt}", "--verify-llvm", status=42)
    assert result.stdout.splitlines() == [b"still pending", b"last read 42",
                                         b"child cleanup", b"scope returned"]


def test_ordinary_manager_cannot_take_a_loan(kova):
    source = kova.source("escape.kova", SCOPE.replace("group.spawn", "workers.spawn"))
    assert any(d["code"] == "E0712" for d in kova.diagnostics(source))
    assert b"E0712" in kova.run("build", source, status=1).stderr


def test_failure_report_and_drain_results_are_must_use(kova):
    source = kova.source("discard.kova", """import std.task.{TaskMgr}
import std.time.{Deadline}
fn main() {
    let manager = TaskMgr.local(1)
    manager.report_cleanup_failure(47)
    manager.drain_until(Deadline.none())
    manager.destroy_checked()
}
""")
    assert [d["line"] for d in kova.diagnostics(source) if d["code"] == "E0711"] == [5, 6, 7]


@pytest.mark.parametrize("opt", [0, 2])
def test_cleanup_report_can_run_in_stackless_task(kova, opt):
    source = kova.source("report.kova", """import std.task.{TaskMgr, DrainErr}
import std.time.{Deadline}

extern "C" fn keel_coro_yield()
extern "C" fn keel_sl_stats_spawned() -> i64

fn signal(manager: TaskMgr) {
    unsafe { keel_coro_yield() }
    assert(manager.report_cleanup_failure(42).is_ok())
}

fn main() {
    let manager = TaskMgr.isolated(2, 1)
    assert(manager.spawn(move || { signal(manager) }).is_ok())
    assert(manager.drain_until(Deadline.none()) == Err(DrainErr.Failed(42)))
    manager.destroy()
    assert_eq(unsafe { keel_sl_stats_spawned() }, 1)
}
""")
    kova.run("run", source, f"--opt={opt}", "--verify-llvm", "--coro-mode=stackless")
