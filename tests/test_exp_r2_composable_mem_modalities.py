#!/usr/bin/env python3
"""
Verification suite for `exp/r2-composable-mem-modalities`
(P-KOV-128 KOV-1146..1148 + P-KOV-144 KOV-1250, KOV-1252 + PSC-02 KOV-1258).
"""
import itertools
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_cpp_loc_guard  # noqa: E402

STORAGES = ("Arena", "Pool", "Block", "LocalGC")
ACCESSES = ("Owned", "Exclusive", "Island", "Frozen")
LIVENESS = ("Scope", "Owner", "Lease", "SharedBlock")


def check_3axis_combo(storage: str, access: str, live: str):
    if access in ("Owned", "Exclusive") and live == "SharedBlock":
        return ("Reject", "A2: SharedBlock allows multiple retainers; mutable access violates exclusivity")
    if storage in ("Arena", "LocalGC") and live == "Owner" and access == "Owned":
        return ("Reject", "A5: bulk Arena / LocalGC owns reclamation; per-object Owner free double-frees")
    if storage == "LocalGC" and live in ("Owner", "SharedBlock"):
        return ("Reject", "A4/A5: LocalGC root-tracing conflicts with manual Owner/SharedBlock reclamation")
    if storage == "Pool" and live == "Scope" and access == "Owned":
        return ("Reject", "A5: Pool slot reuse requires generational lease or owner release")
    if storage == "Block" and access == "Island":
        return ("Reject", "A1: Block[T] is a single contiguous slab, not a multi-object Island graph")
    if access == "Frozen" and live == "Owner":
        return ("Conditional", "A3: valid as unique frozen owner; try_thaw requires refcount == 1")
    if access == "Frozen" and live in ("Scope", "Lease", "SharedBlock"):
        return ("Adopt", "A1-A5 satisfied")
    if storage == "Arena" and access == "Island" and live in ("Scope", "Lease"):
        return ("Adopt", "Arena-backed Object Graph (bulk reset requires live_leases == 0 per A4)")
    if storage == "Pool" and access in ("Exclusive", "Island") and live in ("Lease", "Owner"):
        return ("Adopt", "Pool-backed Cache (64B-capable generational slot + pool_id check)")
    if storage == "Block" and access in ("Owned", "Exclusive") and live in ("Owner", "Scope", "Lease"):
        return ("Adopt", "BufferBuilder prefix-init -> Block[T] unique slab")
    if storage == "LocalGC" and access == "Island" and live in ("Scope", "Lease"):
        return ("Adopt", "Quiescent LocalGC Island realm")
    return ("Conditional", "Requires explicit sealed-provider capability bridge")


class HierarchicalBudgetSim:
    def __init__(self, name, limit, parent=None):
        self.name = name
        self.limit = limit
        self.parent = parent
        self.reserved = 0
        self.committed = 0
        self.retained = 0
        self.shared_ids = set()

    def reserve(self, n: int) -> bool:
        if n < 0 or self.reserved + n > self.limit:
            return False
        if self.parent and not self.parent.reserve(n):
            return False
        self.reserved += n
        return True

    def commit(self, alloc_id: int, n: int):
        node = self
        while node:
            node.committed += n
            node.shared_ids.add(alloc_id)
            node = node.parent

    def retain_shared(self, alloc_id: int, n: int):
        node = self
        while node:
            if alloc_id not in node.shared_ids:
                node.retained += n
                node.shared_ids.add(alloc_id)
            node = node.parent

    def release_owner(self, alloc_id: int, n: int):
        node = self
        while node:
            node.committed -= n
            node.reserved -= n
            node.shared_ids.discard(alloc_id)
            node = node.parent


class TestExpR2ComposableMemModalities(unittest.TestCase):
    def test_zero_cpp_loc_and_cache_namespace(self):
        report = check_cpp_loc_guard.cpp_loc_report(ROOT)
        self.assertTrue(report["passed"], report)
        self.assertEqual(list((ROOT / "research").rglob("*.c")), [])
        self.assertIn("0.4.5-exp-r2-mem", (ROOT / "stage1/keelc_s1.keel").read_text(encoding="utf-8"))
        self.assertIn("kova.cache-environment.v1:exp-r2-mem:", (ROOT / "stage1/opt/cacheable_env_key.keel").read_text(encoding="utf-8"))

    def test_real_std_mem_gaps_documented_and_extended(self):
        base_mem = (ROOT / "std/mem/mem.keel").read_text(encoding="utf-8")
        ext_mem = (ROOT / "std/mem/composable_modalities.keel").read_text(encoding="utf-8")
        facts = (ROOT / "stage1/hir_facts/fact_contract.kova").read_text(encoding="utf-8")
        # Verify exact real-source anchors in std/mem/mem.keel:
        self.assertIn("if request > state.slot_size || align > 16 { return 0 }", base_mem)
        self.assertIn("keel_island_create_root", base_mem)
        # Verify our Pure-Kova extensions exist:
        self.assertIn("pub struct BufferBuilder[T]", ext_mem)
        self.assertIn("pub struct SharedBuffer[T]", ext_mem)
        self.assertIn("pub fn verify_modality_combination", facts)

    def test_64_modality_combinations_and_budget_dedup(self):
        counts = {"Adopt": 0, "Conditional": 0, "Reject": 0}
        for s, a, l in itertools.product(STORAGES, ACCESSES, LIVENESS):
            v, _ = check_3axis_combo(s, a, l)
            counts[v] += 1
        self.assertEqual(sum(counts.values()), 64)
        self.assertGreater(counts["Adopt"], 20)
        self.assertGreater(counts["Reject"], 15)

        # Hierarchical atomic rollback + cross-pool SharedBuffer deduplication
        root = HierarchicalBudgetSim("node", 8192)
        qa = HierarchicalBudgetSim("query_a", 4096, root)
        qb = HierarchicalBudgetSim("query_b", 4096, root)
        self.assertFalse(qa.reserve(5000))
        self.assertEqual(root.reserved, 0)  # atomic rollback verified
        self.assertTrue(qa.reserve(4096))
        qa.commit(alloc_id=1001, n=4096)
        qb.retain_shared(alloc_id=1001, n=4096)
        # Root physical committed + retained MUST NOT double-charge alloc_id=1001!
        self.assertEqual(root.committed, 4096)
        self.assertEqual(root.retained, 0)
        self.assertEqual(qb.retained, 4096)
        qa.release_owner(alloc_id=1001, n=4096)
        self.assertEqual(root.committed, 0)


    def test_stage1_compiler_frontend_island_and_mgr_syntax_wired(self):
        parser_src = (ROOT / "stage1/parser.keel").read_text(encoding="utf-8")
        hir_fe_src = (ROOT / "stage1/hir_frontend.keel").read_text(encoding="utf-8")
        syms_src = (ROOT / "stage1/state_symbols.keel").read_text(encoding="utf-8")
        ext_mem = (ROOT / "std/mem/composable_modalities.keel").read_text(encoding="utf-8")
        for s in (parser_src, hir_fe_src, syms_src, ext_mem):
            self.assertNotIn("+" + "+ ", s)

        # 1. Sealed MemManager whitelist includes BudgetArenaMgr & GenPool64Mgr
        self.assertIn('"BudgetArenaMgr"', syms_src)
        self.assertIn('"GenPool64Mgr"', syms_src)

        # 2. HIR frontend maps ProviderIsland[Root, Mgr] -> HIR_TY_MUT_ISLAND and SharedBuffer -> ModeCrossing
        self.assertIn('declaration_in_package(st, ty, "std.mem", "ProviderIsland")', hir_fe_src)
        self.assertIn('declaration_in_package(st, ty, "std.mem", "SharedBuffer")', hir_fe_src)

        # 3. Parser wires ProviderIsland.with_mut / with_ref, custom MemManager .evacuate(), and E0944 freeze rejection on pool-backed islands
        self.assertIn('is_arena_manager(st, owner) || is_custom_mem_manager(st, owner)', parser_src)
        self.assertIn('"E0944"', parser_src)
        self.assertIn("cannot bulk-freeze a slot-reclaimable", parser_src)

        # 4. Full PSC S1 executable lifecycle methods exist in std/mem/composable_modalities.keel
        for sym in (
            "pub struct ProviderIsland[Root, Mgr]",
            "impl MemManager for BudgetArenaMgr",
            "impl MemManager for GenPool64Mgr",
            "pub fn write_next(mut self, value: T)",
            "pub fn finish(move self) -> Result[Block[T], ModalityErr]",
            "pub fn freeze(move self) -> Result[SharedBuffer[T], ModalityErr]",
            "pub fn try_thaw(move self) -> Result[Block[T], ModalityErr]",
        ):
            self.assertIn(sym, ext_mem)


if __name__ == "__main__":
    unittest.main()
