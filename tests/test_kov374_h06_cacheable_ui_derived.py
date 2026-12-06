#!/usr/bin/env python3
"""Unit and replay tests for KOV-374 (H-06) Cacheable resource contract & UI derived memo."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from research.h06_cacheable_ui_derived.run_h06_cacheable_experiment import run_cacheable_contract_and_env_mutation_suite
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "E0-H06-CACHEABLE"


class TestKov374H06CacheableUiDerived(unittest.TestCase):
    def test_quota_failure_equivalence_and_8_env_mutations(self) -> None:
        rep = run_cacheable_contract_and_env_mutation_suite()
        self.assertTrue(rep["all_h06_contract_gates_passed"])
        self.assertEqual(rep["stale_hits_across_8_env_mutations"], 0)

    def test_pilot_and_confirm_replay(self) -> None:
        for run_name in ("pilot-20261206-r1", "confirm-20261206-r1"):
            rdir = RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            self.assertEqual(analyze_experiment_record(record, manifest=manifest), saved)


if __name__ == "__main__":
    unittest.main()
