#!/usr/bin/env python3
"""Unit tests for E0-SIMD-OUTLINE AVX2+PCLMUL structural scanner and pipelined DAG."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.e0_simd_outline_pipelined_dag.run_e0_simd_outline_experiment import (
    EXP_ID,
    MOD_DIR,
    REPO_ROOT,
    _build_simd_driver,
    _generate_576fn_corpus,
    verify_simd_outline_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


class TestE0SimdOutlinePipelinedDag(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        oracle = json.loads((MOD_DIR / "simd_outline_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(oracle["passed"])
        self.assertEqual(oracle["verified_functions"], 576)
        self.assertGreater(oracle["token_reduction_pct"], 85.0)
        for phase in ("pilot-20261205-r1", "confirm-20261205-r1"):
            rdir = REPO_ROOT / "research" / "runs" / EXP_ID / phase
            m = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            rec = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(rec, manifest=m), [])

    def test_live_avx2_pclmul_oracle(self) -> None:
        work = Path.home() / ".cache" / "test_e0_simd_outline"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            bin_file = _build_simd_driver(work)
            corpus = work / "corpus"
            _generate_576fn_corpus(corpus)
            res = verify_simd_outline_oracle(work, bin_file, corpus)
            self.assertTrue(res["passed"])
            self.assertTrue(res["dag_pipeline_digest_matches_serialized_baseline"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
