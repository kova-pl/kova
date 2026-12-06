#!/usr/bin/env python3
"""Unit and replay tests for KOV-354 (F-07) frontend buffering & writev study."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from research.f07_frontend_batch_inmem.run_f07_experiment import run_io_and_debugger_contract_suite
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict

REPO_ROOT = Path(__file__).resolve().parents[1]
F07_DIR = REPO_ROOT / "research" / "f07_frontend_batch_inmem"
F07_RUNS = REPO_ROOT / "research" / "runs" / "F-07"


class TestKov354F07FrontendBatchInmem(unittest.TestCase):
    def test_short_write_enospc_and_dwarf_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rep = run_io_and_debugger_contract_suite(Path(td))
            self.assertTrue(rep["all_contract_and_fault_gates_passed"])
            self.assertEqual(rep["fault_injection"]["enospc_orphan_temp_files"], 0)
            self.assertTrue(rep["dwarf_and_byte_equivalence"]["dwarf_subprogram_verified"])

    def test_pilot_and_confirm_replay(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261206-r1", "descriptive_low_sample_only"),
            ("confirm-20261206-r1", "stable_confirm_eligible"),
        ):
            rdir = F07_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            self.assertEqual(analyze_experiment_record(record, manifest=manifest), saved)
            dist = saved["per_workload_distributions"]["F07-frontend-3240chunks-emit"]["A_unbuffered_small_writes"]["wall_ms"]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)


if __name__ == "__main__":
    unittest.main()
