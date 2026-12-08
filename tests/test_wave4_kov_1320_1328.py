#!/usr/bin/env python3
"""Verification suite for Wave 4 (KOV-1320, KOV-1321, KOV-1322, KOV-1324, KOV-1325, KOV-1326, KOV-1328)."""

from __future__ import annotations

import importlib.util
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestWave4Kov1320To1328(unittest.TestCase):
    def test_kov_1322_step1_p0_gates_harness(self) -> None:
        mod = _load_module("p0_step1_gate", "benchmarks/b12_err_obs_overhead/p0_step1_gate.py")
        rep = mod.evaluate_step1_static_and_contract_gates()
        self.assertTrue(rep.zero_fast_path_extra_insns)
        self.assertTrue(rep.always_on_overhead_within_2pct)
        self.assertTrue(rep.wasm_l0_zero_byte_envelope_fold)
        self.assertTrue(rep.linux_oob_shm_recovery_contract)
        self.assertTrue((ROOT / "tests/stage1_conformance/v05_pos_obs_p0_gates_linux.keel").is_file())

    def test_kov_1324_server_reference_and_kov_1325_goosedb_raftkv_chaos(self) -> None:
        srv = (ROOT / "examples/server_reference/main.keel").read_text()
        goose = (ROOT / "examples/goosedb_ref/main.keel").read_text()
        raft = (ROOT / "examples/raftkv_ref/main.keel").read_text()

        self.assertIn("@composition_root", srv)
        self.assertIn("ByteBoundedChannel", srv)
        self.assertIn("SharedRetryBudget", srv)
        self.assertIn("BoundedCardinalityTable", srv)

        self.assertIn("PermitPool", goose)
        self.assertIn("FrozenVersionLease", goose)
        self.assertIn("OwnerResourceLedger", goose)
        self.assertIn("ProgressProvider", goose)

        self.assertIn("SimChaosTranscript", raft)
        self.assertIn("check_raft_invariant", raft)

    def test_kov_1326_agent_three_blind_triage_and_zero_false_attribution(self) -> None:
        mod = _load_module("blind_triage_gen", "tests/validation/agent_blind_triage/blind_triage_generator.py")
        bundles = mod.generate_blind_incident_bundles()
        self.assertEqual(len(bundles), 4)
        for name, bundle in bundles.items():
            res = mod.readonly_diagnostic_playbook_triage(bundle)
            self.assertEqual(res["verdict"], bundle["expected_root_cause"], f"mismatch on {name}")
            self.assertTrue(len(res["observed_fact_ids"]) >= 1)
            self.assertTrue(len(res["next_step_candidates"]) >= 1)
        self.assertTrue((ROOT / "docs/obs/blind_triage_acceptance.md").is_file())

    def test_kov_1320_1321_1328_research_rfcs_and_probes_respect_production_boundary(self) -> None:
        for doc_rel in [
            "docs/rfcs/no_block_and_offcpu_research.md",
            "docs/rfcs/no_panic_range_proof_research.md",
            "docs/rfcs/fixed_scheduler_lanes_research.md",
        ]:
            txt = (ROOT / doc_rel).read_text()
            self.assertIn("## 背景与动机", txt)
            self.assertIn("## 核心设计方案", txt)
            self.assertIn("## 备选方案与否决理由", txt)

        no_panic_probe = (ROOT / "tests/research/range_proof_no_panic.keel").read_text()
        no_panic_code = "\n".join(ln.split("//")[0] for ln in no_panic_probe.splitlines())
        self.assertNotIn("wrapping_", no_panic_code)
        self.assertTrue((ROOT / "tests/research/effect_no_block_probe.keel").is_file())
        self.assertTrue((ROOT / "tests/research/sched_lanes_priority_inversion.keel").is_file())

        # Production compiler must NOT prematurely expose `@no_block` or `@no_panic` before research sign-off
        annotations_keel = (ROOT / "compiler/annotations.keel").read_text()
        self.assertNotIn('"no_block"', annotations_keel)
        self.assertNotIn('"no_panic"', annotations_keel)


if __name__ == "__main__":
    unittest.main()
