#!/usr/bin/env python3
"""Regression tests for KOV-344 (H-05): Batch SCC switch, 3-tier StateRoot migration, and in-flight safety."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.h05_batch_scc_state_migration.abi_state_classifier import (
    FieldSpec,
    StructSchema,
    classify_and_synthesize_state_migration,
    compute_recompilation_closure,
)
from research.h05_batch_scc_state_migration.run_h05_experiment import (
    CLANGXX_BIN,
    CLANG_BIN,
    build_h05_binaries,
    run_stage_a_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = REPO_ROOT / "research" / "h05_batch_scc_state_migration"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "H-05"


class TestKov344H05BatchSccMigration(unittest.TestCase):
    def test_three_tier_schema_classifier_and_closure(self) -> None:
        s1 = StructSchema("S", 16, (FieldSpec("a", "int32_t", 0, 4), FieldSpec("b", "int64_t", 8, 8)))
        self.assertEqual(classify_and_synthesize_state_migration(s1, s1)["tier"], "TIER1_IN_PLACE")

        s2 = StructSchema(
            "S",
            24,
            (
                FieldSpec("b", "int64_t", 0, 8),
                FieldSpec("a", "int64_t", 8, 8),
                FieldSpec("c", "int64_t", 16, 8, has_default=True, default_val=99),
            ),
        )
        t2 = classify_and_synthesize_state_migration(s1, s2)
        self.assertEqual(t2["tier"], "TIER2_PROJECTED_MIGRATE")
        self.assertIn("keel_state_projector", t2["projector_c_source"])

        s3 = StructSchema("S", 32, s2.fields + (FieldSpec("fd", "raw_handle_t", 24, 8),))
        t3 = classify_and_synthesize_state_migration(s2, s3)
        self.assertEqual(t3["tier"], "TIER3_FAIL_CLOSED_REJECT")

        cl = compute_recompilation_closure(
            edited_bodies={"f0"},
            old_abi_sigs={"f0": "()->i64", "f1": "()->i64", "f2": "()->i64"},
            new_abi_sigs={"f0": "(i64)->i64", "f1": "()->i64", "f2": "()->i64", "f3": "()->i64"},
            callers_of={"f0": {"f1"}},
        )
        self.assertEqual(cl["recompile_closure"], ["f0", "f1", "f3"])

    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "batch_migration_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["all_proofs_passed"])
        self.assertEqual(oracle["proofs"]["M2_backend_inflight_zero_torn_epoch"]["transactional_batch_torn_calls"], 0)
        for sub, ph, st in (("pilot-20261204-r1", "pilot", "pilot_completed"), ("confirm-20261204-r1", "confirm", "adopted")):
            rd = RUNS_DIR / sub
            m = json.loads((rd / "manifest.json").read_text(encoding="utf-8"))
            r = json.loads((rd / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(r, manifest=m), [])
            self.assertEqual(m["phase"], ph)
            self.assertEqual(r["state"], st)

    @unittest.skipUnless(Path(CLANG_BIN).exists() and Path(CLANGXX_BIN).exists(), "LLVM 22 required")
    def test_live_concurrent_oracle_replay(self) -> None:
        work = Path.home() / ".cache" / "keel_h05_unittest"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            bins = build_h05_binaries(work)
            rep = run_stage_a_oracle(work, bins)
            self.assertTrue(rep["all_proofs_passed"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
