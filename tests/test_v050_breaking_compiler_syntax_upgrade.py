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

INTENTIONAL_E0936_VIEW_NEG_TESTS = frozenset({
    "tests/stage1_conformance/core_i37_neg_view_storage.keel",
    "tests/stage1_conformance/core_i5_neg_view_escape.keel",
    "tests/stage1_conformance/core_i5_neg_view_new.keel",
    "tests/stage1_conformance/wb56_neg_comptime_view.keel",
    "tests/stage1_conformance/v05_neg_view_struct_retired_e0936.keel",
})

INTENTIONAL_E0973_AS_NEG_TESTS = frozenset({
    "tests/stage1_conformance/v05_neg_lossy_as_cast_e0973.keel",
})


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

        # Validate parity shell script syntax
        subprocess.run(
            ["bash", "-n", "scripts/verify_stage1_parity.sh"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )

    def test_stage1_golden_manifest_integrity_and_e0936_sentinels(self) -> None:
        from tests import stage1_golden_sentinels as sentinels

        manifest = sentinels.load_manifest()
        self.assertEqual(len(manifest["cases"]), 228)
        by_src = {c["source"]: c for c in manifest["cases"]}
        self.assertEqual(
            by_src["tests/stage1_conformance/core_i5_neg_view_new.keel"]["diagnostic"][0],
            "E0936",
        )
        self.assertEqual(
            by_src["tests/stage1_conformance/core_i5_neg_view_escape.keel"]["diagnostic"][0],
            "E0936",
        )
        self.assertEqual(
            by_src["tests/stage1_conformance/core_i37_neg_view_storage.keel"]["diagnostic"][0],
            "E0936",
        )

    def test_breaking_retirement_of_view_struct_across_entire_repo(self) -> None:
        agg_decl = (ROOT / "compiler/aggregates_decl.keel").read_text(encoding="utf-8")
        self.assertIn('"E0936"', agg_decl)
        self.assertIn("[HIR_VOM_VIEW_STRUCT_RETIRED]", agg_decl)

        for tree in ("compiler", "std", "rt", "x", "examples", "tests"):
            for p in sorted((ROOT / tree).rglob("*.keel")):
                rel = p.relative_to(ROOT).as_posix()
                code_lines = [
                    re.sub(r'"(?:\\.|[^"\\])*"', '""', line.split("//", 1)[0])
                    for line in p.read_text(encoding="utf-8").splitlines()
                ]
                code_only = "\n".join(code_lines)
                has_view_struct = bool(re.search(r"@view\s*(?:pub\s+)?struct\b", code_only))
                if rel in INTENTIONAL_E0936_VIEW_NEG_TESTS:
                    self.assertTrue(has_view_struct, f"expected intentional @view negative fixture in {rel}")
                else:
                    self.assertFalse(
                        has_view_struct,
                        f"legacy @view struct declaration still present in {rel}",
                    )

    def test_zero_one_arg_mut_island_across_entire_repo(self) -> None:
        for tree in ("compiler", "std", "rt", "x", "examples", "tests"):
            for p in sorted((ROOT / tree).rglob("*.keel")):
                rel = p.relative_to(ROOT).as_posix()
                for idx, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                    code = re.sub(r'"(?:\\.|[^"\\])*"', '""', line.split("//", 1)[0])
                    pos = 0
                    while True:
                        hit = code.find("MutIsland[", pos)
                        if hit < 0:
                            break
                        b_start = hit + len("MutIsland[")
                        depth = 1
                        j = b_start
                        top_commas = 0
                        while j < len(code) and depth > 0:
                            if code[j] == "[":
                                depth += 1
                            elif code[j] == "]":
                                depth -= 1
                            elif code[j] == "," and depth == 1:
                                top_commas += 1
                            j += 1
                        self.assertEqual(
                            top_commas,
                            1,
                            f"1-arg MutIsland[...] still present at {rel}:{idx}: {line.strip()}",
                        )
                        pos = j

    def test_first_class_bind_projection_escape_pinning_and_bind_mut_rejection(self) -> None:
        parser_src = (ROOT / "compiler/parser.keel").read_text(encoding="utf-8")
        prs_src = (ROOT / "compiler/parser_runtime_support.keel").read_text(encoding="utf-8")
        self.assertIn("fn parse_bind_projection(", parser_src)
        self.assertIn('"E0995"', parser_src)
        self.assertIn("[HIR_VOM_MUTABLE_BIND_FORBIDDEN]", parser_src)
        self.assertIn('"E0930"', parser_src)
        self.assertIn('"E0935"', parser_src)
        self.assertIn("cannot bulk-adopt `MutIsland", parser_src)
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
        self.assertIn("MutIsland[T, ArenaMgr].create_with_budget(", swap_src)
        self.assertIn("pub struct BufferBuilder[T]", blocks_src)
        self.assertIn("pub struct Block[T]", blocks_src)
        self.assertIn("pub struct SharedBuffer[T]", blocks_src)
        self.assertNotIn("import std.collections", blocks_src)

        self.assertIn('"BudgetArenaMgr"', syms_src)
        self.assertIn('"GenPool64Mgr"', syms_src)
        self.assertIn('declaration_in_package(st, ty, "std.mem", "SharedBuffer")', hir_fe)
        self.assertIn("is_arena_manager(st, owner) || is_custom_mem_manager(st, owner)", parser_src)
        self.assertIn('"E0944"', parser_src)

    def test_breaking_numeric_as_cast_retirement_across_compiler_std_x_examples_tests(self) -> None:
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
        for tree in ("compiler", "std", "x", "examples", "tests"):
            for p in sorted((ROOT / tree).rglob("*.keel")):
                rel = p.relative_to(ROOT).as_posix()
                hits = []
                for idx, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                    code = line.split("//", 1)[0]
                    code_no_str = re.sub(r'"(?:\\.|[^"\\])*"', '""', code)
                    if as_num_re.search(code_no_str):
                        hits.append((idx, line.strip()))
                if rel in INTENTIONAL_E0973_AS_NEG_TESTS:
                    self.assertTrue(hits, f"expected intentional numeric `as` cast in {rel}")
                else:
                    self.assertEqual(
                        hits,
                        [],
                        f"unmigrated numeric `as` cast in {rel}: {hits[:3]}",
                    )

    def test_v05_conformance_golden_fixtures_and_c12_z3_affine_prover(self) -> None:
        conf_dir = ROOT / "tests/stage1_conformance"
        expected_fixtures = [
            "v05_pos_bind_readonly_projection.keel",
            "v05_pos_bind_readonly_projection.stdout",
            "v05_pos_composable_island_blocks_evacuate.keel",
            "v05_pos_composable_island_blocks_evacuate.stdout",
            "v05_pos_verified_layout_and_entity_store.keel",
            "v05_pos_verified_layout_and_entity_store.stdout",
            "v05_neg_bind_let_mut_e0930.keel",
            "v05_neg_bind_escape_e0707.keel",
            "v05_neg_bind_unique_target_e0935.keel",
            "v05_neg_view_struct_retired_e0936.keel",
            "v05_neg_freeze_pool_island_e0944.keel",
            "v05_neg_adopt_mismatched_mgr_e0944.keel",
            "v05_neg_any_bit_pattern_bool_e0946.keel",
            "v05_neg_lossy_as_cast_e0973.keel",
            "v05_neg_bind_mut_forbidden_e0995.keel",
        ]
        for fname in expected_fixtures:
            self.assertTrue((conf_dir / fname).is_file(), f"missing conformance fixture {fname}")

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


    def test_opt1_mvs_dps_last_use_elision_storage_reuse_and_max_copy_bytes_e0956(self) -> None:
        state_core = (ROOT / "compiler/state_core.keel").read_text()
        annotations = (ROOT / "compiler/annotations.keel").read_text()
        agg_helpers = (ROOT / "compiler/aggregates_helpers.keel").read_text()
        move_flow = (ROOT / "compiler/move_flow.keel").read_text()
        lower_func = (ROOT / "compiler/llvm_lower_func.keel").read_text()
        lower_expr = (ROOT / "compiler/llvm_lower_expr.keel").read_text()
        lower_stmt = (ROOT / "compiler/llvm_lower_stmt.keel").read_text()
        blocks = (ROOT / "std/mem/blocks.keel").read_text()

        # @max_copy_bytes(N) compile-time budget gate (E0956)
        self.assertIn("max_copy_budget: StateCell", state_core)
        self.assertIn("max_copy_bytes", annotations)
        self.assertIn("fn estimate_static_type_bytes(", agg_helpers)
        self.assertIn("E0956", move_flow)

        # Destination-Passing Style (`dps_sret` > 16B) + in-place LET forwarding + Last-Use Move Elision
        self.assertIn("fn lil_dps_sret_candidate(", lower_func)
        self.assertIn("noalias nocapture writeonly sret(", lower_func)
        self.assertIn("fn lil_direct_call_into(", lower_expr)
        self.assertIn("fn lil_try_dps_or_last_use_let(", lower_stmt)
        self.assertIn("b.dps_out_ptr", lower_stmt)

        # Unique Storage Reuse on `Block[T]` and `SharedBuffer[T]`
        self.assertIn("pub fn map_in_place(", blocks)
        self.assertIn("pub fn into_unique_block_or_clone(", blocks)

    def test_opt2_bind_lazy_field_projection_and_sroa_inlinehint(self) -> None:
        parser = (ROOT / "compiler/parser.keel").read_text()
        lower_expr = (ROOT / "compiler/llvm_lower_expr.keel").read_text()
        ann_effects = (ROOT / "compiler/annotation_effects.keel").read_text()

        self.assertIn("fn is_pure_projection_kir(", parser)
        self.assertIn("fn lil_try_project_struct_field(", lower_expr)
        self.assertIn("inlinehint", ann_effects)
        self.assertIn("estimate_static_type_bytes", ann_effects)

    def test_opt3_proof_guided_llvm_metadata_invariant_load_and_loop_vectorize(self) -> None:
        lower_emit = (ROOT / "compiler/llvm_lower_emit.keel").read_text()
        lower_agg = (ROOT / "compiler/llvm_lower_aggregate.keel").read_text()
        lower_stmt = (ROOT / "compiler/llvm_lower_stmt.keel").read_text()
        kir_verify = (ROOT / "compiler/kir_verify.keel").read_text()
        verified_frame = (ROOT / "std/bytes/verified_frame.keel").read_text()
        mem_src = (ROOT / "std/mem/mem.keel").read_text()

        self.assertIn("fn lil_load_ext(", lower_emit)
        self.assertIn("!invariant.load", lower_emit)
        self.assertIn("getelementptr inbounds", lower_agg)
        self.assertIn("PTR_LOAD_VERIFIED_INVARIANT", kir_verify)
        self.assertIn("PTR_STORE_VERIFIED", kir_verify)
        self.assertIn("llvm.loop.vectorize.enable", lower_stmt)
        self.assertIn("pub fn read_element_verified[T](", verified_frame)
        self.assertIn("ptr_load_verified_invariant[T]", verified_frame)
        self.assertIn("pub fn __block_slab_load_immutable[T](", mem_src)

    def test_opt4_monomorphized_inline_always_word_cursor_allocators(self) -> None:
        mem_src = (ROOT / "std/mem/mem.keel").read_text()
        self.assertIn("pub fn alloc_fast_64(", mem_src)
        self.assertIn("fn budget_arena_alloc_slow(", mem_src)
        self.assertIn("pub fn alloc_slot_fast(", mem_src)
        self.assertIn("fn gen_pool64_exhausted(", mem_src)
        self.assertIn("pub fn alloc_typed_fast[T, Mgr: MemManager](", mem_src)
        self.assertGreaterEqual(mem_src.count("@inline(always)"), 7)

    def test_opt5_contextual_integer_literal_inference_and_parser_denoising(self) -> None:
        parser = (ROOT / "compiler/parser.keel").read_text()
        lower_ops = (ROOT / "compiler/parser_lower_ops.keel").read_text()
        self.assertIn("let else_expected: i64 =", parser)
        self.assertIn("let shift_ctx_lhs: bool =", lower_ops)

        import re
        lit_cast_re = re.compile(
            r"builtin\.(?:truncate|lossy_to)\[(?:u8|u16|u32|u64)\]\(\s*\d+\s*\)"
        )
        for rel in [
            "std/csv/csv.keel",
            "std/dotenv/dotenv.keel",
            "std/json/project.keel",
            "std/text/lexer.keel",
            "x/toml/toml.keel",
            "x/yaml/yaml.keel",
        ]:
            txt = (ROOT / rel).read_text()
            self.assertEqual(
                lit_cast_re.findall(txt),
                [],
                f"unexpected residual literal cast wrapper in {rel}",
            )

        conf_dir = ROOT / "tests/stage1_conformance"
        self.assertTrue((conf_dir / "v05_pos_opt1_to_opt5_showcase.keel").is_file())
        self.assertEqual((conf_dir / "v05_pos_opt1_to_opt5_showcase.stdout").read_text(), "281\n")
        self.assertTrue((conf_dir / "v05_neg_max_copy_bytes_e0956.keel").is_file())
        parity_sh = (ROOT / "scripts/verify_stage1_parity.sh").read_text()
        self.assertIn("v05_pos_opt1_to_opt5_showcase.keel", parity_sh)
        self.assertIn("v05_neg_max_copy_bytes_e0956.keel", parity_sh)

if __name__ == "__main__":
    unittest.main()
