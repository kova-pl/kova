"""A pending user permit may not make its own scope drain wait forever."""

HEADER = """import std.task.{TaskMgr, TaskScope, SpawnErr}
import std.time.{Deadline}
fn main() {
    let mgr = TaskMgr.local(1)
    defer mgr.destroy()
    let tasks = TaskScope.new(mgr, Deadline.none())
    defer tasks.destroy()
"""


def test_scope_join_retries_after_permit_release(kova):
    source = kova.source("pending.kova", HEADER + """
    let permit = tasks.try_spawn_permit[i64]() catch { assert(false); return }
    assert(!tasks.poll())
    assert(tasks.join() == Err(SpawnErr.UnresolvedPermit))
    permit.drop()
    assert(tasks.join().is_ok())
    assert(mgr.active() == 0)
}
""")
    kova.run("run", source, "--verify-llvm", "--sanitize=mem")


def test_scope_implicit_permit_release(kova):
    source = kova.source("local.kova", HEADER + """
    {
        let _abandoned = tasks.try_spawn_permit[i64]() catch { assert(false); return }
        assert(mgr.active() == 1)
    }
    assert(tasks.join().is_ok())
    assert(mgr.active() == 0)
}
""")
    kova.run("run", source, "--verify-llvm", "--sanitize=mem")


def test_scope_rejected_admission_keeps_payload(kova):
    source = kova.source("keep.kova", HEADER.replace("fn main()", """
@unique
struct Ticket { n: i64 }
impl Drop for Ticket { fn drop(move self) { println(f"release {self.n}") } }
fn main()""") + """
    let permit = tasks.try_spawn_permit[Ticket]() catch { assert(false); return }
    let ticket = Ticket { n: 17 }
    match tasks.try_spawn_permit[Ticket]() {
        Err(SpawnErr.Overloaded) => {},
        Err(_) => assert(false),
        Ok(move unexpected) => { unexpected.drop(); assert(false) },
    }
    assert_eq(ticket.n, 17)
    assert(tasks.join() == Err(SpawnErr.UnresolvedPermit))
    tasks.cancel()
    permit.spawn_with_permit(move || { println("unexpected run"); ticket.drop() })
    assert(mgr.join(Deadline.none()))
    assert(tasks.join() == Err(SpawnErr.Canceled))
}
""")
    result = kova.run("run", source, "--verify-llvm", "--sanitize=mem")
    assert result.stdout.splitlines() == [b"release 17"]


def test_scope_destruction_with_permit_is_diagnosed(kova):
    source = kova.source("dangling.kova", HEADER.replace("    defer tasks.destroy()", "") + """
    let permit = tasks.try_spawn_permit[i64]() catch { assert(false); return }
    tasks.destroy()
    permit.drop()
}
""")
    result = kova.run("run", source, "--verify-llvm", status=101)
    assert b"resolve TaskScope permits before destruction" in result.stderr
