#!/usr/bin/env python3
"""Regression tests for KOV-350 (F-02): Read-only mmap zero-copy KBM3 SoA layout & corruption safety."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import unittest

from research.f02_zerocopy_kbm3_mmap_layout.run_f02_experiment import (
    CLANG_BIN,
    _build_c_kbm3_driver,
    verify_kbm3_golden_and_corruption_oracle,
)
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
MOD_DIR = REPO_ROOT / "research" / "f02_zerocopy_kbm3_mmap_layout"
RUNS_DIR = REPO_ROOT / "research" / "runs" / "F-02"


class TestKov350F02ZerocopyKbm3(unittest.TestCase):
    def test_committed_oracle_and_runs_validate(self) -> None:
        rep = json.loads((MOD_DIR / "kbm3_mmap_oracle_report.json").read_text(encoding="utf-8"))
        self.assertTrue(rep["passed"])
        self.assertTrue(rep["zero_raw_host_pointers"])
        self.assertTrue(rep["rc_truncated_rejected"])
        self.assertTrue(rep["rc_unknown_version_rejected"])
        self.assertTrue(rep["rc_oob_arena_handle_rejected"])
        self.assertGreaterEqual(rep["disk_reduction_vs_json_pct"], 70.0)

        for sub, ph, st in (("pilot-20261204-r1", "pilot", "pilot_completed"), ("confirm-20261204-r1", "confirm", "adopted")):
            rd = RUNS_DIR / sub
            m = json.loads((rd / "manifest.json").read_text(encoding="utf-8"))
            r = json.loads((rd / "experiment_record.json").read_text(encoding="utf-8"))
            s = json.loads((rd / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(m), [])
            self.assertEqual(validate_record_dict(r, manifest=m), [])
            self.assertEqual(m["phase"], ph)
            self.assertEqual(r["state"], st)
            if ph == "confirm":
                comps = s["paired_session_block_comparisons"]
                self.assertLessEqual(
                    comps["F02-import-lookup-20pkg-4000sym"]["C_readonly_mmap_kbm3_soa_vs_A_json_payload_bmeta"]["wall_ms"]["median_delta_pct"],
                    -70.0,
                )

    @unittest.skipUnless(Path(CLANG_BIN).exists(), "Clang 22 required")
    def test_live_kbm3_corruption_rejection(self) -> None:
        work = Path.home() / ".cache" / "keel_f02_unittest"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            drv = _build_c_kbm3_driver(work)
            rep = verify_kbm3_golden_and_corruption_oracle(work, drv)
            self.assertTrue(rep["passed"])
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
