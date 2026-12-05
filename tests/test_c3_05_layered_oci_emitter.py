from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.c3_05_layered_oci_emitter.run_c3_05_experiment import verify_c3_05_oracle
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
EXEC_TMP_BASE = Path.home() / ".cache"


class TestC305LayeredOciEmitter(unittest.TestCase):
    def test_4layer_oci_sha256_tarfile_unpack_exec_and_dedup(self) -> None:
        EXEC_TMP_BASE.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_BASE) as tmp:
            oracle = verify_c3_05_oracle(Path(tmp))
        self.assertTrue(oracle["passed"], oracle)
        self.assertTrue(oracle["layers_0_to_2_invariant"])
        self.assertEqual(oracle["v2_skipped_blobs"], 3)
        self.assertEqual(oracle["unpacked_oci_stdout"], oracle["monolithic_ref_stdout"])

    def test_committed_confirm_bundle_schema_and_gain(self) -> None:
        run_dir = REPO_ROOT / "research" / "runs" / "E0-C305-LAYERED-OCI" / "confirm-20261205-r1"
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        record = json.loads((run_dir / "experiment_record.json").read_text(encoding="utf-8"))
        summary = json.loads((run_dir / "analysis_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(validate_manifest_dict(manifest), [])
        self.assertEqual(validate_record_dict(record, manifest=manifest), [])
        comps = summary["paired_session_block_comparisons"]
        hot_row = comps["C3-05-oci-1line-hot-service-release"][
            "C_compiler_native_4layer_ustar_dedup_oci_vs_A_monolithic_static_tar_gzip_full_push"
        ]
        self.assertLessEqual(hot_row["wall_ms"]["median_delta_pct"], -85.0)
        self.assertLessEqual(hot_row["os_write_bytes"]["median_delta_pct"], -95.0)


if __name__ == "__main__":
    unittest.main()
