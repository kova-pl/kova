"""Public sync handles share controlled state, never copied collection owners."""


def test_oneshot_one_winner_and_close(kova):
    src = kova.source("shot.kova", """import std.sync.{Oneshot, Mutex}
import std.task.{TaskMgr, TaskScope}
import std.time.{Deadline}
fn main() {
    let manager = TaskMgr.isolated(2, 8)
    defer manager.destroy()
    let scope = TaskScope.new(manager, Deadline.none())
    defer scope.destroy()
    let winners = Mutex[i64].new(0)
    defer winners.destroy()
    let shot = Oneshot[i64].new()
    defer shot.destroy()
    for _ in 0..8 {
        assert(scope.spawn(move || {
            if shot.send(42).is_ok() {
                let _ = winners.update(|n| { return n + 1 })
            }
        }).is_ok())
    }
    assert(scope.join().is_ok())
    assert_eq(winners.get(), 1)
    assert_eq(shot.try_recv(), Some(42))
    assert(shot.try_recv().is_none())
    assert(shot.send(99).is_err())
    let closed = Oneshot[i64].new()
    defer closed.destroy()
    closed.close()
    assert(closed.send(1).is_err())
    assert(closed.recv().is_err())
}
""")
    kova.run("run", src, "--verify-llvm", "--sanitize=mem")


def test_watch_and_single_flight_storage_reuse(kova):
    src = kova.source("flight.kova", """import std.sync.{Watch, SingleFlight}
fn main() {
    let watch = Watch[i64].new(0)
    defer watch.destroy()
    let requests = SingleFlight[i64].new()
    defer requests.destroy()
    for i in 0..100 {
        let call = requests.do_call("key", || { return i })
        assert(!call.shared)
        assert_eq(call.value, i)
        assert_eq(watch.send(call.value), i + 1)
        assert_eq(watch.borrow(), i)
    }
    assert_eq(requests.waiter_count(), 0)
    assert_eq(requests.in_flight_count(), 0)
}
""")
    kova.run("run", src, "--verify-llvm", "--sanitize=mem")
