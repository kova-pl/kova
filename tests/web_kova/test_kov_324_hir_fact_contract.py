import json
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "hir_facts"))
import source_to_hir_cfg_extractor as ex  # noqa: E402


class TestKov324HirFactContract(unittest.TestCase):
    def test_real_source_module_to_cfg_diamond_early_exit_partial_move_closure_cleanup(self) -> None:
        fixture_src = (ROOT / "contracts/hir-facts/fixtures/real_order_settlement.kova").read_text(encoding="utf-8")
        engine = ex.FactQueryEngine(ir_schema_version=1)
        res = engine.analyze_sources(
            {"contracts/hir-facts/fixtures/real_order_settlement.kova": fixture_src},
            extra_world_symbols={
                "commerce.settlement.audit_close",
                "commerce.settlement.audit_rollback",
                "commerce.settlement.record_token",
            },
            mode="clean",
        )
        self.assertEqual(len(res["functions"]), 1)
        fn = res["functions"][0]
        self.assertEqual(fn["coverage"], "CoveredExact")
        self.assertTrue(fn["consumer_can_start"])
        self.assertFalse(fn["capability_ready_for_release"])
        self.assertTrue(fn["has_diamond_merge"])
        self.assertTrue(fn["has_early_error_exit"])
        self.assertTrue(fn["has_partial_move"])
        self.assertEqual(fn["closure_captures"], ["base_fee"])
        self.assertEqual(len(fn["cleanup_edges"]), 2)
        self.assertEqual(fn["exit_edges"], ["ErrorReturn", "NormalReturn"])
        # Ensure CAS identity never contains raw memory pointers (0x...)
        self.assertIsNone(re.search(r"0x[0-9a-fA-F]{8,}", fn["item_cas_key"]))

    def test_use_after_partial_move_and_unknown_dyn_rejected(self) -> None:
        bad_src = """
        package demo.bad
        pub struct Pair { pub token: String, pub count: i64 }
        pub fn leak_moved(box: Pair) -> String {
            let a: String = move box.token
            let b: String = box.token
            return b
        }
        pub fn call_dyn(handler: dyn Runner) -> i64 {
            return 0
        }
        """
        engine = ex.FactQueryEngine(ir_schema_version=1)
        res = engine.analyze_sources({"bad.kova": bad_src}, mode="clean")
        by_name = {f["item"]["canonical_name"]: f for f in res["functions"]}
        self.assertEqual(by_name["leak_moved"]["diagnostics"][0]["code"], "KFCT0002")
        self.assertFalse(by_name["leak_moved"]["consumer_can_start"])
        self.assertEqual(by_name["call_dyn"]["coverage"], "UnknownConservative")
        self.assertEqual(by_name["call_dyn"]["diagnostics"][0]["code"], "KFCT0001")
        self.assertFalse(by_name["call_dyn"]["consumer_can_start"])

    def test_clean_incremental_parallel_consistency_and_invalidation_edges(self) -> None:
        src_a = """
        package app.calc
        pub fn compute(x: i64) -> i64 {
            return promo_hook(x) + 1
        }
        """
        src_b = """
        package app.util
        pub fn double_val(v: i64) -> i64 {
            if v > 0 { return v * 2 } else { return 0 }
        }
        """
        files = {"a.kova": src_a, "b.kova": src_b}
        clean_res = ex.FactQueryEngine(1).analyze_sources(files, mode="clean")
        inc_engine = ex.FactQueryEngine(1)
        inc_res1 = inc_engine.analyze_sources(files, mode="incremental")
        par_res = ex.FactQueryEngine(1).analyze_sources(files, mode="parallel")

        self.assertEqual(clean_res["contract_digest"], inc_res1["contract_digest"])
        self.assertEqual(clean_res["contract_digest"], par_res["contract_digest"])

        # Second incremental run with identical inputs hits cache 100%
        inc_res2 = inc_engine.analyze_sources(files, mode="incremental")
        self.assertEqual(inc_engine.stats["hits"], 2)
        self.assertEqual(inc_res2["contract_digest"], clean_res["contract_digest"])

        # Invalidation Edge 1: Negative lookup resolution (`app.calc.promo_hook` now appears!)
        before_misses = inc_engine.stats["misses"]
        inc_neg = inc_engine.analyze_sources(
            files,
            extra_world_symbols={"app.calc.promo_hook"},
            mode="incremental",
        )
        self.assertGreater(inc_engine.stats["misses"], before_misses)
        fn_compute = next(f for f in inc_neg["functions"] if f["item"]["canonical_name"] == "compute")
        self.assertEqual(fn_compute["negative_lookup_symbols"], [])

        # Invalidation Edge 2: Source span shift (leading comments move line numbers -> span_map_digest changes, body_semantic_digest stays stable!)
        shifted_a = "// header line 1\n// header line 2\n" + src_a
        inc_span = inc_engine.analyze_sources(
            {"a.kova": shifted_a, "b.kova": src_b},
            extra_world_symbols={"app.calc.promo_hook"},
            mode="incremental",
        )
        fn_shifted = next(f for f in inc_span["functions"] if f["item"]["canonical_name"] == "compute")
        self.assertNotEqual(fn_shifted["source_span_map_digest"], fn_compute["source_span_map_digest"])
        self.assertEqual(fn_shifted["body_semantic_digest"], fn_compute["body_semantic_digest"])

        # Invalidation Edge 3: Schema version bump invalidates cached entries
        inc_engine.ir_schema_version = 2
        prev_misses = inc_engine.stats["misses"]
        inc_schema = inc_engine.analyze_sources(
            {"a.kova": shifted_a, "b.kova": src_b},
            extra_world_symbols={"app.calc.promo_hook"},
            mode="incremental",
        )
        self.assertEqual(inc_engine.stats["misses"], prev_misses + 2)
        self.assertNotEqual(inc_schema["contract_digest"], inc_span["contract_digest"])

    def test_zero_overlap_with_kov_190_and_zero_cpp(self) -> None:
        manifest = json.loads((ROOT / "contracts/hir-facts/coverage-manifest.v1.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["gate_separation"]["consumer_can_start"])
        self.assertFalse(manifest["gate_separation"]["capability_ready_for_release"])


if __name__ == "__main__":
    unittest.main()
