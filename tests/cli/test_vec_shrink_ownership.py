"""Exercise Vec.shrink_to_fit manager preservation and ownership through native LLVM."""

import subprocess

import pytest


TICKET_HEADER = """import std.collections.{Vec}

@unique
struct Ticket { id: i64 }

impl Drop for Ticket {
    fn drop(move self) -> void { println(f"drop {self.id}") }
}
"""


def build_native(kova, opt, source_text):
    source = kova.source("main.kova", source_text)
    binary = kova.directory / "program"
    kova.run("build", source, f"--opt={opt}", "--backend=llvm", "--verify-llvm", "-o", binary)
    return binary


def run_native(kova, opt, source_text, expected):
    binary = build_native(kova, opt, source_text)
    result = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert result.returncode == 42, result
    assert result.stdout.splitlines() == expected


@pytest.mark.parametrize("opt", [0, 2])
def test_global_ticket_and_nested_vec_shrink(kova, opt):
    run_native(kova, opt, TICKET_HEADER + """
fn make_tickets(start: i64) -> Vec[Ticket] {
    let mut items = Vec[Ticket].with_capacity(4)
    items.push(Ticket { id: start })
    items.push(Ticket { id: start + 1 })
    return move items
}

fn main() -> i64 {
    assert(builtin.size_of[Vec[i64]]() == 24)
    assert(builtin.size_of[Vec[Ticket]]() == 24)

    // Empty global Vec shrink is a no-op.
    let empty = Vec[Ticket].new()
    let empty = empty.shrink_to_fit()
    assert(empty.len() == 0 && empty.capacity() == 0 && !empty.is_arena_backed())
    empty.drop()

    // Non-empty shrink preserves Ticket ownership without premature or double drops.
    let mut v = Vec[Ticket].with_capacity(8)
    v.push(Ticket { id: 1 })
    v.push(Ticket { id: 2 })
    v.push(Ticket { id: 3 })
    {
        let Some(move popped) = v.pop() else { return 1 }
        assert(popped.id == 3)
    }
    println("before shrink")
    let v = v.shrink_to_fit()
    assert(v.len() == 2 && v.capacity() == 2 && !v.is_arena_backed())
    println("after shrink")

    // Already-full shrink returns the owner directly.
    let mut v = v.shrink_to_fit()
    assert(v.len() == 2 && v.capacity() == 2 && !v.is_arena_backed())
    println("after noop")

    v.clear()
    println("after clear")
    assert(v.len() == 0 && v.capacity() == 2)
    let mut v = v.shrink_to_fit()
    assert(v.len() == 0 && v.capacity() == 0 && !v.is_arena_backed())

    v.push(Ticket { id: 9 })
    assert(v.len() == 1 && v.capacity() >= 1 && !v.is_arena_backed())
    v.drop()
    println("after single")

    // Nested Vec[Vec[Ticket]] shrinks both inner and outer owners with single drop per Ticket.
    let mut outer = Vec[Vec[Ticket]].with_capacity(8)
    let first = make_tickets(10).shrink_to_fit()
    assert(first.len() == 2 && first.capacity() == 2)
    outer.push(move first)
    outer.push(make_tickets(20))
    let outer = outer.shrink_to_fit()
    assert(outer.len() == 2 && outer.capacity() == 2 && !outer.is_arena_backed())
    println("after nested shrink")
    outer.drop()
    return 42
}
""", [
        "drop 3",
        "before shrink",
        "after shrink",
        "after noop",
        "drop 2",
        "drop 1",
        "after clear",
        "drop 9",
        "after single",
        "after nested shrink",
        "drop 21",
        "drop 20",
        "drop 11",
        "drop 10",
    ])


@pytest.mark.parametrize("opt", [0, 2])
def test_arena_and_quota_mgr_shrink_preserves_domain(kova, opt):
    run_native(kova, opt, TICKET_HEADER + """
import std.mem.{ArenaMgr, ByteSize, MemManager, QuotaArenaMgr}

fn main() -> i64 {
    let arena = ArenaMgr.create(ByteSize.b(16384))
    let empty_a = Vec[i64].new_in(arena).shrink_to_fit()
    assert(empty_a.len() == 0 && empty_a.capacity() == 0 && empty_a.is_arena_backed())
    empty_a.drop()

    let mut a = Vec[i64].with_capacity_in(16, arena)
    a.push(10)
    a.push(20)
    a.push(30)
    let used_before = arena.used()
    let mut a = a.shrink_to_fit()
    assert(a.len() == 3 && a.capacity() == 3 && a.is_arena_backed())
    assert(arena.used() > used_before)
    assert(a[0] == 10 && a[1] == 20 && a[2] == 30)

    // Full-capacity shrink does not allocate from the arena.
    let used_full = arena.used()
    let mut a = a.shrink_to_fit()
    assert(a.len() == 3 && a.capacity() == 3 && a.is_arena_backed())
    assert(arena.used() == used_full)

    // Empty shrink frees payload logically while keeping ArenaMgr identity for future pushes.
    a.clear()
    let used_empty = arena.used()
    let mut a = a.shrink_to_fit()
    assert(a.len() == 0 && a.capacity() == 0 && a.is_arena_backed())
    assert(arena.used() == used_empty)
    a.push(77)
    assert(a.len() == 1 && a.capacity() >= 1 && a.is_arena_backed())
    assert(a[0] == 77 && arena.used() > used_empty)
    a.drop()
    arena.destroy()

    let quota = QuotaArenaMgr.create(ByteSize.b(4096))
    let mut q = Vec[Ticket].with_capacity_in(8, quota)
    q.push(Ticket { id: 100 })
    q.push(Ticket { id: 101 })
    let q_used_before = quota.used_bytes()
    let mut q = q.shrink_to_fit()
    assert(q.len() == 2 && q.capacity() == 2 && q.is_arena_backed())
    assert(quota.used_bytes() > q_used_before)
    println("quota shrunk")

    let q_used_full = quota.used_bytes()
    let mut q = q.shrink_to_fit()
    assert(q.len() == 2 && q.capacity() == 2 && q.is_arena_backed())
    assert(quota.used_bytes() == q_used_full)

    q.clear()
    let q_used_empty = quota.used_bytes()
    let mut q = q.shrink_to_fit()
    assert(q.len() == 0 && q.capacity() == 0 && q.is_arena_backed())
    assert(quota.used_bytes() == q_used_empty)
    q.push(Ticket { id: 102 })
    assert(q.len() == 1 && q.capacity() >= 1 && q.is_arena_backed())
    assert(quota.used_bytes() > q_used_empty)
    q.drop()
    quota.destroy()
    return 42
}
""", [
        "quota shrunk",
        "drop 101",
        "drop 100",
        "drop 102",
    ])


@pytest.mark.parametrize("opt", [0, 2])
def test_pool_mgr_slot_lifecycle_on_shrink(kova, opt):
    run_native(kova, opt, TICKET_HEADER + """
import std.mem.{PoolMgr}

fn main() -> i64 {
    let pool = PoolMgr.new(256, 3)
    assert(pool.live_slots() == 0)

    let mut p = Vec[Ticket].with_capacity_in(8, pool)
    assert(p.capacity() == 8 && p.is_arena_backed())
    assert(pool.live_slots() == 2)
    p.push(Ticket { id: 1 })
    p.push(Ticket { id: 2 })

    // Non-empty shrink allocates a new payload slot, copies prefix, and releases the old payload slot.
    let mut p = p.shrink_to_fit()
    assert(p.len() == 2 && p.capacity() == 2 && p.is_arena_backed())
    assert(pool.live_slots() == 2)
    println("pool shrunk")

    // Full-capacity shrink is a no-op.
    let mut p = p.shrink_to_fit()
    assert(p.len() == 2 && p.capacity() == 2 && p.is_arena_backed())
    assert(pool.live_slots() == 2)

    // Empty shrink frees the payload slot via buffer_free while keeping the header slot alive.
    p.clear()
    assert(pool.live_slots() == 2)
    let mut p = p.shrink_to_fit()
    assert(p.len() == 0 && p.capacity() == 0 && p.is_arena_backed())
    assert(pool.live_slots() == 1)

    // Repeated empty shrink is a no-op and keeps the header slot.
    let mut p = p.shrink_to_fit()
    assert(p.len() == 0 && p.capacity() == 0 && p.is_arena_backed())
    assert(pool.live_slots() == 1)

    // Reusing the emptied owner allocates a payload slot from the same PoolMgr.
    p.push(Ticket { id: 3 })
    assert(p.len() == 1 && p.capacity() >= 1 && p.is_arena_backed())
    assert(pool.live_slots() == 2)

    // Final drop releases both payload and header slots via buffer_destroy.
    p.drop()
    assert(pool.live_slots() == 0)
    pool.destroy()
    return 42
}
""", [
        "pool shrunk",
        "drop 2",
        "drop 1",
        "drop 3",
    ])


@pytest.mark.parametrize("opt", [0, 2])
def test_shrink_to_fit_observed_emits_compact_once(kova, opt):
    run_native(kova, opt, TICKET_HEADER + """
import rt.obs.event_ring.{ProducerRingHeader, init_producer_ring_header}
import rt.obs.events.{PrivacyClass, RtSemanticEvent, SemanticEventFamily, SemanticEventOp, make_semantic_event}
import rt.obs.ledger.{OwnerResourceLedger, account_retain_alloc, init_owner_ledger}
import std.collections.{CollectionResourceOp}
import std.collections.resource.semantic.{CollectionEventSite, bind_collection_observer, collection_resource_op_code}
import std.mem.{ArenaMgr, ByteSize}

fn main() -> i64 {
    let mut ledger: []mut OwnerResourceLedger = [account_retain_alloc(init_owner_ledger(10, 2, 20, 0), 768, 1024, 0)]
    let mut header: []mut ProducerRingHeader = [init_producer_ring_header(3, 8, 4096, 4096)]
    let empty = make_semantic_event(0, 0, 0, 0, SemanticEventFamily.ResourceOwnership,
        SemanticEventOp.ResourceBindOwner, PrivacyClass.SafeMetadata, 0, 0, 0, 0, 0)
    let slots: []mut RtSemanticEvent = [empty, empty, empty, empty, empty, empty, empty, empty]
    let site = CollectionEventSite {
        build_id: [7; 32], code_epoch_id: 9, site_id: 42, worker_id: 3, subject_id: 101, subject_gen: 2,
    }
    let observer = bind_collection_observer(ledger, header, slots, site, 1048576)

    let arena = ArenaMgr.create(ByteSize.b(16384))
    let mut v = Vec[Ticket].with_capacity_in(8, arena)
    v.push(Ticket { id: 5 })
    v.push(Ticket { id: 6 })

    let v = v.shrink_to_fit_observed(observer)
    assert(v.len() == 2 && v.capacity() == 2 && v.is_arena_backed())
    assert(header[0].write_seq == 1)
    assert(slots[0].flags == collection_resource_op_code(CollectionResourceOp.Compact))

    // Already compact: no second Compact event.
    let mut v = v.shrink_to_fit_observed(observer)
    assert(header[0].write_seq == 1)

    // Compacting an empty oversized Vec emits Compact once and keeps ArenaMgr.
    v.clear()
    let v = v.shrink_to_fit_observed(observer)
    assert(v.len() == 0 && v.capacity() == 0 && v.is_arena_backed())
    assert(header[0].write_seq == 2)
    assert(slots[1].flags == collection_resource_op_code(CollectionResourceOp.Compact))

    // Already empty with zero capacity: no event.
    let v = v.shrink_to_fit_observed(observer)
    assert(header[0].write_seq == 2)
    v.drop()
    arena.destroy()
    return 42
}
""", [
        "drop 6",
        "drop 5",
    ])


@pytest.mark.parametrize("opt", [0, 2])
@pytest.mark.parametrize("manager_case", ["pool_exhausted", "quota_exhausted"])
def test_non_fallible_shrink_failure_contract(kova, opt, manager_case):
    if manager_case == "pool_exhausted":
        setup = """
import std.mem.{PoolMgr}

fn main() -> i64 {
    let pool = PoolMgr.new(256, 2)
    let mut v = Vec[i64].with_capacity_in(8, pool)
    v.push(1)
    v.push(2)
    println("armed")
    flush_stdout()
    let shrunk = v.shrink_to_fit()
    shrunk.drop()
    pool.destroy()
    return 0
}
"""
    else:
        setup = """
import std.mem.{ByteSize, QuotaArenaMgr}

fn main() -> i64 {
    let quota = QuotaArenaMgr.create(ByteSize.b(240))
    let mut v = Vec[i64].with_capacity_in(16, quota)
    let mut i: i64 = 0
    while i < 12 {
        v.push(i)
        i += 1
    }
    println("armed")
    flush_stdout()
    let shrunk = v.shrink_to_fit()
    shrunk.drop()
    quota.destroy()
    return 0
}
"""
    binary = build_native(kova, opt, "import std.collections.{Vec}\nimport std.io.{flush_stdout}\n" + setup)
    result = subprocess.run([binary], capture_output=True, text=True, timeout=10)
    assert "armed" in result.stdout.splitlines(), result
    assert result.returncode != 0, result
    assert "Vec capacity allocation failed" in result.stderr, result
