"""Subprocess regression for SingleFlight leader trap unwind cleanup and key isolation.

Note: std.err.isolate requires `@no_suspend fn() -> T`, whereas SingleFlight.do_call
accepts a potentially suspending closure and parks followers on a semaphore, so leader
trap unwind verification is exercised in a subprocess via `kova run`.
"""


def test_singleflight_leader_trap_unwinds_cleanly_preserving_other_keys(kova):
    src = kova.source("singleflight_leader_trap.kova", """package singleflight_leader_trap

import std.sync.{Completion, Mutex, Semaphore, SingleFlight}
import std.task.{TaskMgr, TaskScope, monotonic_now_ns}
import std.time.{Deadline}

fn main() -> i64 {
    let flight = SingleFlight[i64].new()
    defer flight.destroy()

    let started_a = Completion.create()
    defer started_a.destroy()
    let release_a = Semaphore.create(0)
    defer release_a.destroy()
    let leader_a_val = Mutex[i64].create(-1)
    defer leader_a_val.destroy()
    let follower_a_val = Mutex[i64].create(-1)
    defer follower_a_val.destroy()

    let manager = TaskMgr.isolated(4, 16)
    defer manager.destroy()
    let scope = TaskScope.new(manager, Deadline.none())
    defer scope.destroy()

    assert(scope.spawn(move || {
        let res = flight.do_call("key-a", move || -> i64 {
            started_a.complete()
            release_a.acquire()
            return 4201
        })
        leader_a_val.set(res.value)
    }).is_ok())

    assert(started_a.wait().is_ok())

    assert(scope.spawn(move || {
        let res = flight.do_call("key-a", || -> i64 { return -999 })
        follower_a_val.set(res.value)
    }).is_ok())

    let wait_deadline = monotonic_now_ns() + 3000000000
    while flight.waiter_count() < 1 && monotonic_now_ns() < wait_deadline {}
    assert_eq(flight.in_flight_count(), 1)
    assert_eq(flight.waiter_count(), 1)

    defer {
        // After key-b traps and unwinds finish_entry, key-a and its follower must remain intact.
        assert_eq(flight.in_flight_count(), 1)
        assert_eq(flight.waiter_count(), 1)
        release_a.release()
        assert(scope.join().is_ok())
        assert_eq(leader_a_val.get(), 4201)
        assert_eq(follower_a_val.get(), 4201)
        assert_eq(flight.in_flight_count(), 0)
        assert_eq(flight.waiter_count(), 0)
        let recovered = flight.do_call("key-b", || -> i64 { return 9001 })
        assert_eq(recovered.value, 9001)
        assert(!recovered.shared)
    }

    let _ = flight.do_call("key-b", || -> i64 {
        assert_msg(false, "singleflight-leader-b-trapped")
        return 0
    })
    return 0
}
""")
    result = kova.run("run", src, status=101)
    combined = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    assert "singleflight-leader-b-trapped" in combined, f"missing trap message in output: {combined}"
