#!/usr/bin/env python3
"""Unit tests for E0-REL-THINLTO SemanticOptSummary cutoff, post-opt ICF, and linkat() CAS."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.e0_release_thinlto_summary_icf.run_e0_rel_thinlto_experiment import (
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    verify_release_thinlto_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


class TestE0ReleaseThinltoSummaryIcf(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "release_thinlto_summary_icf_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["passed"])
        self.assertTrue(oracle["non_inlined_edit_summary_cutoff_hit"])
        self.assertTrue(oracle["inlined_edit_invalidates_callers_accurately"])
        self.assertEqual(oracle["linkat_shared_inodes_verified"], 7)
        self.assertEqual(oracle["post_opt_icf_unique_machine_blobs"], 4)
        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_live_clang_o3_summary_cutoff_and_icf(self) -> None:
        work = Path.home() / ".cache" / "test_e0_rel_thinlto"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            res = verify_release_thinlto_oracle(work)
            self.assertTrue(res["passed"])
            self.assertEqual(res["post_opt_icf_dedup_pct"], 75.0)
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
