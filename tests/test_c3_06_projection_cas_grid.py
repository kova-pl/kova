from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.c3_06_projection_cas_grid.run_c3_06_experiment import verify_c3_06_oracle
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
EXEC_TMP_BASE = Path.home() / ".cache"


class TestC306ProjectionCasGrid(unittest.TestCase):
    def test_256cgu_append_and_middle_offset_shift_soundness_oracle(self) -> None:
        EXEC_TMP_BASE.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_BASE) as tmp:
            oracle = verify_c3_06_oracle(Path(tmp))
        self.assertTrue(oracle["passed"], oracle)
        self.assertEqual(oracle["v1_hits"], 252)
        self.assertEqual(oracle["v1_recompiled"], 4)
        self.assertEqual(oracle["v2_hits"], 224)
        self.assertEqual(oracle["v2_recompiled"], 32)
        self.assertEqual(oracle["got_digest"], oracle["ref_digest"])

    def test_committed_confirm_bundle_schema_and_gain(self) -> None:
        run_dir = REPO_ROOT / "research" / "runs" / "E0-C306-PROJ-CAS" / "confirm-20261205-r1"
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        record = json.loads((run_dir / "experiment_record.json").read_text(encoding="utf-8"))
        summary = json.loads((run_dir / "analysis_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(validate_manifest_dict(manifest), [])
        self.assertEqual(validate_record_dict(record, manifest=manifest), [])
        comps = summary["paired_session_block_comparisons"]
        for wl in (
            "C3-06-merge-queue-256cgu-append-unused-field",
            "C3-06-merge-queue-256cgu-insert-middle-field-offset-shift",
        ):
            row = comps[wl]["C_field_sig_projection_cas_spot_ram_ring_vs_A_package_closure_cas_rebuild"]
            self.assertLessEqual(row["wall_ms"]["median_delta_pct"], -90.0)


if __name__ == "__main__":
    unittest.main()
