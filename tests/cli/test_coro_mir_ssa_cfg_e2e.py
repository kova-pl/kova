"""End-to-end compile-and-run regressions for stackless coroutine bounds checks and inclusive loops."""

import pytest


SLICE_OOB_WRITE = """import std.collections.{Vec}
import std.task.{TaskMgr}
import std.time.{Deadline}

extern "C" fn keel_coro_yield()

fn write_oob_slice(idx: i64) -> i64 {
    let mut vec = Vec[i64].with_capacity(3)
    defer vec.drop()
    vec.push(1)
    vec.push(2)
    vec.push(3)
    let view = vec.as_mut_slice()
    unsafe { keel_coro_yield() }
    view[idx] = 99
    return view[0]
}

fn main() {
    let manager = TaskMgr.local(1)
    assert(manager.spawn(move || { let _ = write_oob_slice(3) }).is_ok())
    let _ = manager.drain_until(Deadline.none())
    manager.destroy()
}
"""


ARRAY_OOB_WRITE = """import std.task.{TaskMgr}
import std.time.{Deadline}

extern "C" fn keel_coro_yield()

fn write_oob_array(idx: i64) -> i64 {
    let mut arr: [3]i64 = [1, 2, 3]
    unsafe { keel_coro_yield() }
    arr[idx] = 99
    return arr[0]
}

fn main() {
    let manager = TaskMgr.local(1)
    assert(manager.spawn(move || { let _ = write_oob_array(3) }).is_ok())
    let _ = manager.drain_until(Deadline.none())
    manager.destroy()
}
"""


INCLUSIVE_U8_MAX_LOOP = """import std.task.{TaskMgr}
import std.time.{Deadline}

extern "C" fn keel_coro_yield()

fn count_u8_inclusive() -> i64 {
    let mut count: i64 = 0
    let mut sum: i64 = 0
    for i in 250u8..=255u8 {
        unsafe { keel_coro_yield() }
        count += 1
        sum += builtin.to[i64](i)
    }
    assert_eq(count, 6)
    assert_eq(sum, 1515)
    println(f"ok {count} {sum}")
    return sum
}

fn main() {
    let manager = TaskMgr.local(1)
    assert(manager.spawn(move || { let _ = count_u8_inclusive() }).is_ok())
    let _ = manager.drain_until(Deadline.none())
    manager.destroy()
}
"""


@pytest.mark.parametrize("opt", [0, 2])
def test_stackless_coro_slice_oob_write_traps_safely(kova, opt):
    source = kova.source("coro_slice_oob_write.kova", SLICE_OOB_WRITE)
    result = kova.run(
        "run", source, f"--opt={opt}", "--verify-llvm", "--coro-mode=stackless", status=101
    )
    assert b"slice index out of bounds" in result.stderr


@pytest.mark.parametrize("opt", [0, 2])
def test_stackless_coro_array_oob_write_traps_safely(kova, opt):
    source = kova.source("coro_array_oob_write.kova", ARRAY_OOB_WRITE)
    result = kova.run(
        "run", source, f"--opt={opt}", "--verify-llvm", "--coro-mode=stackless", status=101
    )
    assert b"fixed array index is out of bounds" in result.stderr


@pytest.mark.parametrize("opt", [0, 2])
def test_stackless_coro_inclusive_u8_max_loop_terminates(kova, opt):
    source = kova.source("coro_inclusive_u8_max.kova", INCLUSIVE_U8_MAX_LOOP)
    result = kova.run(
        "run", source, f"--opt={opt}", "--verify-llvm", "--coro-mode=stackless", status=0
    )
    assert result.stdout.splitlines() == [b"ok 6 1515"]
