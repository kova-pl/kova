"""Native worker public API, raw-call boundary and admission failure behavior."""
from pathlib import Path
import os
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()
PROGRAM = r"""
import std.task.native.{WorkerScope, native_workers, work_next, work_cancel, work_queue, work_destroy}
import rt.atomic.{atomic_fetch_add_u64}
import std.alloc.{Layout, SystemAllocator}

fn main() -> i64 {
    let entry: extern "C" fn(*mut void) -> void = |arg: *mut void| {
        let scope = unsafe { ptr_load[WorkerScope](builtin.lossy_to[i64](builtin.addr(arg)), 0) }
        let next = work_next()
        let cancel = work_cancel()
        while true {
            let ticket = unsafe { next(scope.queue) }
            if ticket < 0 { break }
            let cell = scope.context + ticket * 8
            assert_eq(atomic_fetch_add_u64(builtin.lossy_to[usize](cell), 1), 0)
            if ticket == 31 && unsafe { ptr_load[i64](scope.context + 512 * 8, 0) } != 0 {
                unsafe { cancel(scope.queue) }
                assert_eq(unsafe { next(scope.queue) }, -1)
            }
        }
        // This is the last operation in the worker. A successful join must
        // make each slot visible, even when admission failed partway through.
        unsafe { ptr_store[i64](scope.context + (513 + scope.index) * 8, 0, 1) }
    }
    let run = native_workers()
    assert(!unsafe { run(-1, 1, 0, entry) })
    assert(!unsafe { run(1, 0, 0, entry) })
    assert(!unsafe { run(9223372036854775807, 9223372036854775807, 0, entry) })
    assert(unsafe { run(0, 1, 0, entry) })
    let mut allocator = SystemAllocator.new()
    let layout = Layout { size: 521 * 8, align: 8 }
    let buffer = allocator.alloc(layout) catch { return 1 }
    defer allocator.free(buffer, layout)
    for round in 0..16 {
        for i in 0..521 { unsafe { ptr_store[i64](buffer + 8 * i, 0, 0) } }
        let cancel = round % 2
        unsafe { ptr_store[i64](buffer + 512 * 8, 0, cancel) }
        let count = if round == 0 { 3 } else { 512 }
        assert(unsafe { run(count, 8, buffer, entry) })
        let mut missing = false
        for i in 0..512 {
            let actual = unsafe { ptr_load[i64](buffer + i * 8, 0) }
            if i >= count || missing { assert_eq(actual, 0) }
            else if actual == 0 {
                assert(cancel == 1 && i >= 32)
                missing = true
            } else { assert_eq(actual, 1) }
        }
        for i in 0..8 {
            let expected = if i < count { 1 } else { 0 }
            assert_eq(unsafe { ptr_load[i64](buffer + (513 + i) * 8, 0) }, expected)
        }
    }
    let queue = work_queue(1)
    assert(queue != 0)
    let next = work_next()
    let destroy = work_destroy()
    assert_eq(unsafe { next(queue) }, 0)
    assert_eq(unsafe { next(queue) }, -1)
    let stop = work_cancel()
    unsafe { stop(queue) }
    unsafe { destroy(queue) }
    return 0
}
"""


def compile_program(path, mode):
    result = subprocess.run([KOVA, mode, path], cwd=path.parent, capture_output=True,
                            text=True, timeout=120)
    return result.returncode, result.stderr + result.stdout


@pytest.mark.parametrize("failure", ["none", "odd", "all"])
def test_join_and_cancel(tmp_path, failure):
    source = tmp_path / "main.kova"
    text = PROGRAM
    if failure != "none":
        # Exercise the identical implementation outside std, injecting a
        # deterministic OS refusal without adding a runtime testing switch.
        pool = (ROOT / "std/task/native.kova").read_text()
        pool = pool.replace("package std.task.native", "package local_pool")
        condition = "true" if failure == "all" else "scope.index % 2 == 1"
        pool = pool.replace("if !keel_os_bounded_worker_start(", "if !probe_start(")
        pool += """
@io
fn probe_start(thread: *mut usize, entry: extern "C" fn(*mut void) -> void, arg: *mut void) -> bool {
    let scope = unsafe { ptr_load[WorkerScope](builtin.lossy_to[i64](builtin.addr(arg)), 0) }
    if CONDITION { return false }
    return unsafe { keel_os_bounded_worker_start(thread, entry, arg) }
}
""".replace("CONDITION", condition)
        assert pool.count("probe_start(") == 2
        (tmp_path / "local_pool.kova").write_text(pool)
        text = text.replace("std.task.native", "local_pool")
    source.write_text(text)
    rc, report = compile_program(source, "run")
    assert rc == 0, report


@pytest.mark.parametrize("call", ["run(0, 1, 0, entry)", "next(queue)", "stop(queue)", "destroy(queue)"])
def test_raw_operations_require_unsafe(tmp_path, call):
    source = tmp_path / "main.kova"
    text = PROGRAM.replace("unsafe { " + call + " }", call)
    assert text != PROGRAM
    source.write_text(text)
    rc, report = compile_program(source, "check")
    assert rc != 0 and "E0224" in report, report


@pytest.mark.parametrize("refuse_outer", [False, True])
def test_nested_batches_share_parent_thread(tmp_path, refuse_outer):
    source = tmp_path / "main.kova"
    text = r"""
import std.task.native.{WorkerScope, native_workers, work_next}
extern "C" fn kova_core_os_thread_id() -> u64

fn main() -> i64 {
    let outer: extern "C" fn(*mut void) -> void = |arg: *mut void| {
        let scope = unsafe { ptr_load[WorkerScope](builtin.lossy_to[i64](builtin.addr(arg)), 0) }
        let inner: extern "C" fn(*mut void) -> void = |child: *mut void| {
            let current = unsafe { ptr_load[WorkerScope](builtin.lossy_to[i64](builtin.addr(child)), 0) }
            assert_eq(current.context, builtin.lossy_to[i64](unsafe { kova_core_os_thread_id() }))
            let take = work_next()
            let mut count = 0
            while unsafe { take(current.queue) } >= 0 { count += 1 }
            // Synchronous admission leaves all tickets for the first callback.
            if current.index == 0 { assert_eq(count, 13) }
            else { assert_eq(count, 0) }
        }
        let nested = native_workers()
        let here = builtin.lossy_to[i64](unsafe { kova_core_os_thread_id() })
        if scope.context != -1 { assert(here != scope.context) }
        assert(unsafe { nested(13, 4, here, inner) })
        let next = work_next()
        while unsafe { next(scope.queue) } >= 0 {}
    }
    let run = native_workers()
    assert(unsafe { run(4, 4, -1, outer) })
    // Even after a forced refusal the caller can start an independent batch.
    let caller = builtin.lossy_to[i64](unsafe { kova_core_os_thread_id() })
    assert(unsafe { run(2, 2, caller, outer) })
    return 0
}
"""
    if refuse_outer:
        pool = (ROOT / "std/task/native.kova").read_text()
        pool = pool.replace("package std.task.native", "package local_pool")
        marker = "if !keel_os_bounded_worker_start("
        assert pool.count(marker) == 1
        pool = pool.replace(marker, "if shared == -1 || !keel_os_bounded_worker_start(")
        (tmp_path / "local_pool.kova").write_text(pool)
        text = text.replace("std.task.native", "local_pool")
    source.write_text(text)
    rc, report = compile_program(source, "run")
    assert rc == 0, report


def test_inline_trap_restores_worker_tls(tmp_path):
    source = tmp_path / "main.kova"
    pool = (ROOT / "std/task/native.kova").read_text()
    pool = pool.replace("package std.task.native", "package local_pool")
    marker = "if !keel_os_bounded_worker_start("
    assert pool.count(marker) == 1
    pool = pool.replace(marker, "if shared == -1 || !keel_os_bounded_worker_start(")
    (tmp_path / "local_pool.kova").write_text(pool)
    source.write_text(r"""
import local_pool.{WorkerScope, native_workers, work_next}
import std.err.{isolate}
import std.alloc.{Layout, SystemAllocator}
import rt.atomic.{atomic_fetch_add_u64}

extern "C" fn kova_core_os_thread_id() -> u64

fn main() -> i64 {
    let run = native_workers()
    let trap_entry: extern "C" fn(*mut void) -> void = |_arg: *mut void| {
        assert_msg(false, "boom")
    }
    let caught = isolate[void](|| {
        let _ = unsafe { run(2, 2, -1, trap_entry) }
    })
    assert(caught.is_err())

    let mut allocator = SystemAllocator.new()
    let layout = Layout { size: 16, align: 8 }
    let state = allocator.alloc(layout) catch { return 1 }
    defer allocator.free(state, layout)
    let caller = builtin.lossy_to[i64](unsafe { kova_core_os_thread_id() })
    unsafe {
        ptr_store[i64](state, 0, caller)
        ptr_store[i64](state + 8, 0, 0)
    }
    let verify_entry: extern "C" fn(*mut void) -> void = |arg: *mut void| {
        let scope = unsafe { ptr_load[WorkerScope](builtin.lossy_to[i64](builtin.addr(arg)), 0) }
        let here = builtin.lossy_to[i64](unsafe { kova_core_os_thread_id() })
        let expected_caller = unsafe { ptr_load[i64](scope.context, 0) }
        assert(here != expected_caller)
        let _ = atomic_fetch_add_u64(builtin.lossy_to[usize](scope.context + 8), 1)
        let next = work_next()
        while unsafe { next(scope.queue) } >= 0 {}
    }
    assert(unsafe { run(2, 2, state, verify_entry) })
    assert_eq(unsafe { ptr_load[i64](state + 8, 0) }, 2)
    return 0
}
""")
    rc, report = compile_program(source, "run")
    assert rc == 0, report


@pytest.mark.parametrize("extra_args", [[], ["--opt=2"], ["--release"], ["--sanitize=mem"]])
def test_inline_trap_joins_started_workers_before_free(tmp_path, extra_args):
    source = tmp_path / "main.kova"
    pool = (ROOT / "std/task/native.kova").read_text()
    pool = pool.replace("package std.task.native", "package local_pool")
    marker = "if !keel_os_bounded_worker_start("
    assert pool.count(marker) == 1
    pool = pool.replace(marker, "if !probe_start(")
    pool += """
@io
fn probe_start(thread: *mut usize, entry: extern "C" fn(*mut void) -> void, arg: *mut void) -> bool {
    let scope = unsafe { ptr_load[WorkerScope](builtin.lossy_to[i64](builtin.addr(arg)), 0) }
    if scope.index == 1 { return false }
    return unsafe { keel_os_bounded_worker_start(thread, entry, arg) }
}
"""
    assert pool.count("probe_start(") == 2
    (tmp_path / "local_pool.kova").write_text(pool)
    source.write_text(r"""
import local_pool.{WorkerScope, native_workers, work_next}
import std.err.{isolate}
import std.alloc.{Layout, SystemAllocator}
import rt.atomic.{MemoryOrder, atomic_load_u64, atomic_store_u64}
import std.task.{monotonic_now_ns}

fn main() -> i64 {
    let mut allocator = SystemAllocator.new()
    let layout = Layout { size: 24, align: 8 }
    let state = allocator.alloc(layout) catch { return 1 }
    defer allocator.free(state, layout)
    unsafe {
        ptr_store[i64](state, 0, 0)
        ptr_store[i64](state + 8, 0, 0)
        ptr_store[i64](state + 16, 0, 0)
    }
    let entry: extern "C" fn(*mut void) -> void = |arg: *mut void| {
        let scope = unsafe { ptr_load[WorkerScope](builtin.lossy_to[i64](builtin.addr(arg)), 0) }
        let next = work_next()
        if scope.index == 0 {
            atomic_store_u64(builtin.lossy_to[usize](scope.context), 1, MemoryOrder.Release)
            let mut ticks: i64 = 0
            while true {
                let ticket = unsafe { next(scope.queue) }
                if ticket < 0 { break }
                ticks += 1
            }
            // Deterministic post-cancel work much longer than isolate unwind so an
            // unjoined worker reliably misses the caller's post-isolate assertion.
            let delay_start = monotonic_now_ns()
            while monotonic_now_ns() - delay_start < 50000000 {}
            atomic_store_u64(builtin.lossy_to[usize](scope.context + 8), builtin.lossy_to[u64](ticks), MemoryOrder.Release)
            atomic_store_u64(builtin.lossy_to[usize](scope.context + 16), 1, MemoryOrder.Release)
            return
        }
        if scope.index == 1 {
            while atomic_load_u64(builtin.lossy_to[usize](scope.context), MemoryOrder.Acquire) == 0 {}
            assert_msg(false, "boom")
        }
        while unsafe { next(scope.queue) } >= 0 {}
    }
    let run = native_workers()
    let caught = isolate[void](|| {
        let _ = unsafe { run(100000, 4, state, entry) }
    })
    assert(caught.is_err())
    assert_eq(atomic_load_u64(builtin.lossy_to[usize](state), MemoryOrder.Acquire), 1)
    assert_eq(atomic_load_u64(builtin.lossy_to[usize](state + 16), MemoryOrder.Acquire), 1)
    return 0
}
""")
    result = subprocess.run([KOVA, "run", source, *extra_args], cwd=source.parent,
                            capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr + result.stdout
