#!/usr/bin/env python3
"""Unit and replay integration tests for Kovar E0 research registry and harness (KOV-348)."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from research.harness.analyze_runs import (
    analyze_experiment_record,
    analyze_multiple_records,
    block_bootstrap_paired_ci,
    summarize_distribution,
)
from research.harness.e0_pilot_runner import (
    measure_directory_disk_usage,
    run_monitored_command,
)
from research.harness.schema_validator import (
    load_json,
    validate_capability_receipt_dict,
    validate_corpus_registry_dict,
    validate_manifest_dict,
    validate_record_dict,
)


class ResearchE0SchemaAndRegistryTests(unittest.TestCase):
    """Verify schemas, templates, and registries satisfy 05/07 invariants."""

    def test_templates_and_registries_validate_cleanly(self) -> None:
        manifest_tpl = load_json(REPO_ROOT / "research/templates/experiment_manifest.template.json")
        record_tpl = load_json(REPO_ROOT / "research/templates/experiment_record.template.json")
        receipt_tpl = load_json(REPO_ROOT / "research/templates/capability_receipt.template.json")
        corpus_reg = load_json(REPO_ROOT / "research/registry/corpus_c0_c7.json")

        self.assertEqual(validate_manifest_dict(manifest_tpl), [])
        self.assertEqual(validate_record_dict(record_tpl, manifest=manifest_tpl), [])
        self.assertEqual(validate_capability_receipt_dict(receipt_tpl), [])
        self.assertEqual(validate_corpus_registry_dict(corpus_reg), [])

    def test_pilot_or_confirm_manifest_rejects_tbd_placeholders(self) -> None:
        manifest = load_json(REPO_ROOT / "research/templates/experiment_manifest.template.json")
        manifest["phase"] = "pilot"
        manifest["pinned_revisions"]["host_observed_llvm_version"] = "TBD"
        errors = validate_manifest_dict(manifest)
        self.assertTrue(any("TBD/TODO" in e for e in errors), errors)

    def test_confirm_manifest_requires_frozen_pilot_calibrated_budget(self) -> None:
        manifest = load_json(REPO_ROOT / "research/templates/experiment_manifest.template.json")
        manifest["phase"] = "confirm"
        manifest["resource_budget"]["budget_basis"] = "bounded_pilot_initial"
        errors = validate_manifest_dict(manifest)
        self.assertTrue(any("calibrated_from_pilot_frozen" in e for e in errors), errors)

    def test_manifest_rejects_excessive_tuning_rounds_or_duplicate_primary_metric(self) -> None:
        manifest = load_json(REPO_ROOT / "research/templates/experiment_manifest.template.json")
        manifest["resource_budget"]["max_tuning_rounds"] = 5
        manifest["guardrail_metrics"].append(manifest["primary_metric"])
        errors = validate_manifest_dict(manifest)
        self.assertTrue(any("max_tuning_rounds" in e for e in errors), errors)
        self.assertTrue(any("duplicate" in e for e in errors), errors)

    def test_unmeasurable_io_cannot_be_zero_filled(self) -> None:
        pilot_dir = REPO_ROOT / "research/runs/E0-BASELINE-PILOT/pilot-20261204-r1"
        manifest = load_json(pilot_dir / "manifest.json")
        record = load_json(pilot_dir / "experiment_record.json")
        bad = copy.deepcopy(record)
        bad["raw_samples"][0]["io"]["proc_io_status"] = "unsupported"
        bad["raw_samples"][0]["io"]["os_read_bytes"] = 0
        errors = validate_record_dict(bad, manifest=manifest)
        self.assertTrue(any("never 0" in e for e in errors), errors)


class ResearchE0FailureAndStatisticsTests(unittest.TestCase):
    """Verify distinct failure handling, pilot/confirm isolation, and block bootstrap."""

    def test_candidate_failed_vs_invalid_environment_distinct_rules(self) -> None:
        pilot_dir = REPO_ROOT / "research/runs/E0-BASELINE-PILOT/pilot-20261204-r1"
        manifest = load_json(pilot_dir / "manifest.json")
        record = load_json(pilot_dir / "experiment_record.json")

        # 1. Attempting to hide candidate_failed from reliability counting must fail validation.
        hidden_fail = copy.deepcopy(record)
        cand_fail_sample = next(
            s for s in hidden_fail["raw_samples"] if s["outcome_kind"] == "candidate_failed"
        )
        cand_fail_sample["counted_against_candidate_reliability"] = False
        errors = validate_record_dict(hidden_fail, manifest=manifest)
        self.assertTrue(any("counted_against_candidate_reliability=true" in e for e in errors), errors)

        # 2. Using an unregistered ENV_* code for invalid_environment must fail validation.
        unreg_env = copy.deepcopy(record)
        env_sample = next(
            s for s in unreg_env["raw_samples"] if s["outcome_kind"] == "invalid_environment"
        )
        env_sample["failure_or_invalid_code"] = "ENV_UNREGISTERED_MYSTERY"
        errors_env = validate_record_dict(unreg_env, manifest=manifest)
        self.assertTrue(any("not preregistered" in e for e in errors_env), errors_env)

    def test_pilot_cannot_claim_adopted_and_cannot_pool_with_confirm(self) -> None:
        pilot_dir = REPO_ROOT / "research/runs/E0-BASELINE-PILOT/pilot-20261204-r1"
        manifest = load_json(pilot_dir / "manifest.json")
        record = load_json(pilot_dir / "experiment_record.json")

        bad_adopted = copy.deepcopy(record)
        bad_adopted["state"] = "adopted"
        errors = validate_record_dict(bad_adopted, manifest=manifest)
        self.assertTrue(any("cannot set state='adopted'" in e for e in errors), errors)

        confirm_stub = copy.deepcopy(record)
        confirm_stub["dataset_phase"] = "confirm"
        with self.assertRaises(ValueError):
            analyze_multiple_records([record, confirm_stub])

    def test_low_sample_p95_guard_and_session_block_bootstrap(self) -> None:
        low_dist = summarize_distribution([10.0, 11.0, 12.0, 13.0, 20.0], session_count=5)
        self.assertEqual(low_dist["p95_estimate_status"], "descriptive_low_sample_only")
        self.assertFalse(low_dist["tail_decision_eligible"])

        high_dist = summarize_distribution([float(i) for i in range(1, 31)], session_count=12)
        self.assertEqual(high_dist["p95_estimate_status"], "stable_confirm_eligible")
        self.assertTrue(high_dist["tail_decision_eligible"])

        # Session-block bootstrap must be deterministic for a fixed seed.
        blocks = {
            f"sess-{i}": [(100.0 + i, 80.0 + i), (102.0 + i, 81.0 + i)]
            for i in range(10)
        }
        ci_a = block_bootstrap_paired_ci(blocks, seed=42)
        ci_b = block_bootstrap_paired_ci(blocks, seed=42)
        self.assertEqual(ci_a, ci_b)
        self.assertEqual(ci_a["session_block_count"], 10)
        self.assertEqual(ci_a["paired_event_count"], 20)
        self.assertLess(ci_a["ci95_delta_pct"][1], 0.0)


class ResearchE0TelemetryAndReplayTests(unittest.TestCase):
    """Verify simultaneous process-tree memory, disk/inode accounting, and baseline replay."""

    def test_simultaneous_process_tree_memory_and_sequential_children(self) -> None:
        # Spawn two sequential children that each allocate ~16 MiB briefly, vs two concurrent children.
        seq_script = (
            "import subprocess, sys\n"
            "code = 'x = bytearray(16 * 1024 * 1024); import time; time.sleep(0.08)'\n"
            "for _ in range(2):\n"
            "    subprocess.run([sys.executable, '-c', code], check=True)\n"
        )
        par_script = (
            "import subprocess, sys\n"
            "code = 'x = bytearray(16 * 1024 * 1024); import time; time.sleep(0.12)'\n"
            "ps = [subprocess.Popen([sys.executable, '-c', code]) for _ in range(2)]\n"
            "for p in ps: p.wait()\n"
        )
        seq_obs = run_monitored_command(
            [sys.executable, "-c", seq_script],
            cwd=REPO_ROOT,
            sample_interval_ms=5,
        )
        par_obs = run_monitored_command(
            [sys.executable, "-c", par_script],
            cwd=REPO_ROOT,
            sample_interval_ms=5,
        )
        self.assertEqual(seq_obs["exit_code"], 0)
        self.assertEqual(par_obs["exit_code"], 0)
        self.assertGreaterEqual(par_obs["memory"]["max_concurrent_procs"], 3)
        # Concurrent tree peak RSS should exceed sequential tree peak RSS instead of summing sequential children.
        self.assertGreater(
            par_obs["memory"]["simultaneous_tree_peak_rss_kib"],
            seq_obs["memory"]["simultaneous_tree_peak_rss_kib"],
        )

    def test_disk_accounting_deduplicates_hardlinked_inodes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            f1 = tmp / "blob_a.bin"
            f2 = tmp / "blob_a_hardlink.bin"
            payload = b"kovar-cas-blob-" * 1024
            f1.write_bytes(payload)
            os.link(f1, f2)

            usage = measure_directory_disk_usage(tmp)
            self.assertEqual(usage["file_count"], 2)
            self.assertEqual(usage["unique_inode_count"], 1)
            self.assertEqual(usage["logical_bytes"], len(payload))
            self.assertGreaterEqual(usage["allocated_bytes"], len(payload))

    def test_committed_e0_pilot_baseline_replays_deterministically(self) -> None:
        pilot_dir = REPO_ROOT / "research/runs/E0-BASELINE-PILOT/pilot-20261204-r1"
        manifest = load_json(pilot_dir / "manifest.json")
        record = load_json(pilot_dir / "experiment_record.json")
        committed_summary = load_json(pilot_dir / "analysis_summary.json")

        self.assertEqual(validate_manifest_dict(manifest), [])
        self.assertEqual(validate_record_dict(record, manifest=manifest), [])

        recomputed = analyze_experiment_record(record, manifest=manifest)
        self.assertEqual(recomputed, committed_summary)
        self.assertFalse(recomputed["adoption_permitted_from_this_run"])
        self.assertEqual(recomputed["reliability_summary"]["total_candidate_failed"], 1)
        self.assertEqual(recomputed["reliability_summary"]["total_invalid_environment"], 1)


if __name__ == "__main__":
    unittest.main()
