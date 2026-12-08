#!/usr/bin/env python3
from __future__ import annotations
import json, pathlib, re, subprocess, unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
CONTRACT_DIR = ROOT / "contracts" / "next-semantic-wave"


class TestNextSemanticWaveContracts(unittest.TestCase):
    def test_zero_diagnostic_code_collision_with_mainline_stage1(self) -> None:
        reg = json.loads((CONTRACT_DIR / "feature-register.kov1307.v1.json").read_text(encoding="utf-8"))
        reserved = set(reg["reserved_diagnostics"].keys())
        self.assertEqual(len(reserved), 46)
        existing = set()
        for p in (ROOT / "stage1").rglob("*.keel"):
            existing.update(re.findall(r"\b[EW]\d{4}\b", p.read_text(encoding="utf-8")))
        self.assertEqual(reserved & existing, set())

    def test_all_thirteen_contract_specs_signoffs_and_manifests_complete(self) -> None:
        for name in [
            "00-psc02-unified-typedhir-bmeta-facts.v2.md",
            "01-vom-readonly-bind-and-view-migration.v1.md",
            "02-composable-memory-modalities-and-budget.v1.md",
            "03-verified-layout-bit-validity-and-simd.v1.md",
            "04-entity-identity-and-nonescaping-mut-closure.v1.md",
            "05-disjoint-intervals-and-cancel-quiescence.v1.md",
            "06-mvs-progressive-cost-and-bmeta-contracts.v1.md",
            "07-t1-syntax-and-local-readability-s01-s08.v1.md",
            "08-cross-boundary-zerocopy-async-io-and-ffi.v1.md",
            "09-psc01-audit-psc03-arch-and-t8-effects-fv.v1.md",
            "10-f01-f05-framework-collab-and-kov1202.v1.md",
            "11-vom-wave2-mutable-rejection-and-ui-view.v1.md",
            "12-static-affine-interval-lean4-v2-and-leak-circuit.v1.md",
            "psc01-capability-audit.kov1246.v1.json",
            "mvs-e-agent-evaluation-signoff.v1.json",
        ]:
            self.assertTrue((CONTRACT_DIR / name).exists(), name)
        manifest = json.loads((CONTRACT_DIR / "experiment-manifest.kov1306.v1.json").read_text(encoding="utf-8"))
        self.assertEqual([t["topic_id"] for t in manifest["topics_t1_to_t8"]], ["T1", "T2", "T3", "T4", "T5", "T6", "T7", "T8"])
        self.assertEqual(manifest["external_validation_repository"]["repository"], "kova-pl/kova-validation")
        self.assertEqual(len(manifest["wave2_and_framework_extensions"]), 3)
        reg = json.loads((CONTRACT_DIR / "feature-register.kov1307.v1.json").read_text(encoding="utf-8"))
        self.assertEqual(len(reg["features"]), 13)
        self.assertEqual(len(reg["signed_off_research_evidences"]), 7)
        self.assertEqual(reg["cross_feature_arbitration_rules"], ["X1", "X2", "X3", "X4", "X5", "X6", "X7", "X8", "X9", "X10"])

    def test_fact_contract_v2_kov324_compat_and_cpp_loc_guard(self) -> None:
        kova_src = (ROOT / "stage1/hir_facts/fact_contract.kova").read_text(encoding="utf-8")
        self.assertNotIn("++", kova_src)
        self.assertIn("arbitrate_cross_feature_conflicts", kova_src)
        subprocess.run(["python3", "-m", "unittest", "tests/web_kova/test_kov_324_hir_fact_contract.py"], cwd=ROOT, check=True)
        proc = subprocess.run(["python3", "scripts/check_cpp_loc_guard.py"], cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertTrue(json.loads(proc.stdout)["passed"])


if __name__ == "__main__":
    unittest.main()
