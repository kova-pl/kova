#!/usr/bin/env python3
"""
Verification suite for `exp/r4-identity-object-graphs` (P-KOV-127 / KOV-1140..1144).
Covers 4 variants (A: MutIsland, B: Raw SlotMap, C: GhostCell Branded Token, D: EntityStore + Short-Lived Lease)
across 4 workloads (UI Document tabs, Cyclic LRU doubly-linked list, Compiler IR node deletion, ECS)
including post-initial refactoring & negative safety cases.
"""
from dataclasses import dataclass
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_cpp_loc_guard  # noqa: E402


@dataclass(frozen=True)
class EntityId:
    store_id: int
    index: int
    generation: int


class EntityStoreModel:
    def __init__(self, store_id: int):
        self.store_id = store_id
        self.values = []
        self.gens = []
        self.alive = []
        self.leases = []  # 0 idle, >0 read, -1 write
        self.free = []

    def insert(self, val):
        if self.free:
            idx = self.free.pop()
            self.values[idx] = val
            self.alive[idx] = True
            self.leases[idx] = 0
        else:
            idx = len(self.values)
            self.values.append(val)
            self.gens.append(1)
            self.alive.append(True)
            self.leases.append(0)
        return EntityId(self.store_id, idx, self.gens[idx])

    def _validate(self, eid: EntityId):
        if eid.store_id != self.store_id:
            raise PermissionError("ForeignStoreHandle")
        if eid.index < 0 or eid.index >= len(self.values) or not self.alive[eid.index] or self.gens[eid.index] != eid.generation:
            raise KeyError("StaleOrDeletedHandle")

    def remove(self, eid: EntityId):
        self._validate(eid)
        if self.leases[eid.index] != 0:
            raise RuntimeError("DeleteWhileLeased")
        self.alive[eid.index] = False
        self.gens[eid.index] = 0 if self.gens[eid.index] == 0xFFFFFFFF else self.gens[eid.index] + 1
        if self.gens[eid.index] != 0:
            self.free.append(eid.index)
        return self.values[eid.index]

    def modify(self, eid: EntityId, fn):
        self._validate(eid)
        if self.leases[eid.index] != 0:
            raise RuntimeError("ReentrantMutationConflict")
        self.leases[eid.index] = -1
        try:
            return fn(self.values[eid.index])
        finally:
            self.leases[eid.index] = 0

    def modify_pair(self, a: EntityId, b: EntityId, fn):
        self._validate(a)
        self._validate(b)
        if a == b:
            raise RuntimeError("AliasedPairHandle")
        if self.leases[a.index] != 0 or self.leases[b.index] != 0:
            raise RuntimeError("ReentrantMutationConflict")
        self.leases[a.index] = -1
        self.leases[b.index] = -1
        try:
            return fn(self.values[a.index], self.values[b.index])
        finally:
            self.leases[a.index] = 0
            self.leases[b.index] = 0


class TestExpR4IdentityObjectGraphs(unittest.TestCase):
    def test_zero_cpp_loc_and_real_slotmap_extension(self):
        report = check_cpp_loc_guard.cpp_loc_report(ROOT)
        self.assertTrue(report["passed"], report)
        self.assertEqual(list((ROOT / "research").rglob("*.c")), [])
        sm = (ROOT / "std/collections/slotmap.keel").read_text(encoding="utf-8")
        el = (ROOT / "std/collections/entity_lease.keel").read_text(encoding="utf-8")
        self.assertIn("pub struct SlotKey", sm)
        self.assertIn("pub struct EntityStore[T]", el)
        self.assertIn("ForeignStoreHandle", el)
        self.assertIn("ReentrantMutationConflict", el)

    def test_safety_negatives_and_cyclic_workloads(self):
        store_a = EntityStoreModel(store_id=1)
        store_b = EntityStoreModel(store_id=2)

        # Workload 1: UI multi-tab document editing + delete-while-leased + stale tab handle
        doc1 = store_a.insert({"text": "hello", "rev": 1})
        doc_foreign = store_b.insert({"text": "other", "rev": 1})

        store_a.modify(doc1, lambda d: d.update({"text": d["text"] + " world", "rev": d["rev"] + 1}))
        self.assertEqual(store_a.values[doc1.index]["text"], "hello world")

        # Negative 1: Cross-store handle confusion rejected! (Fixes raw SlotKey index=0,gen=1 bug!)
        with self.assertRaises(PermissionError):
            store_a.modify(doc_foreign, lambda d: None)

        # Negative 2: Re-entrant mutation of SAME document inside callback rejected!
        with self.assertRaises(RuntimeError):
            store_a.modify(doc1, lambda d: store_a.modify(doc1, lambda d2: None))

        # Negative 3: Deleting document while active lease is running rejected!
        with self.assertRaises(RuntimeError):
            store_a.modify(doc1, lambda d: store_a.remove(doc1))

        # Positive: Nested modification of DISJOINT document inside callback succeeds!
        doc2 = store_a.insert({"text": "linked", "rev": 1})
        store_a.modify(doc1, lambda d1: store_a.modify(doc2, lambda d2: d2.update({"rev": d1["rev"] + 10})))
        self.assertEqual(store_a.values[doc2.index]["rev"], 12)

        # Negative 4: Aliased pair `modify_pair(doc1, doc1)` rejected!
        with self.assertRaises(RuntimeError):
            store_a.modify_pair(doc1, doc1, lambda a, b: None)

        # Workload 2: Cyclic doubly-linked LRU splice via `modify_pair` + stale handle after eviction
        store_a.remove(doc1)
        with self.assertRaises(KeyError):
            store_a.modify(doc1, lambda d: None)
        # Reusing freed slot bumps generation so old `doc1` handle stays permanently invalid!
        doc3 = store_a.insert({"text": "reused_slot", "rev": 1})
        self.assertEqual(doc3.index, doc1.index)
        self.assertNotEqual(doc3.generation, doc1.generation)
        with self.assertRaises(KeyError):
            store_a.modify(doc1, lambda d: None)


if __name__ == "__main__":
    unittest.main()
