#!/usr/bin/env python3
"""Unit tests for C2-07 (KOV-739) Persistent Zero-Relink UDS Test Host."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.c2_07_persistent_test_host.run_c2_07_experiment import (
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    verify_c2_07_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


class TestC207PersistentTestHost(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "persistent_test_host_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["passed"])
        self.assertEqual(oracle["initial_96_passed"], 96)
        self.assertEqual(oracle["trap_run_trapped"], 4)
        self.assertTrue(oracle["host_survived_same_pid"])
        self.assertEqual(oracle["post_recovery_impacted_passed"], 12)
        self.assertEqual(oracle["skipped_unaffected_tests"], 84)
        self.assertEqual(oracle["uds_digest"], oracle["monolithic_digest"])
        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_live_uds_wx_hotpatch_and_trap_recovery(self) -> None:
        work = Path.home() / ".cache" / "test_c2_07_host"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            res = verify_c2_07_oracle(work)
            self.assertTrue(res["passed"])
            self.assertTrue(res["host_survived_same_pid"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
