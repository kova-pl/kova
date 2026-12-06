#!/usr/bin/env python3
"""Unit and replay tests for KOV-383 (R-26) dual-track PGO/BOLT separation."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict
from research.r26_pgo_bolt_split.run_r26_experiment import EXEC_TMP, build_and_verify_dual_pgo_suite

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS = REPO_ROOT / "research" / "runs" / "R-26"


class TestKov383R26PgoBoltSplit(unittest.TestCase):
    def test_corrupt_profile_rejected_and_dual_tracks_separated(self) -> None:
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP)) as td:
            rep = build_and_verify_dual_pgo_suite(Path(td))
            self.assertTrue(rep["all_r26_hygiene_gates_passed"])
            self.assertTrue(rep["corrupt_profile_explicitly_rejected"])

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
