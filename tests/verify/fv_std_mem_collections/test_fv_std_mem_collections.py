"""Require exact or inductive Z3 proofs and concrete, property-specific failures."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
STD = ROOT / "std"
PREBUILT = ROOT.parent / "giant-std-pack3/build-mac-rel/kova"
COMPILER = os.environ.get("KOVA_BIN") or next(
    (str(p) for p in (ROOT / "build/kova", PREBUILT) if p.is_file()),
    shutil.which("kova"),
)

# An independent manifest prevents silently dropping a target or a fixture.
PROOFS = {
    "region": ("arena_bump padded_need reuse_size fresh_size charge_chunk arena_reuse arena_fresh "
               "buffer_alloc rewind mark_round_trip arena_reset buffer_reset_reuse"),
    "handles": "pool_release pool_acquire bump pool_validate pool_accepts_old slot_resolve_old slot_insert_inverse slot_inverse",
    "sequences": "physical power_two_tail inline_tail ring_push ring_pop inline_pop vector_push",
    "btree": "split_counts merge_counts split_order merge_order",
    "cmap": "grow_table next_used slot_write walk insert_hash remove_hash probe",
}

# Includes inlined callees. insert_hash checks the ordinary write, fill,
# reinsertion loop and walk, recount, and final walk on the rebuilt table.
INDUCTIVE_LOOPS = {
    "slot_write": 1,
    "walk": 1,
    "insert_hash": 6,
    "remove_hash": 2,
    "probe": 2,
    "probe_stalls": 1,
}

# Check the solver's actual values against the intended violation. A type
# error, unrelated safety failure, or a model with no inputs cannot pass.
MUTANTS = {
    "region": {
        "bump_extra_byte": lambda used, budget, need, result: used + need == budget < result,
        "reuse_ignores_padding": lambda size, bytes, result: bytes <= size < result == 16 + bytes,
        "buffer_ignores_padding": lambda used, capacity, start, size, result:
            start == (used + 7) // 8 * 8 and used + size <= capacity < result == start + size,
        "buffer_keeps_cursor": lambda used, capacity, result: 0 < used == result < capacity,
        "rewind_forward": lambda used, budget, mark, result: used <= budget and used < mark == result,
        "reset_keeps_id": lambda generation, cursor, result: result == cursor == generation,
    },
    "handles": {
        "pool_lost_link": lambda live, free, usable, result: result < usable == live + free,
        "pool_no_bump": lambda gen, stale, result: gen == stale and result is True,
        "pool_fast_ignores_gen": lambda gen, stale, result: 0 < stale <= gen < 4294967295 and result is True,
        "slot_wraps_to_one": lambda gen, stale, dense, result:
            gen == 4294967295 and stale == 1 and result == dense,
        "slot_missing_repair": lambda length, hole, result: hole < result == length - 1,
    },
    "sequences": {
        "ring_late_wrap": lambda head, length, cap, result: head + length == cap == result,
        "ring_pop_no_wrap": lambda head, length, cap, result: length > 1 and head + 1 == cap == result,
        "inline_pop_no_wrap": lambda head, length, cap, result: length == 1 and head + 1 == cap == result,
        "vector_missed_spill": lambda inline_cap, length, result: result == inline_cap == length,
    },
    "btree": {
        "split_skips_key": lambda keys, result: keys == 7 and result < 3,
        "merge_twice": lambda left, right, result: left == right == 3 and result > 7,
        "merge_misplaced_separator": lambda left_max, separator, right_min, result:
            left_max < separator < right_min and result is False,
    },
    "cmap": {
        "map_late_rehash": lambda used, cap, result: used + 1 == result == cap - cap // 4,
        "rebuild_overwrites_collision": lambda first, second, cap, result, **fields:
            fields["slots.len"] == cap == 16 and first != second
            and (first & (cap - 1)) == (second & (cap - 1)) and result == 1,
        "map_uncounts_tombstone": lambda length, used, cap, result:
            1 < length <= used < cap - cap // 4 and result == used - 1,
        # A non-empty starting bucket already reproduces the stalled step.
        "probe_stalls": lambda hash, cap, empty, result:
            cap >= 8 and cap & (cap - 1) == 0 and 0 <= empty < cap and hash & (cap - 1) != empty,
    },
}


class Verification(unittest.TestCase):
    def verify(self, path, names, *options, mutants=None):
        self.assertTrue(COMPILER, "Set KOVA_BIN to the Stage-1 compiler")
        env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(STD))
        proc = subprocess.run(
            [COMPILER, "verify", "--json", "--timeout-ms", "30000", *options, str(path)],
            cwd=ROOT, env=env, capture_output=True, encoding="utf-8", timeout=280,
        )
        try:
            report = json.loads(proc.stdout)
        except ValueError:
            self.fail((proc.stdout + proc.stderr)[-2000:])
        self.assertEqual(report["schema"], "kova.verify.v1")
        self.assertEqual(proc.returncode, 10 if mutants else 0, report.get("error") or proc.stderr[-1000:])
        self.assertEqual(report["verdict"], "FAILED" if mutants else "PROVED")
        self.assertTrue(report["solver_version"].startswith("Z3 "))
        self.assertFalse(report["model_divergence"])
        summary = report["summary"]
        for key in ("skipped_targets", "goals_unknown", "goals_timeout", "goals_unsupported",
                    "goals_infra_error", "goals_emitted", "trusted_premise_count", "builtin_assume_count"):
            self.assertEqual(summary[key], 0, key)
        self.assertEqual(summary["goals_total"], len(report["results"]))
        self.assertEqual(summary["goals_total"], summary["goals_proved"] + summary["goals_failed"])
        self.assertCountEqual(report["scope"]["target_functions"], names)
        self.assertCountEqual([t["function"] for t in report["targets"]], names)
        for target in report["targets"]:
            name = target["function"]
            with self.subTest(function=name):
                self.assertEqual(target["verdict"], "failed" if mutants else "proved")
                self.assertEqual(target["proof_mode"], "inductive" if name in INDUCTIVE_LOOPS else "exact")
                goals = [g for g in report["results"] if g["function"] == name]
                self.assertEqual(len(goals), target["goals_total"])
                self.assertIn("ensures", {g["kind"] for g in goals})
                # A satisfiable entry condition is essential, even for a
                # target whose other obligations are all UNSAT.
                if target["inputs"]:
                    self.assertIn("premise_consistency", {g["kind"] for g in goals})
                failures = []
                for goal in goals:
                    if goal["status"] == "failed":
                        failures.append(goal)
                        continue
                    self.assertEqual(goal["status"], "proved", goal)
                    expected = "sat" if goal["kind"] == "premise_consistency" else "unsat"
                    self.assertEqual(goal["raw_solver_verdict"], expected, goal)
                if not mutants:
                    self.assertFalse(failures)
                    self.assertEqual(target["goals_proved"], len(goals))
                    if name in INDUCTIVE_LOOPS:
                        decreases = [g for g in goals if g["goal"] == "loop_termination_decreases"]
                        self.assertEqual(len(decreases), INDUCTIVE_LOOPS[name])
                    continue
                self.assertTrue(failures)
                for goal in failures:
                    self.assertEqual(goal["raw_solver_verdict"], "sat")
                    if name == "probe_stalls":
                        self.assertEqual(goal["goal"], "loop_termination_decreases")
                    else:
                        self.assertEqual(goal["kind"], "ensures")
                    values = {x["name"]: json.loads(x["value"]) for x in goal["counterexample"]}
                    self.assertTrue(mutants[name](**values), values)

    def test_proofs(self):
        for group, names in PROOFS.items():
            with self.subTest(group=group):
                self.verify(HERE / f"{group}.kova", names.split())

    def test_counterexamples(self):
        for group, mutants in MUTANTS.items():
            with self.subTest(group=group):
                self.verify(HERE / f"{group}_mutants.kova", list(mutants), mutants=mutants)

    def test_fixed_buffer_remaining(self):
        self.verify(STD / "alloc/alloc.kova", ["remaining"], "--fn", "remaining")

    def test_std_helpers(self):
        # Verify the actual standalone declarations with their own contracts.
        # The complete source files also depend on sibling package symbols.
        helpers = {
            "btree_min_keys": "btree/btree.kova",
            "btree_max_keys": "btree/btree.kova",
            "ring_can_push": "ring_buf/ring_buf.kova",
            "map_has_probe_headroom": "map.kova",
            "map_can_insert_reserved": "map.kova",
        }
        declarations = ["package fv_std_helpers"]
        for name, relative in helpers.items():
            source = (STD / "collections" / relative).read_text(encoding="utf-8")
            match = re.search(
                rf"^(?:@[^\n]+\n)+(?:pub )?fn {name}\([^{{]+\{{[^}}]+\}}", source, re.M
            )
            self.assertIsNotNone(match, name)
            declarations.append(match.group())
        with tempfile.TemporaryDirectory(dir=HERE) as tmp:
            path = Path(tmp) / "helpers.kova"
            path.write_text("\n\n".join(declarations) + "\n", encoding="utf-8", newline="\n")
            self.verify(path, list(helpers))


class SourceAnchors(unittest.TestCase):
    """Flag drift in the branches, constants and update order modeled above."""

    def anchors(self, relative, *fragments, function=None):
        source = (ROOT / relative).read_text(encoding="utf-8")
        source = re.sub(r"//[^\n]*", "", source)
        if function:
            # Limit matches to this declaration. Ignore formatting and comments.
            start = re.search(rf"^[ \t]*(?:pub )?fn {function}\b", source, re.M)
            self.assertIsNotNone(start, f"{relative} missing {function}")
            source = re.split(r"^[ \t]*(?:pub )?fn \w+", source[start.end():], 1, re.M)[0]
        body = "".join(source.split())
        for fragment in fragments:
            _, found, body = body.partition("".join(fragment.split()))
            self.assertTrue(found, f"Review {relative} {function or ''} for drift at {fragment!r}")

    def test_regions(self):
        self.anchors("std/alloc/alloc.kova", "const BUFFER_BYTES: i64 = 512",
                     "impl Allocator for FixedBufferAllocator",
                     "let start = layout_round_up(self.used, layout.align)",
                     "start.checked_add(layout.size)", "if end > self.capacity", "self.used = end")
        self.anchors("std/alloc/alloc.kova", "pub fn reset(mut self) -> void { self.used = 0 }")
        arena = "std/mem/scope_arena.kova"
        self.anchors(arena, "(*st).completed_used + ((*st).cur_ptr - (*st).chunk_start)", function="scope_used")
        self.anchors(arena, "let need_u = region_core.advance(pad_u, builtin.bitcast[u64](bytes))",
                     "if need_u > builtin.bitcast[u64]((*st).end_ptr.wrapping_sub(cur))",
                     "(*st).cur_ptr = cur.wrapping_add(builtin.bitcast[i64](need_u))", function="scope_state_bump")
        self.anchors(arena, "const SCOPE_CHUNK_HDR: i64 = 16")
        self.anchors(arena, "limit > 9223372036854775791", function="scope_arena_init")
        self.anchors(arena, "region_core.padding(builtin.bitcast[u64](address), builtin.bitcast[u64](alignment))",
                     function="scope_pad")
        core = "std/mem/region_core.kova"
        self.anchors(core, "return (0 as u64).wrapping_sub(address) & (alignment - 1)", function="padding")
        self.anchors(core, "return pad + bytes", function="advance")
        self.anchors(core, "if capacity == 65536 && remaining >= 262144 { return 262144 }",
                     "if capacity == 262144 && remaining >= 1048576 { return 1048576 }",
                     "if capacity <= remaining / 2 { return capacity * 2 }", "return remaining", function="growth")
        self.anchors(core, "if remaining - bytes < alignment - 1 { return remaining }",
                     "if size < bytes || size - bytes < alignment - 1 { return bytes + (alignment - 1) }",
                     "return size", function="chunk")
        self.anchors(core, "return active + size", function="activate")
        self.anchors(arena, "let pad_u = scope_pad(base, alignment)",
                     "if pad_u > (0 as u64).wrapping_sub(1) - base_u { return None }",
                     "if region_core.advance(pad_u, builtin.bitcast[u64](bytes)) > builtin.bitcast[u64](size) { return None }",
                     "return Some(builtin.bitcast[i64](pad_u))", function="scope_aligned_pad")
        self.anchors(arena, "let remaining = (*st).limit - (*st).activated", "if bytes > remaining",
                     "let mut next = ptr_load[i64]((*st).head, 0)", "if next != 0",
                     "size = ptr_load[i64](next, 1) - SCOPE_CHUNK_HDR",
                     "match scope_aligned_pad(next.wrapping_add(SCOPE_CHUNK_HDR), bytes, size, alignment)",
                     "Some(p) => { pad = p; reuse_fits = true }", "if !reuse_fits",
                     "if alignment > 16 && remaining - bytes < alignment - 16",
                     "let target = region_core.growth((*st).capacity, remaining)",
                     "size = region_core.chunk(target, bytes, alignment, remaining)",
                     "let alloc_bytes = size + SCOPE_CHUNK_HDR",
                     "let Some(p) = scope_aligned_pad(next.wrapping_add(SCOPE_CHUNK_HDR), bytes, size, alignment)",
                     "return Err(ArenaErr.BudgetExceeded)", "pad = p", "(*st).reserved += size",
                     "let address = chunk_start.wrapping_add(pad)", "(*st).activated = region_core.activate((*st).activated, size, (*st).limit)", "(*st).completed_used = scope_used(st)",
                     "(*st).cur_ptr = address.wrapping_add(bytes)", function="scope_state_bump_slow")
        self.anchors(arena, "(*st).generation = keel_resource_next_incarnation()", "scope_state_finish_reset",
                     function="scope_state_reset")
        self.anchors(arena, "(*st).cur_ptr = (*st).chunk_start", "(*st).completed_used = 0",
                     function="scope_state_finish_reset")
        self.anchors("runtime/native/rt_mem_storage.c", "keel_resource_next_incarnation(void)",
                     "if (tls_next == tls_limit)", "if (last > UINT64_MAX - 4096)",
                     "tls_next = last", "return ++tls_next")

    def test_pool(self):
        pool = "std/mem/object_pool.kova"
        self.anchors("std/mem/handle_core.kova", "return word == (4294967296 | generation)",
                     "if current == 4294967295 { return 0 }", "return current + 1")
        self.anchors(pool, "POOL_MAX_SLOTS: i64 = 2147483647")
        self.anchors(pool, "if self.free_head != POOL_FREE_NONE", "self.free_head = pool_meta_next_free",
                     "generation: slot_gen", "self.slot_count += 1", "generation: 1", function="acquire_slot")
        self.anchors(pool, "let next: u32 = handle_core.recycle(cur)",
                     "pool_meta_store_gen(self.meta_addr, idx, next)", "if next != 0",
                     "pool_meta_store_next_free(self.meta_addr, idx, self.free_head)", "self.free_head = idx",
                     "self.retired += 1", function="bump_and_recycle")
        self.anchors(pool, "self.acquire_slot()", "self.live_len += 1", function="try_insert")
        self.anchors(pool, "self.bump_and_recycle(h.index)", "self.live_len -= 1", function="try_remove")
        self.anchors(pool, "POOL_FLAG_OCCUPIED: u32 = 1")
        self.anchors(pool, "ptr_load[u32](pool_meta_addr(base, idx), 0)", function="pool_meta_gen")
        self.anchors(pool, "ptr_load[u32](pool_meta_addr(base, idx) + 4, 0)", function="pool_meta_flags")
        self.anchors(pool, "ptr_load[u64](pool_meta_addr(base, idx), 0)", function="pool_meta_gen_and_flags")
        self.anchors(pool, "if h.generation == 0 { return Err(PoolError.StaleHandle) }",
                     "if idx64 >= self.slot_count { return Err(PoolError.InvalidIndex) }",
                     "let word = pool_meta_gen_and_flags(self.meta_addr, h.index)",
                     "if handle_core.occupied(word, builtin.to[u64](h.generation)) { return Ok(void) }",
                     "let flags = pool_meta_flags(self.meta_addr, h.index)",
                     "if (flags & POOL_FLAG_OCCUPIED) == 0 { return Err(PoolError.AlreadyRemoved) }",
                     "let cur_gen = pool_meta_gen(self.meta_addr, h.index)",
                     "if cur_gen != h.generation { return Err(PoolError.StaleHandle) }", "return Ok(void)",
                     function="validate")

    def test_slotmap(self):
        slots = "std/collections/slotmap.kova"
        self.anchors(slots, "self.occupied.index_set(slot, self.len() + 1)", "self.owners.push(slot)",
                     function="insert_reserved")
        self.anchors(slots, "self.owners.swap_remove(dense)",
                     "if dense < self.owners.len() { self.occupied.index_set(self.owners.index_get(dense), dense + 1,)",
                     "self.occupied.set(index, 0)", "if self.bump(index) { self.free.push(index) }",
                     "self.values.swap_remove(dense)", function="remove_live")
        self.anchors("std/collections/slot_core.kova", "if current == 4294967295 { return 0 }",
                     "return current + 1", function="successor")
        self.anchors(slots, "let next: u32 = slot_core.successor(current)",
                     "let reusable = next != 0", "self.generations.set(index, next)", "return reusable", function="bump")
        self.anchors(slots, "key.instance != self.tag", "if slot_entry == 0",
                     "if raw_gen == 0 || raw_gen != key.generation { return -1 }",
                     "return slot_entry - 1", function="resolve_dense")

    def test_rings(self):
        self.anchors("std/collections/ring_buf/ring_buf.kova", "queue: Deque[T]",
                     "return self.queue.push_back_reserved(move value)", "return self.queue.pop_front()")
        deque = "std/collections/deque_heap.kova"
        self.anchors("std/collections/ring_core.kova", "let tail = cap - head",
                     "if index < tail { return head + index }", "return index - tail",
                     "if head == cap - 1 { return 0 }", "return head + 1",
                     "return length + 1", "return length - 1")
        self.anchors(deque, "return ring_core.physical(self.head, index, self.cap)", function="physical")
        self.anchors(deque, "return length < cap", function="deque_has_room")
        self.anchors(deque, "if !deque_has_room(length, self.capacity()) { return -1 }",
                     "let slot = ring_core.physical(self.head, length, self.cap)",
                     "self.count = ring_core.pushed(length, self.cap)", function="push_back_reserved_metadata")
        self.anchors(deque, "let slot = self.push_back_reserved_metadata()", "if slot < 0",
                     "slots.write(slot, move value)", function="push_back_reserved")
        self.anchors(deque, "if length == 0 { return -1 }",
                     "let slot = self.head",
                     "self.head = ring_core.popped_head(slot, length, self.cap)",
                     "self.count = ring_core.popped(length)",
                     function="pop_front_metadata")
        self.anchors(deque, "let slot = self.pop_front_metadata()", "if slot < 0 { return None }",
                     "return Some(unsafe { slots.read(slot) })",
                     function="pop_front")
        self.anchors("std/collections/ring_buf_inline.kova", "if self.is_full()", "self.append_reserved(move value)",
                     "let tail = ring_core.physical(self.head, self.length, self.capacity())",
                     "self.length = ring_core.pushed(self.length, self.capacity())")
        self.anchors("std/collections/ring_buf_inline.kova", "if self.is_empty() { return None }",
                     "let old = self.storage().read(self.head)",
                     "self.head = ring_core.advance(self.head, self.capacity())",
                     "self.length = ring_core.popped(self.length)", "return Some(move old)",
                     function="pop")

    def test_small_vec(self):
        self.anchors("std/collections/inline_vec/inline_vec.kova", "import small_vec")
        self.anchors("std/collections/inline_vec/small_vec.kova", "import std.collections.{SmallVec}")
        vec = "std/collections/small_vec.kova"
        self.anchors(vec, "return self.heap.capacity() != 0", function="spilled")
        self.anchors(vec, "if target <= self.capacity()", "if target < 8 { 8 } else { target }",
                     "self.heap.reserve_total_observed", "self.inline.pop()", "self.heap.reverse()",
                     function="reserve_observed")
        self.anchors(vec, "self.reserve_observed(self.len() + 1, observer)", "return self.push_reserved(move value)",
                     function="try_push_observed")
        self.anchors(vec, "if self.spilled() { return self.heap.push_reserved(move value) }",
                     "return self.inline.push_reserved(move value)", function="push_reserved")

    def test_btree(self):
        tree = "std/collections/btree/btree.kova"
        self.anchors(tree, "fn btree_min_keys() -> i64 { return 3 }", "fn btree_max_keys() -> i64 { return 7 }")
        self.anchors(tree, "let minimum = btree_min_keys()", "let maximum = btree_max_keys()",
                     "let mut index = minimum + 1", "while index < maximum", "keys.take_at(index)",
                     "nodes[right_index].keys.push(move moved_key)", "index += 1", "keys.take_at(minimum)",
                     "nodes[child_index].keys.count = minimum", "keys.insert(child_position, move median_key)",
                     function="split_child")
        self.anchors(tree, "keys.remove(child_position)", "nodes[left_index].keys.push(move sep_key)",
                     "let mut index = 0", "while index < right_klen", "nodes[right_index].keys.take_at(index)",
                     "nodes[left_index].keys.push(move rk)", "index += 1", function="merge_children")

    def test_cmap(self):
        self.anchors("std/collections/slot_core.kova", "if empty { return used + 1 }", "return used",
                     function="after_insert")
        shard = "std/collections/cmap/cmap.kova"
        self.anchors(shard, "buckets: LockSlot[HashMap[i64, MapBucket[K, V]]]")
        self.anchors(shard, "table.insert(hash, bucket)", function="store_locked")
        table = "std/collections/map.kova"
        self.anchors(table, "fn map_min_capacity() -> i64 { return 8 }", "buckets = buckets * 2")
        self.anchors(table, "fn map_empty_slot() -> i64 { return -1 }", "fn map_tombstone_slot() -> i64 { return -2 }")
        self.anchors(table, "if map_group_epoch_load(data, backing, index / MAP_GROUP_LANES) != current",
                     "if control == MAP_EMPTY_BYTE", "return map_empty_slot()",
                     "if control == MAP_DELETED_BYTE", "return map_tombstone_slot()",
                     "return map_dense_index_load(data, index)",
                     function="map_read_slot")
        self.anchors(table, "map_initialize_metadata(slots)",
                     "capacity: buckets, length: 0, holes: 0, used: 0", function="initialize")
        self.anchors(table, "return used < capacity - capacity / 4", function="map_has_probe_headroom")
        self.anchors(table, "let mask = state.capacity - 1", "let mut start = hash & mask", "while true",
                     "let window = map_control_window(data, backing, start, state.capacity, current)",
                     "let empty = map_control_empty_lane(window, valid)",
                     "let tombstone = map_control_tombstone_lane(window, valid, stop)",
                     "if tombstone >= 0", "deleted = (start + tombstone) & mask",
                     "if empty >= 0", "return if deleted >= 0 { deleted } else { (start + stop) & mask }",
                     "start = (start + MAP_GROUP_LANES) & mask", function="probe")
        self.anchors(table, "map_initialize_metadata(state.slots)", "map_invalidate_slots(state.slots)",
                     "while index < state.length + state.holes", "if unsafe { (*slot_ptr).alive }",
                     "while map_read_slot(state.slots, dest) != map_empty_slot()", "dest = (dest + 1) & mask",
                     "map_write_entry_slot(state.slots, dest, index, hash)", "state.used = state.length", function="rebuild_slots")
        self.anchors(table, "map_delete_slot(state.slots, bucket)", "state.length -= 1",
                     "if state.length == 0", "map_invalidate_slots(state.slots)", "state.used = 0", function="finish_remove")
        self.anchors(table, "let mut bucket = self.probe(state, key, hash)",
                     "let mut dense = map_read_slot(state.slots, bucket)",
                     "next_used = slot_core.after_insert(state.used, state.capacity, dense == map_empty_slot())",
                     "dense == map_empty_slot() && !map_has_probe_headroom(next_used, state.capacity)",
                     "if state.length * 2 >= state.capacity { state.capacity * 2 } else { state.capacity }",
                     "self.rehash_checked(state, next_cap)", "bucket = self.probe(state, key, hash)",
                     "dense = map_read_slot(state.slots, bucket)",
                     "next_used = slot_core.after_insert(state.used, state.capacity, dense == map_empty_slot())", function="upsert_hashed")
        self.anchors(table, "map_write_entry_slot(state.slots, bucket, next, hash)",
                     "state.used = next_used", "state.length += 1", function="write_new_entry")


if __name__ == "__main__":
    unittest.main()
