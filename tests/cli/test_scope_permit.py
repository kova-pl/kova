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
