import json
import unittest
from pathlib import Path

from research.trv_formal_verif.r0_baseline.baseline_record import (
    EXPECTED_MAIN_SHA,
    HISTORICAL_VERIF_SHA,
    collect_baseline,
)


class TestTrvR0Baseline(unittest.TestCase):
    def setUp(self) -> None:
        self.repo_root = Path(__file__).resolve().parents[1]
        self.record = collect_baseline(self.repo_root)

    def test_git_baseline_matches_trv00(self) -> None:
        self.assertEqual(self.record["git"]["main_sha"], EXPECTED_MAIN_SHA)
        self.assertTrue(self.record["git"]["main_matches_trv00"])
        self.assertEqual(self.record["git"]["historical_verification_sha"], HISTORICAL_VERIF_SHA)
        self.assertFalse(self.record["git"]["obs_hunt_present_on_main"])

    def test_real_stage1_targets_exist_with_sha256(self) -> None:
        digests = self.record["source_digests"]
        for rel in (
            "stage1/hir.keel",
            "stage1/hir_modal.keel",
            "stage1/hir_cfg.keel",
            "stage1/annotation_recipes.keel",
        ):
            self.assertTrue(digests[rel]["exists"], f"missing {rel}")
            self.assertEqual(len(digests[rel]["sha256"]), 64)

    def test_toolchain_honesty_and_z3_available(self) -> None:
        tools = self.record["tools"]
        self.assertTrue(tools["python3"]["available"])
        self.assertTrue(tools["z3_cli"]["available"])
        self.assertTrue(tools["z3py"]["available"])
        # Missing tools must be reported honestly as unavailable
        self.assertIn("available", tools["lean"])
        self.assertFalse(self.record["preregistered_budget"]["paid_batch_runs_executed_in_r0"])

    def test_saved_baseline_json_is_valid(self) -> None:
        saved = self.repo_root / "research/trv_formal_verif/r0_baseline/baseline_record.json"
        self.assertTrue(saved.is_file())
        data = json.loads(saved.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], "trv.baseline_record.v1")
        self.assertEqual(data["issue"], "KOV-842")
        self.assertGreaterEqual(len(data["support_matrix"]), 6)
        self.assertEqual(set(data["project_responsibilities"].keys()), {"P-KOV-89", "P-KOV-90", "P-KOV-91"})


if __name__ == "__main__":
    unittest.main()
