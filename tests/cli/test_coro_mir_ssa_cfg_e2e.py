"""End-to-end compile-and-run regressions for stackless coroutine bounds checks and inclusive loops."""

from pathlib import Path
import pytest


_SHARED_LOCK_PATH = Path(__file__).resolve().parents[2] / "runtime" / "sync" / "shared_lock.kova"
_TRAP_WITH_STRING_DECL = next(
    line.strip()
    for line in _SHARED_LOCK_PATH.read_text(encoding="utf-8").splitlines()
    if line.strip().startswith('extern "C" fn ')
    and "_trap_with_kind(kind: i32, message: String)" in line
)


SLICE_OOB_WRITE = """import std.collections.{Vec}
import std.sync.{Completion}
import std.task.{TaskMgr}
import std.time.{Deadline}

fn write_oob_slice(idx: i64) -> i64 {
    let mut vec = Vec[i64].with_capacity(3)
    defer vec.drop()
    vec.push(1)
    vec.push(2)
    vec.push(3)
    let view = vec.as_mut_slice()
    let gate = Completion.create()
    defer gate.destroy()
    gate.complete()
    let _ = gate.wait()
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


SLICE_OOB_WRITE_WITH_STRING_TRAP_DECL = f"""import std.collections.{{Vec}}
import std.sync.{{Completion}}
import std.task.{{TaskMgr}}
import std.time.{{Deadline}}

{_TRAP_WITH_STRING_DECL}

fn write_oob_slice_with_str_trap(idx: i64) -> i64 {{
    let mut vec = Vec[i64].with_capacity(3)
    defer vec.drop()
    vec.push(1)
    vec.push(2)
    vec.push(3)
    let view = vec.as_mut_slice()
    let gate = Completion.create()
    defer gate.destroy()
    gate.complete()
    let _ = gate.wait()
    view[idx] = 99
    return view[0]
}}

fn main() {{
    let manager = TaskMgr.local(1)
    assert(manager.spawn(move || {{ let _ = write_oob_slice_with_str_trap(3) }}).is_ok())
    let _ = manager.drain_until(Deadline.none())
    manager.destroy()
}}
"""


ARRAY_OOB_WRITE = """import std.sync.{Completion}
import std.task.{TaskMgr}
import std.time.{Deadline}

fn write_oob_array(idx: i64) -> i64 {
    let mut arr: [3]i64 = [1, 2, 3]
    let gate = Completion.create()
    defer gate.destroy()
    gate.complete()
    let _ = gate.wait()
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


INCLUSIVE_U8_MAX_LOOP = """import std.sync.{Completion}
import std.task.{TaskMgr}
import std.time.{Deadline}

fn count_u8_inclusive() -> i64 {
    let mut count: i64 = 0
    let mut sum: i64 = 0
    let gate = Completion.create()
    defer gate.destroy()
    gate.complete()
    for i in 250u8..=255u8 {
        let _ = gate.wait()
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


SLICE_U128_OOB_WRITE = """import std.collections.{Vec}
import std.sync.{Completion}
import std.task.{TaskMgr}
import std.time.{Deadline}

fn write_oob_u128(idx: u128) -> i64 {
    let mut vec = Vec[i64].with_capacity(3)
    defer vec.drop()
    vec.push(1)
    vec.push(2)
    vec.push(3)
    let view = vec.as_mut_slice()
    let gate = Completion.create()
    defer gate.destroy()
    gate.complete()
    let _ = gate.wait()
    view[idx] = 99
    return view[0]
}

fn main() {
    let manager = TaskMgr.local(1)
    let huge: u128 = (1u128 << 64) + 1u128
    assert(manager.spawn(move || { let _ = write_oob_u128(huge) }).is_ok())
    let _ = manager.drain_until(Deadline.none())
    manager.destroy()
}
"""


ARRAY_I128_OOB_WRITE = """import std.sync.{Completion}
import std.task.{TaskMgr}
import std.time.{Deadline}

fn write_oob_array_i128(idx: i128) -> i64 {
    let mut arr = [10, 20, 30]
    let gate = Completion.create()
    defer gate.destroy()
    gate.complete()
    let _ = gate.wait()
    arr[idx] = 99
    return arr[0]
}

fn main() {
    let manager = TaskMgr.local(1)
    let neg_wrap: i128 = -(1i128 << 64) + 1i128
    assert(manager.spawn(move || { let _ = write_oob_array_i128(neg_wrap) }).is_ok())
    let _ = manager.drain_until(Deadline.none())
    manager.destroy()
}
"""


NON_MUT_ARG_ORDER_ACROSS_BOUNDS_SPLIT = """import std.collections.{Vec}
import std.sync.{Completion}
import std.task.{TaskMgr}
import std.time.{Deadline}

fn bump_and_idx(mut x: i64) -> i64 {
    x = 99
    return 1
}

fn check_arg_order(pre_x: i64, mut slot: i64) -> i64 {
    slot = pre_x + 5
    return pre_x
}

fn run_order_check() -> i64 {
    let mut vec = Vec[i64].with_capacity(3)
    defer vec.drop()
    vec.push(0)
    vec.push(0)
    vec.push(0)
    let view = vec.as_mut_slice()
    let gate = Completion.create()
    defer gate.destroy()
    gate.complete()
    let _ = gate.wait()
    let mut x: i64 = 10
    let seen = check_arg_order(x, mut view[bump_and_idx(mut x)])
    assert_eq(seen, 10)
    assert_eq(x, 99)
    assert_eq(view[1], 15)
    println(f"ok {seen} {x} {view[1]}")
    return seen
}

fn main() {
    let manager = TaskMgr.local(1)
    assert(manager.spawn(move || { let _ = run_order_check() }).is_ok())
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
def test_stackless_coro_slice_oob_write_with_string_trap_decl(kova, opt):
    source = kova.source("coro_slice_oob_write_str_trap.kova", SLICE_OOB_WRITE_WITH_STRING_TRAP_DECL)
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


@pytest.mark.parametrize("opt", [0, 2])
def test_stackless_coro_u128_slice_oob_write_traps(kova, opt):
    source = kova.source("coro_u128_slice_oob.kova", SLICE_U128_OOB_WRITE)
    result = kova.run(
        "run", source, f"--opt={opt}", "--verify-llvm", "--coro-mode=stackless", status=101
    )
    assert b"slice index out of bounds" in result.stderr


@pytest.mark.parametrize("opt", [0, 2])
def test_stackless_coro_i128_array_oob_write_traps(kova, opt):
    source = kova.source("coro_i128_array_oob.kova", ARRAY_I128_OOB_WRITE)
    result = kova.run(
        "run", source, f"--opt={opt}", "--verify-llvm", "--coro-mode=stackless", status=101
    )
    assert b"fixed array index is out of bounds" in result.stderr


@pytest.mark.parametrize("opt", [0, 2])
def test_stackless_coro_non_mut_arg_preserves_pre_mutation_val(kova, opt):
    source = kova.source("coro_non_mut_arg_order.kova", NON_MUT_ARG_ORDER_ACROSS_BOUNDS_SPLIT)
    result = kova.run(
        "run", source, f"--opt={opt}", "--verify-llvm", "--coro-mode=stackless", status=0
    )
    assert result.stdout.splitlines() == [b"ok 10 99 15"]
