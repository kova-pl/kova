#!/usr/bin/env python3
"""Unit and replay tests for KOV-379 (R-22) ThinLTO StrongPlanDigest cache."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.r22_thinlto_plan_key.run_r22_experiment import run_strong_plan_collision_and_mutation_suite

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "R-22"


class TestKov379R22ThinLtoPlanKey(unittest.TestCase):
    def test_opaque_collision_and_mutation_safety(self) -> None:
        with tempfile.TemporaryDirectory(dir=str((Path.home() / ".cache" / "kovar_exec_tmp"))) as td:
            rep = run_strong_plan_collision_and_mutation_suite(Path(td))
            self.assertTrue(rep["all_r22_security_gates_passed"])
            self.assertEqual(rep["wrong_object_promotions"], 0)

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
