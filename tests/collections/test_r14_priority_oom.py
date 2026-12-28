"""Native allocation fault-injection tests for PriorityQueue.push OOM consistency."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(
    os.environ.get("KOVA_BIN") or os.environ.get("KOVA") or (ROOT / "build/kova")
).resolve()


C_OOM_SHIM = r"""
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>

static int g_oom_armed = 0;
static int64_t g_oom_remaining = 0;
static int64_t g_oom_hits = 0;
static int64_t g_oom_alloc_since_arm = 0;
static int64_t g_alloc_count = 0;
static int64_t g_live_blocks = 0;

void r14_oom_arm(int64_t fail_after_allocs) {
    g_oom_armed = 1;
    g_oom_remaining = fail_after_allocs > 0 ? fail_after_allocs : 0;
    g_oom_hits = 0;
    g_oom_alloc_since_arm = 0;
}

void r14_oom_disarm(void) {
    g_oom_armed = 0;
}

int64_t r14_oom_hits(void) {
    return g_oom_hits;
}

int64_t r14_oom_alloc_since_arm(void) {
    return g_oom_alloc_since_arm;
}

int64_t r14_oom_alloc_count(void) {
    return g_alloc_count;
}

void r14_oom_reset_count(void) {
    g_alloc_count = 0;
}

int64_t r14_oom_live_blocks(void) {
    return g_live_blocks;
}

static int r14_should_fail(void) {
    ++g_alloc_count;
    if (!g_oom_armed) {
        return 0;
    }
    ++g_oom_alloc_since_arm;
    if (g_oom_remaining == 0) {
        g_oom_armed = 0;
        ++g_oom_hits;
        return 1;
    }
    --g_oom_remaining;
    return 0;
}

void *r14_inject_malloc(size_t size) {
    if (r14_should_fail()) {
        return NULL;
    }
    void *ptr = malloc(size);
    if (ptr) {
        ++g_live_blocks;
    }
    return ptr;
}

void *r14_inject_calloc(size_t count, size_t size) {
    if (r14_should_fail()) {
        return NULL;
    }
    void *ptr = calloc(count, size);
    if (ptr) {
        ++g_live_blocks;
    }
    return ptr;
}

void *r14_inject_realloc(void *ptr, size_t size) {
    if (r14_should_fail()) {
        return NULL;
    }
    void *next = realloc(ptr, size);
    if (!ptr && next) {
        ++g_live_blocks;
    } else if (ptr && size == 0) {
        --g_live_blocks;
    }
    return next;
}

void r14_inject_free(void *ptr) {
    if (ptr) {
        --g_live_blocks;
    }
    free(ptr);
}

"""


KOVA_OOM_HARNESS = r"""
package main

import std.collections.{PriorityItem, PriorityQueue, SlotMap, Vec, CollectionObserver}
import std.err.{isolate}
import std.collections.btree.{BTreeMap}
import std.collections.lru.{LruCache}

extern "C" fn r14_oom_arm(fail_after: i64) -> void
extern "C" fn r14_oom_disarm() -> void
extern "C" fn r14_oom_hits() -> i64
extern "C" fn r14_oom_alloc_since_arm() -> i64
extern "C" fn r14_oom_alloc_count() -> i64
extern "C" fn r14_oom_reset_count() -> void
extern "C" fn r14_oom_live_blocks() -> i64

fn make_queue(is_max: bool, cap: i64) -> PriorityQueue[i64] {
    let mut pq = if is_max { PriorityQueue[i64].create_max() } else { PriorityQueue[i64].new() }
    if cap > 0 {
        pq.reserve_total(cap)
    }
    return move pq
}

fn assert_peek_matches(pq: PriorityQueue[i64], ref_pq: PriorityQueue[i64]) -> void {
    let Some(actual) = pq.peek() else { assert_msg(false, "pq peek unexpectedly empty"); return }
    let Some(expected) = ref_pq.peek() else { assert_msg(false, "ref_pq peek unexpectedly empty"); return }
    assert_eq(actual.priority, expected.priority)
    assert_eq(actual.value[0], expected.value[0])
}

fn assert_drained_matches(actual: Vec[PriorityItem[i64]], expected: Vec[PriorityItem[i64]]) -> void {
    assert_eq(actual.len(), expected.len())
    for i in 0..actual.len() {
        let a = actual.index_get(i)
        let e = expected.index_get(i)
        assert_eq(a.priority, e.priority)
        assert_eq(a.value, e.value)
    }
}

fn test_full_capacity_oom(is_max: bool, fail_after: i64) -> void {
    let live_before = unsafe { r14_oom_live_blocks() }
    {
        let mut pq = make_queue(is_max, 4)
        let mut ref_pq = make_queue(is_max, 8)
        assert_eq(pq.capacity(), 4)

        pq.push(20, 1001)
        pq.push(10, 1002)
        pq.push(20, 1003)
        pq.push(30, 1004)
        ref_pq.push(20, 1001)
        ref_pq.push(10, 1002)
        ref_pq.push(20, 1003)
        ref_pq.push(30, 1004)
        assert_eq(pq.len(), 4)
        assert_eq(pq.capacity(), 4)
        assert_peek_matches(pq, ref_pq)

        // Inject OOM on the 1st (priorities), 2nd (sequences), or 3rd (values) Vec growth.
        let pq_addr = unsafe { builtin.addr(builtin.stack_addr(pq)) }
        let outcome = isolate(|| -> void {
            unsafe {
                let target = ptr.from_addr[*mut PriorityQueue[i64]](pq_addr)
                r14_oom_arm(fail_after)
                (*target).push(20, 9999)
            }
        })
        let hits = unsafe { r14_oom_hits() }
        let attempted = unsafe { r14_oom_alloc_since_arm() }
        unsafe { r14_oom_disarm() }

        assert_eq(hits, 1)
        assert_eq(attempted, fail_after + 1)
        let Err(info) = outcome else {
            assert_msg(false, "expected PriorityQueue.push to trap on injected OOM")
            return
        }
        assert_msg(info.message == "reserve failed", "unexpected trap message on OOM")

        // Logical state, length, and top element must remain identical to reference queue.
        assert_eq(pq.len(), 4)
        assert_eq(pq.capacity(), 4)
        assert_peek_matches(pq, ref_pq)

        // All three allocations were rolled back.
        unsafe { r14_oom_reset_count() }
        pq.push(20, 1005)
        assert_eq(unsafe { r14_oom_alloc_count() }, 3)
        ref_pq.push(20, 1005)
        assert_eq(pq.len(), 5)
        assert_eq(pq.capacity(), 8)
        assert_peek_matches(pq, ref_pq)

        // Further pushes within reserved capacity (8) must perform zero allocations.
        unsafe { r14_oom_reset_count() }
        pq.push(5, 1006)
        pq.push(40, 1007)
        pq.push(20, 1008)
        assert_eq(unsafe { r14_oom_alloc_count() }, 0)
        ref_pq.push(5, 1006)
        ref_pq.push(40, 1007)
        ref_pq.push(20, 1008)

        assert_eq(pq.len(), ref_pq.len())
        assert_peek_matches(pq, ref_pq)

        // Full drain_sorted must match the unfailed reference queue item-by-item.
        let drained = pq.drain_sorted()
        let ref_drained = ref_pq.drain_sorted()
        assert_drained_matches(drained, ref_drained)
        assert(pq.is_empty())
        assert_eq(pq.len(), 0)
        assert_eq(pq.capacity(), 8)

        // Refill after draining to empty: zero allocations and strict FIFO tie-breaking.
        unsafe { r14_oom_reset_count() }
        pq.push(15, 2001)
        pq.push(15, 2002)
        pq.push(15, 2003)
        assert_eq(unsafe { r14_oom_alloc_count() }, 0)
        let refill = pq.drain_sorted()
        assert_eq(refill.len(), 3)
        assert_eq(refill.index_get(0).value, 2001)
        assert_eq(refill.index_get(1).value, 2002)
        assert_eq(refill.index_get(2).value, 2003)
    }
    assert_eq(unsafe { r14_oom_live_blocks() }, live_before)
}

fn test_empty_queue_oom(is_max: bool, fail_after: i64) -> void {
    let live_before = unsafe { r14_oom_live_blocks() }
    {
        let mut pq = make_queue(is_max, 0)
        assert(pq.is_empty())
        assert_eq(pq.capacity(), 0)

        let pq_addr = unsafe { builtin.addr(builtin.stack_addr(pq)) }
        let outcome = isolate(|| -> void {
            unsafe {
                let target = ptr.from_addr[*mut PriorityQueue[i64]](pq_addr)
                r14_oom_arm(fail_after)
                (*target).push(10, 555)
            }
        })
        let hits = unsafe { r14_oom_hits() }
        let attempted = unsafe { r14_oom_alloc_since_arm() }
        unsafe { r14_oom_disarm() }

        assert_eq(hits, 1)
        assert_eq(attempted, fail_after + 1)
        assert(outcome.is_err())
        assert(pq.is_empty())
        assert_eq(pq.len(), 0)
        assert(pq.peek().is_none())
        assert(pq.pop().is_none())

        pq.push(10, 1)
        pq.push(10, 2)
        let drained = pq.drain_sorted()
        assert_eq(drained.len(), 2)
        assert_eq(drained.index_get(0).priority, 10)
        assert_eq(drained.index_get(0).value, 1)
        assert_eq(drained.index_get(1).priority, 10)
        assert_eq(drained.index_get(1).value, 2)
    }
    assert_eq(unsafe { r14_oom_live_blocks() }, live_before)
}

fn test_non_growing_push_zero_alloc() -> void {
    let live_before = unsafe { r14_oom_live_blocks() }
    {
        let mut pq = PriorityQueue[i64].with_capacity(6)
        unsafe { r14_oom_reset_count() }
        pq.push(3, 10)
        pq.push(1, 20)
        pq.push(3, 30)
        pq.push(2, 40)
        assert(pq.push_reserved(1, 50).is_ok())
        assert(pq.push_reserved(3, 60).is_ok())
        assert_eq(unsafe { r14_oom_alloc_count() }, 0)
        assert_eq(pq.len(), 6)
        assert_eq(pq.capacity(), 6)

        let drained = pq.drain_sorted()
        assert_eq(drained.len(), 6)
        assert_eq(drained.index_get(0).value, 20)
        assert_eq(drained.index_get(1).value, 50)
        assert_eq(drained.index_get(2).value, 40)
        assert_eq(drained.index_get(3).value, 10)
        assert_eq(drained.index_get(4).value, 30)
        assert_eq(drained.index_get(5).value, 60)
    }
    assert_eq(unsafe { r14_oom_live_blocks() }, live_before)
}

@unique
struct Token { id: i64, counter: usize }

impl Drop for Token {
    @no_alloc
    @no_suspend
    fn drop(move self) {
        unsafe {
            let count = ptr.from_addr[*mut i64](self.counter)
            *count += 1
        }
    }
}

fn retry_owner(counter: usize) {
    let mut slots = SlotMap[Token].with_capacity(1)
    let first = slots.insert(Token { id: 12, counter: counter })
    let observer = CollectionObserver.disabled()
    unsafe { r14_oom_arm(4) }
    let result = slots.insert_observed(Token { id: 19, counter: counter }, observer)
    unsafe { r14_oom_disarm() }
    let Err(move rejected) = move result else { assert(false); return }
    assert(rejected.value.id == 19 && slots.len() == 1 && slots.capacity() == 1)
    assert(unsafe { *ptr.from_addr[*mut i64](counter) } == 0)
    let second = slots.insert(move rejected.value)
    let Some(move old) = slots.remove(first) else { assert(false); return }
    let Some(move new_value) = slots.remove(second) else { assert(false); return }
    assert(old.id == 12 && new_value.id == 19)
}

fn rollback() {
    let count: []mut i64 = [0]
    retry_owner(builtin.addr(count.as_ptr()))
    assert(count[0] == 2)
    let mut q = PriorityQueue[i64].with_capacity(1)
    q.push(2, 17)
    for n in 0..3 {
        unsafe { r14_oom_arm(n) }
        let failed = q.try_reserve_total(8).is_err()
        unsafe { r14_oom_disarm() }
        assert(failed && q.capacity() == 1 && q.len() == 1)
    }
    q.reserve(1)
    let Some(item) = q.pop() else { assert(false); return }
    assert(item.value == 17)
    let mut slots = SlotMap[i64].with_capacity(1)
    let key = slots.insert(23)
    for n in 0..5 {
        unsafe { r14_oom_arm(n) }
        let failed = slots.try_reserve_total(8).is_err()
        unsafe { r14_oom_disarm() }
        assert(failed && slots.capacity() == 1 && slots.len() == 1)
    }
    slots.reserve(1)
    assert(slots.remove(key) == Some(23))

    let mut tree = BTreeMap[i64, i64].with_capacity(1)
    let _ = tree.insert(3, 11)
    let cap = tree.capacity()
    for n in 0..6 {
        unsafe { r14_oom_arm(n) }
        let failed = tree.try_reserve_total(32).is_err()
        unsafe { r14_oom_disarm() }
        assert(failed && tree.capacity() == cap && tree.len() == 1)
    }
    tree.reserve(31)
    assert(tree.remove(3) == Some(11))

    let mut cache = LruCache[i64, i64].with_capacity(1)
    let _ = cache.put(4, 29)
    for n in 0..2 {
        unsafe { r14_oom_arm(n) }
        let failed = cache.try_reserve_total(32).is_err()
        unsafe { r14_oom_disarm() }
        assert(failed && cache.capacity() == 1 && cache.contains(4))
    }
    cache.reserve(31)
    assert(cache.remove(4) == Some(29))
}

fn main() -> void {
    rollback()
    for fail_after in 0..3 {
        test_full_capacity_oom(false, fail_after)
        test_full_capacity_oom(true, fail_after)
        test_empty_queue_oom(false, fail_after)
        test_empty_queue_oom(true, fail_after)
    }
    test_non_growing_push_zero_alloc()
    println("r14_priority_oom PASS")
}
"""


def find_objcopy():
    objcopy = os.getenv("LLVM_OBJCOPY") or shutil.which("llvm-objcopy") or shutil.which("objcopy")
    if not objcopy and Path("/opt/homebrew/opt/llvm/bin/llvm-objcopy").exists():
        objcopy = "/opt/homebrew/opt/llvm/bin/llvm-objcopy"
    return objcopy


class PriorityQueueOomTests(unittest.TestCase):
    def execute(self, *args):
        run = subprocess.run(
            args,
            cwd=ROOT,
            timeout=280,
            capture_output=True,
            text=True,
            env=dict(
                os.environ,
                KOVA_SOURCE_ROOT=str(ROOT),
                KOVA_STD_DIR=str(ROOT / "std"),
            ),
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run.stdout.splitlines()

    def test_priority_queue_push_oom_consistency(self):
        objcopy = find_objcopy()
        cc = shutil.which("clang") or shutil.which("cc")
        build_dir = COMPILER.parent
        if build_dir.name == "stage1-bin":
            build_dir = build_dir.parent
        libraries = [build_dir / lib for lib in ("libkova_rt.a", "libkova_rt_core.a")]
        if not COMPILER.exists() or not objcopy or not cc or not all(p.exists() for p in libraries):
            self.skipTest("requires kova compiler, objcopy, C compiler, and native runtime archives")

        prefix = "_" if sys.platform == "darwin" else ""
        redefine_flags = []
        for name in ("malloc", "calloc", "realloc", "free"):
            redefine_flags.extend(["--redefine-sym", f"{prefix}{name}={prefix}r14_inject_{name}"])
        link_flags = ["-lpthread", "-lm", "-ldl"] if sys.platform.startswith("linux") else []
        if sys.platform == "darwin":
            link_flags.append("-Wl,-no_fixup_chains")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            kova_src = tmp_path / "r14_pq_oom_harness.kova"
            c_src = tmp_path / "r14_oom_shim.c"
            raw_obj = tmp_path / "harness.o"
            hooked_obj = tmp_path / "harness_hooked.o"
            exe = tmp_path / "r14_pq_oom_test"

            kova_src.write_text(KOVA_OOM_HARNESS, encoding="utf-8")
            c_src.write_text(C_OOM_SHIM, encoding="utf-8")

            self.execute(COMPILER, "build", kova_src, "--emit-obj", "-o", raw_obj)
            self.execute(objcopy, *redefine_flags, raw_obj, hooked_obj)
            self.execute(cc, "-O1", c_src, hooked_obj, *libraries, *link_flags, "-o", exe)

            lines = self.execute(exe)
            self.assertEqual(lines, ["r14_priority_oom PASS"])


if __name__ == "__main__":
    unittest.main()
