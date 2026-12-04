#!/usr/bin/env python3
"""Unit and replay verification tests for KOV-345 (D3 / H-02) in-process ELF64 W^X hot-patch loader."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from research.h02_d3_hotpatch_loader.run_h02_d3_experiment import (
    CLANGXX,
    HOST_PATCH_DAEMON_CPP,
    run_stage_a_hotpatch_and_abi_guard,
)
from research.harness.analyze_runs import analyze_experiment_record
from research.harness.schema_validator import validate_manifest_dict, validate_record_dict


REPO_ROOT = Path(__file__).resolve().parents[1]
H02_RUNS = REPO_ROOT / "research" / "runs" / "H-02"


class TestKov345D3HotpatchLoader(unittest.TestCase):
    def test_live_state_preservation_wx_relocation_and_abi_rejection(self) -> None:
        cache_base = Path.home() / ".cache"
        cache_base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache_base) as td:
            tpath = Path(td)
            d_cpp = tpath / "daemon.cpp"
            d_exe = tpath / "daemon_exe"
            d_cpp.write_text(HOST_PATCH_DAEMON_CPP, encoding="utf-8")
            subprocess.run([CLANGXX, "-std=c++20", "-O2", "-rdynamic", str(d_cpp), "-ldl", "-o", str(d_exe)], check=True)
            rep = run_stage_a_hotpatch_and_abi_guard(d_exe, tpath / "oracle")
            self.assertTrue(rep["all_d3_hotpatch_gates_passed"])
            self.assertEqual(rep["epoch1_state_counter"], 1110)
            self.assertEqual(rep["epoch2_state_preserved_and_updated"], 1260)
            self.assertEqual(rep["incompatible_abi_rejected_cleanly"], "ABI_SIGNATURE_MISMATCH_REQUIRES_FULL_REBUILD")

    def test_pilot_and_confirm_replay_and_submillisecond_patch_latency(self) -> None:
        for run_name, exp_tail in (
            ("pilot-20261204-r1", "descriptive_low_sample_only"),
            ("confirm-20261204-r1", "stable_confirm_eligible"),
        ):
            rdir = H02_RUNS / run_name
            manifest = json.loads((rdir / "manifest.json").read_text(encoding="utf-8"))
            record = json.loads((rdir / "experiment_record.json").read_text(encoding="utf-8"))
            saved = json.loads((rdir / "analysis_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(validate_manifest_dict(manifest), [])
            self.assertEqual(validate_record_dict(record, manifest=manifest), [])
            replayed = analyze_experiment_record(record, manifest=manifest)
            self.assertEqual(replayed, saved)
            dist = replayed["per_workload_distributions"]["H02-single-fn-stateful-hotpatch"][
                "A_clang_dlopen_shared_lib"
            ]["wall_ms"]
            self.assertEqual(dist["p95_estimate_status"], exp_tail)

        confirm = json.loads((H02_RUNS / "confirm-20261204-r1" / "analysis_summary.json").read_text(encoding="utf-8"))
        b_med = confirm["per_workload_distributions"]["H02-single-fn-stateful-hotpatch"][
            "B_native_elf64_inproc_wx_loader"
        ]["wall_ms"]["median"]
        b_delta = confirm["paired_session_block_comparisons"]["H02-single-fn-stateful-hotpatch"][
            "B_native_elf64_inproc_wx_loader_vs_A_clang_dlopen_shared_lib"
        ]["wall_ms"]["median_delta_pct"]
        self.assertLessEqual(b_med, 2.0)
        self.assertLessEqual(b_delta, -90.0)


if __name__ == "__main__":
    unittest.main()
