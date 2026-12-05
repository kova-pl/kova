from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.c3_03_distributed_parallel_linker.run_c3_03_experiment import verify_c3_03_oracle
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
EXEC_TMP_BASE = Path.home() / ".cache"


class TestC303DistributedParallelLinker(unittest.TestCase):
    def test_64pkg_cross_call_rel32_parity_vs_ld_gold_and_slack_invariance(self) -> None:
        EXEC_TMP_BASE.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_BASE) as tmp:
            oracle = verify_c3_03_oracle(Path(tmp))
        self.assertTrue(oracle["passed"], oracle)
        self.assertEqual(oracle["dist_digest"], oracle["gold_digest"])
        self.assertEqual(oracle["dist_inc_digest"], oracle["gold_inc_digest"])
        self.assertEqual(oracle["downstream_shifted_packages"], 0)

    def test_committed_confirm_bundle_schema_and_gain(self) -> None:
        run_dir = REPO_ROOT / "research" / "runs" / "E0-C303-DIST-LINK" / "confirm-20261205-r1"
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        record = json.loads((run_dir / "experiment_record.json").read_text(encoding="utf-8"))
        summary = json.loads((run_dir / "analysis_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(validate_manifest_dict(manifest), [])
        self.assertEqual(validate_record_dict(record, manifest=manifest), [])
        comps = summary["paired_session_block_comparisons"]
        inc_row = comps["C3-03-monorepo-64pkg-1pkg-incremental-link"][
            "C_global_addr_map_remote_inplace_pwrite_vs_A_centralized_pull_all_obj_ld_gold"
        ]
        self.assertLessEqual(inc_row["wall_ms"]["median_delta_pct"], -95.0)


if __name__ == "__main__":
    unittest.main()
