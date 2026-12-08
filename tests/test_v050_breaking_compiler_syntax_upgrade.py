#!/usr/bin/env python3
"""End-to-end verification suite for `feat/v050-breaking-compiler-syntax-upgrade`."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class TestV050BreakingCompilerSyntaxUpgrade(unittest.TestCase):
    def test_compiler_and_std_boundary_audits_and_cpp_loc_guard(self) -> None:
        p1 = subprocess.run(
            ["python3", "scripts/audit_stage1_boundaries.py"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("Stage-1 boundary audit: PASS", p1.stdout)
        self.assertIn("0 cycles, 0 facade inversions, 0 layering violations", p1.stdout)

        p2 = subprocess.run(
            ["python3", "scripts/audit_std_core_boundaries.py"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("std core boundary audit: PASS", p2.stdout)
        self.assertIn("0 violation(s), 0 warning(s)", p2.stdout)

        p3 = subprocess.run(
            ["python3", "scripts/check_cpp_loc_guard.py"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        loc = json.loads(p3.stdout)
        self.assertTrue(loc["passed"])
        self.assertEqual(loc["cpp_loc"], 1718)

    def test_breaking_retirement_of_view_struct_across_compiler_std_rt_x(self) -> None:
        agg_decl = (ROOT / "compiler/aggregates_decl.keel").read_text(encoding="utf-8")
        self.assertIn('"E0936"', agg_decl)
        self.assertIn("[HIR_VOM_VIEW_STRUCT_RETIRED]", agg_decl)

        for tree in ("compiler", "std", "rt", "x"):
            for p in sorted((ROOT / tree).rglob("*.keel")):
                code_lines = [
                    re.sub(r'"(?:\\.|[^"\\])*"', '""', line.split("//", 1)[0])
                    for line in p.read_text(encoding="utf-8").splitlines()
                ]
                code_only = "\n".join(code_lines)
                self.assertIsNone(
                    re.search(r"@view\s*(?:pub\s+)?struct\b", code_only),
                    f"legacy @view struct declaration still present in {p.relative_to(ROOT)}",
                )

    def test_first_class_bind_projection_escape_pinning_and_bind_mut_rejection(self) -> None:
        parser_src = (ROOT / "compiler/parser.keel").read_text(encoding="utf-8")
        prs_src = (ROOT / "compiler/parser_runtime_support.keel").read_text(encoding="utf-8")
        self.assertIn("fn parse_bind_projection(", parser_src)
        self.assertIn('"E0995"', parser_src)
        self.assertIn("[HIR_VOM_MUTABLE_BIND_FORBIDDEN]", parser_src)
        self.assertIn('"E0930"', parser_src)
        self.assertIn('"E0935"', parser_src)
        self.assertIn("if ty < first_aggregate_type() && !type_reaches(st, ty, 3, 0)", prs_src)

    def test_breaking_unified_mut_island_root_mgr_aligned_blocks_and_evacuate(self) -> None:
        mem_src = (ROOT / "std/mem/mem.keel").read_text(encoding="utf-8")
        blocks_src = (ROOT / "std/mem/blocks.keel").read_text(encoding="utf-8")
        swap_src = (ROOT / "std/collections/cmap/swap_box.keel").read_text(encoding="utf-8")
        parser_src = (ROOT / "compiler/parser.keel").read_text(encoding="utf-8")
        syms_src = (ROOT / "compiler/state_symbols.keel").read_text(encoding="utf-8")
        hir_fe = (ROOT / "compiler/hir_frontend.keel").read_text(encoding="utf-8")

        self.assertIn("pub struct MutIsland[Root, Mgr]", mem_src)
        self.assertNotIn("pub struct MutIsland[Root] {", mem_src)
        self.assertIn("pub type ArenaIsland[Root] = MutIsland[Root, ArenaMgr]", mem_src)
        self.assertIn("pub struct BudgetArenaMgr", mem_src)
        self.assertIn("pub struct GenPool64Mgr", mem_src)
        self.assertIn("pub fn __block_slab_create(", mem_src)
        self.assertIn("MutIsland[T, ArenaMgr].create(", swap_src)
        self.assertIn("pub struct BufferBuilder[T]", blocks_src)
        self.assertIn("pub struct Block[T]", blocks_src)
        self.assertIn("pub struct SharedBuffer[T]", blocks_src)
        self.assertNotIn("import std.collections", blocks_src)

        self.assertIn('"BudgetArenaMgr"', syms_src)
        self.assertIn('"GenPool64Mgr"', syms_src)
        self.assertIn('declaration_in_package(st, ty, "std.mem", "SharedBuffer")', hir_fe)
        self.assertIn("is_arena_manager(st, owner) || is_custom_mem_manager(st, owner)", parser_src)
        self.assertIn('"E0944"', parser_src)

    def test_breaking_numeric_as_cast_retirement_across_compiler_std_x_and_derive_json(self) -> None:
        ops_src = (ROOT / "compiler/parser_lower_ops.keel").read_text(encoding="utf-8")
        dj_src = (ROOT / "compiler/derive_json.keel").read_text(encoding="utf-8")
        self.assertIn('"E0973"', ops_src)
        self.assertIn("[HIR_NUMERIC_CAST_AMBIGUOUS]", ops_src)
        self.assertNotIn('str_eq(caller_pkg, "keelc_stage1")', ops_src)
        self.assertNotIn(" as u64", dj_src)
        self.assertNotIn(" as i64", dj_src)
        self.assertNotIn(" as f32", dj_src)

        as_num_re = re.compile(
            r"\bas\s+(i8|i16|i32|i64|i128|isize|u8|u16|u32|u64|u128|usize|f32|f64)\b"
        )
        for tree in ("compiler", "std", "x"):
            for p in sorted((ROOT / tree).rglob("*.keel")):
                for idx, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                    code = line.split("//", 1)[0]
                    code_no_str = re.sub(r'"(?:\\.|[^"\\])*"', '""', code)
                    self.assertIsNone(
                        as_num_re.search(code_no_str),
                        f"unmigrated numeric `as` cast at {p.relative_to(ROOT)}:{idx}: {line.strip()}",
                    )

    def test_v05_annotations_c0_hir_facts_and_c12_z3_affine_prover(self) -> None:
        ann_src = (ROOT / "compiler/annotations.keel").read_text(encoding="utf-8")
        agg_hlp = (ROOT / "compiler/aggregates_helpers.keel").read_text(encoding="utf-8")
        fv_ir = (ROOT / "compiler/fv_contract_ir.keel").read_text(encoding="utf-8")
        fc_src = (ROOT / "compiler/hir_facts/fact_contract.kova").read_text(encoding="utf-8")
        sad_src = (ROOT / "compiler/static_affine_disjoint.keel").read_text(encoding="utf-8")
        mla_src = (ROOT / "rt/obs/modality_leak_attribution.keel").read_text(encoding="utf-8")

        for ann in ("any_bit_pattern", "error_boundary", "max_copy_bytes", "bounded_memory", "requires", "ensures"):
            self.assertIn(f'"{ann}"', ann_src)
        self.assertIn('"E0946"', agg_hlp)
        self.assertIn('"E0988"', fv_ir)
        self.assertIn("pub struct UnifiedProvenancePermRow", fc_src)
        self.assertIn("DIAG_E0996_UNPROVEN_STATIC_AFFINE_DISJOINTNESS", sad_src)
        self.assertIn("ModalityTelemetryWindow", mla_src)

        from tools.fv_verify.affine_interval_prover import prove_affine_stride_disjointness
        from tools.fv_verify.next_wave_v2_bridge import verify_next_wave_v2_obligations

        ok = prove_affine_stride_disjointness(
            worker_count=4, stride=64, width=64, base_offset=0, total_len=256
        )
        self.assertTrue(ok["proved"])
        self.assertIsNone(ok["diag_code"])

        bad = prove_affine_stride_disjointness(
            worker_count=4, stride=48, width=64, base_offset=0, total_len=256
        )
        self.assertFalse(bad["proved"])
        self.assertEqual(bad["diag_code"], "E0996")

        bridge = verify_next_wave_v2_obligations()
        self.assertTrue(bridge["zero_sorry_and_custom_axioms"])
        self.assertTrue(bridge["z3_smt_discharged"])


if __name__ == "__main__":
    unittest.main()
