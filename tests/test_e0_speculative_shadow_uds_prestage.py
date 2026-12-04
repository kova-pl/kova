#!/usr/bin/env python3
"""Unit tests for E0-SPEC-SHADOW speculative shadow compilation and UDS two-phase commit."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.e0_speculative_shadow_uds_prestage.run_e0_spec_shadow_experiment import (
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    _build_spec_driver,
    verify_spec_shadow_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


class TestE0SpeculativeShadowUdsPrestage(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "speculative_shadow_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["passed"])
        self.assertEqual(oracle["v_initial"], 52)
        self.assertEqual(oracle["v_during_uncommitted"], 52)
        self.assertEqual(oracle["stale_hash_rejected_rc"], 21)
        self.assertEqual(oracle["v_after_commit"], 87)
        self.assertLessEqual(oracle["active_wx_pages_bounded"], 2)
        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_live_uncommitted_isolation_and_atomic_commit(self) -> None:
        work = Path.home() / ".cache" / "test_e0_spec_shadow"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            bin_file = _build_spec_driver(work)
            res = verify_spec_shadow_oracle(bin_file)
            self.assertTrue(res["passed"])
            self.assertGreaterEqual(res["superseded_slots_recycled"], 2)
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
