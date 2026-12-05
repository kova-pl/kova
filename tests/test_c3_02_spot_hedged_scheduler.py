from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.c3_02_spot_hedged_scheduler.run_c3_02_experiment import verify_c3_02_oracle
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
EXEC_TMP_BASE = Path.home() / ".cache"


class TestC302SpotHedgedScheduler(unittest.TestCase):
    def test_spot_eviction_and_p90_hedged_straggler_oracle(self) -> None:
        EXEC_TMP_BASE.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_BASE) as tmp:
            oracle = verify_c3_02_oracle(Path(tmp))
        self.assertTrue(oracle["passed"], oracle)
        self.assertEqual(oracle["failed_tasks"], 0)
        self.assertGreaterEqual(oracle["hedge_wins"], 2)
        self.assertGreaterEqual(oracle["spot_failovers"], 1)
        self.assertLessEqual(oracle["hedge_ratio"], 0.10001)
        self.assertEqual(oracle["got_digest"], oracle["ref_digest"])

    def test_committed_confirm_bundle_schema_and_gain(self) -> None:
        run_dir = REPO_ROOT / "research" / "runs" / "E0-C302-SPOT-HEDGED" / "confirm-20261205-r1"
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        record = json.loads((run_dir / "experiment_record.json").read_text(encoding="utf-8"))
        summary = json.loads((run_dir / "analysis_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(validate_manifest_dict(manifest), [])
        self.assertEqual(validate_record_dict(record, manifest=manifest), [])
        comps = summary["paired_session_block_comparisons"]
        for wl in ("C3-02-spot-32cgu-straggler-dag", "C3-02-spot-64cgu-preemption-storm"):
            c_vs_a = comps[wl]["C_spot_hedged_p90_speculative_scheduler_vs_A_naive_round_robin_timeout_retry"]
            self.assertLessEqual(c_vs_a["wall_ms"]["median_delta_pct"], -90.0)


if __name__ == "__main__":
    unittest.main()
