#!/usr/bin/env python3
"""Verification suite for Sectors A, B, C, and D:
  - Sector A (KOV-1228, KOV-1227): bind[T] .sema.json VOM facts, LSP ref & fail-closed mut/move/dyn guards
  - Sector B (KOV-405, KOV-403, KOV-1274, KOV-406): FrozenVersionSlot, Bytes<->SharedBuffer bridge, PageLease & SuspendFrameCancelLedger
  - Sector C (KOV-1194, KOV-1195): MVS borrow LLVM noalias/readonly/nocapture attrs & runtime/*.keel ThinLTO inline hinges
  - Sector D (KOV-48): Self-expiring `@expect(rule, reason = ...)` & W0112 unfulfilled_expect lint
"""

from __future__ import annotations

import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


class TestSectorsAbcdNextWave(unittest.TestCase):
    def test_sector_a_kov_1228_1227_bind_sema_facts_and_fail_closed_access(self) -> None:
        parser = (ROOT / "compiler/parser.keel").read_text()
        sema_json = (ROOT / "compiler/sema_json.keel").read_text()
        state_types = (ROOT / "compiler/state_types.keel").read_text()

        self.assertIn("st.bind_sites", parser)
        self.assertIn("source_kind", parser)
        self.assertIn("HIR_VOM_MUT_METHOD_FORBIDDEN", parser)
        self.assertIn("HIR_VOM_MUT_ARG_FORBIDDEN", parser)
        self.assertIn("HIR_VOM_MOVE_FORBIDDEN", parser)
        self.assertIn("HIR_VOM_DYN_FORBIDDEN", state_types)
        self.assertIn('\\"bind_projections\\"', sema_json)

    def test_sector_b_kov_405_403_1274_406_frozen_slot_page_lease_and_cancel_oracle(self) -> None:
        fvs = (ROOT / "std/mem/frozen_version_slot.keel").read_text()
        bridge = (ROOT / "std/bytes/shared_bridge.keel").read_text()

        self.assertIn("pub struct FrozenVersionSlot[T]", fvs)
        self.assertIn("pub struct FrozenLease[T]", fvs)
        self.assertIn("BudgetBackpressure", fvs)
        self.assertIn("pub fn try_admit_and_publish(", fvs)
        self.assertIn("pub fn shared_buffer_from_bytes(", bridge)
        self.assertIn("pub struct PageLease", bridge)
        self.assertIn("pub struct SuspendFrameCancelLedger", bridge)

    def test_sector_c_kov_1194_1195_mvs_llvm_attrs_and_rt_thinlto_inline(self) -> None:
        mvs_attrs = (ROOT / "compiler/opt/mvs_llvm_attrs.keel").read_text()
        lower_func = (ROOT / "compiler/llvm_lower_func.keel").read_text()
        thinlto = (ROOT / "compiler/opt/rt_thinlto_inline.keel").read_text()
        sync_abi = (ROOT / "runtime/sync/c_abi_exports.keel").read_text()
        sched_abi = (ROOT / "runtime/sched/c_abi_exports.keel").read_text()

        self.assertIn("noalias nonnull nocapture", mvs_attrs)
        self.assertIn("nonnull readonly nocapture", mvs_attrs)
        self.assertIn("mvs_borrowed_mut_self_llvm_ty", lower_func)
        self.assertIn("mvs_ref_param_llvm_attrs", lower_func)
        self.assertIn("pub fn is_thinlto_inlineable_rt_hinge(", thinlto)
        self.assertIn("@inline(always)", sync_abi)
        self.assertIn("@inline(always)", sched_abi)

    def test_sector_d_kov_48_self_expiring_expect_and_w0112_unfulfilled_lint(self) -> None:
        kinds = (ROOT / "compiler/kinds.keel").read_text()
        annotations = (ROOT / "compiler/annotations.keel").read_text()
        ann_eff = (ROOT / "compiler/annotation_effects.keel").read_text()
        sema_json = (ROOT / "compiler/sema_json.keel").read_text()

        self.assertIn("const POLICY_EXPECT: i64 = 4", kinds)
        self.assertIn('"expect"', annotations)
        self.assertIn("fn fulfill_active_expect(", ann_eff)
        self.assertIn("fn lint_unfulfilled_expects(", sema_json)
        self.assertIn("W0112", sema_json)


if __name__ == "__main__":
    unittest.main()
