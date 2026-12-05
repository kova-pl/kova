from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.c3_04_lazy_stub_linker.run_c3_04_experiment import verify_c3_04_oracle
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
EXEC_TMP_BASE = Path.home() / ".cache"


class TestC304LazyStubLinker(unittest.TestCase):
    def test_128pkg_sparse_6hot_zero_unused_download_and_wx_parity(self) -> None:
        EXEC_TMP_BASE.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_BASE) as tmp:
            oracle = verify_c3_04_oracle(Path(tmp))
        self.assertTrue(oracle["passed"], oracle)
        self.assertTrue(oracle["corrupt_rejected"])
        self.assertEqual(oracle["fetched_packages"], 6)
        self.assertEqual(oracle["untouched_packages"], 122)
        self.assertEqual(oracle["lazy_digest"], oracle["eager_gold_digest"])

    def test_committed_confirm_bundle_schema_and_gain(self) -> None:
        run_dir = REPO_ROOT / "research" / "runs" / "E0-C304-LAZY-STUB" / "confirm-20261205-r1"
        manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
        record = json.loads((run_dir / "experiment_record.json").read_text(encoding="utf-8"))
        summary = json.loads((run_dir / "analysis_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(validate_manifest_dict(manifest), [])
        self.assertEqual(validate_record_dict(record, manifest=manifest), [])
        comps = summary["paired_session_block_comparisons"]
        for wl in ("C3-04-sparse-6of128-hot-integration-test", "C3-04-sparse-12of128-branch-smoke-test"):
            row = comps[wl]["C_stub_plt_lazy_cas_wx_runtime_vs_A_eager_pull_all_128pkg_link_exec"]
            self.assertLessEqual(row["wall_ms"]["median_delta_pct"], -95.0)


if __name__ == "__main__":
    unittest.main()
