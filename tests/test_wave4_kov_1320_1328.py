#!/usr/bin/env python3
"""Verification suite for Wave 4 (KOV-1320, KOV-1321, KOV-1322, KOV-1324, KOV-1325, KOV-1326, KOV-1328)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
STEP1_GATE = ROOT / "benchmarks/b12_err_obs_overhead/p0_step1_gate.py"


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestWave4Kov1320To1328(unittest.TestCase):
    def test_kov_1322_step1_rejects_timing_at_or_above_budget(self) -> None:
        with patch.object(sys, "path", [str(STEP1_GATE.parent), *sys.path]):
            gate = _load_module("p0_step1_gate", str(STEP1_GATE))
        report = {
            "instruction_parity": True,
            "linux_oob_shm_recovery_contract": True,
            "idle_rss_drift_bytes": {"off": 0, "default": 0},
            "wasm_l0_bytes": 8192,
        }
        for overhead, expected in ((1.99, 0), (2.0, 1), (2.01, 1)):
            with self.subTest(overhead=overhead):
                samples = [10000, 10000]
                for index in range(5):
                    pair = [10000, round(10000 * (1 + overhead / 100))]
                    samples.extend(pair if index % 2 == 0 else reversed(pair))
                ticks = [tick for duration in samples for tick in (0, duration)]
                with (
                    patch.object(gate, "logged"),
                    patch.object(gate, "sample_idle", return_value=[0]),
                    patch.object(gate.time, "perf_counter_ns", side_effect=ticks),
                ):
                    timing = gate.measure_timing({"off": "off", "default": "default"}, None, 5, {})
                measured = dict(report, **timing)
                measured["passed"] = gate.gates_pass(measured)
                with (
                    patch.object(sys, "argv", [str(STEP1_GATE)]),
                    patch.object(gate, "compiler_path"),
                    patch.object(gate, "measure", return_value=measured),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    self.assertEqual(gate.main(), expected)

    def test_kov_1322_step1_requires_all_linux_recovery_cases(self) -> None:
        recovery = _load_module("p0_recovery", "benchmarks/b12_err_obs_overhead/p0_recovery.py")
        cases = {
            "abort": {"fatal": "SIGABRT"},
            "overflow": {"fatal": "ArithmeticOverflow"},
            "spin": {"classification": "reactor_stall_over_5ms"},
            "enospc": {"recovery_class": "running_snapshot"},
        }
        self.assertTrue(recovery.linux_recovery_passed(dict(cases, platform="linux")))
        self.assertFalse(recovery.linux_recovery_passed(dict(cases, platform="darwin")))
        for case in cases:
            with self.subTest(case=case):
                partial = dict(cases, platform="linux")
                del partial[case]
                self.assertFalse(recovery.linux_recovery_passed(partial))

    def test_kov_1322_step1_p0_gates_harness(self) -> None:
        if sys.platform not in ("linux", "darwin"):
            self.skipTest("Step 1 recovery requires a POSIX host")
        configured = os.environ.get("KOVA") or os.environ.get("KEEL_BIN")
        compiler = pathlib.Path(shutil.which(configured) or configured) if configured else ROOT / "build/dev-046/kova"
        if not compiler.is_file() or not shutil.which("node"):
            self.skipTest("Step 1 measurement requires Stage-1 and Node")
        container = os.getenv("KOVA_P0_LINUX_CONTAINER")
        linux_args = ["--linux-container", container] if container else []
        with tempfile.TemporaryFile(mode="w+") as output:
            result = subprocess.run(
                [sys.executable, STEP1_GATE, "--compiler", compiler.resolve(), "--runs", "5", *linux_args],
                cwd=ROOT, stdout=output, stderr=subprocess.STDOUT, text=True, timeout=300,
            )
            output.seek(0)
            try:
                report = json.load(output)
            except json.JSONDecodeError:
                output.seek(0)
                self.fail("".join(output.readlines()[-80:]))
        self.assertEqual(result.returncode, int(not report["passed"]))
        self.assertEqual(report["fast_path_extra_insns"], 0)
        self.assertTrue(report["instruction_parity"])
        self.assertEqual(report["optimized"]["llvm_optimization_level"], 2)
        self.assertIn("objdump", report["optimized"]["disassembler"].lower())
        for path in report["optimized"]["ok_paths"].values():
            self.assertEqual(path["extra_instructions"], 0)
            self.assertEqual(path["extra_branches"], 0)
            self.assertEqual(path["disassembly"]["off"], path["disassembly"]["default"])
        self.assertEqual(
            report["passed"],
            report["optimized"]["instruction_parity"]
            and report["always_on_overhead_within_2pct"]
            and report["linux_oob_shm_recovery_contract"],
        )
        self.assertEqual(report["idle_rss_drift_bytes"], {"off": 0, "default": 0})
        self.assertLessEqual(report["wasm_l0_bytes"], 8192)
        self.assertFalse(report["wasm_l0_task_envelope_present"])
        self.assertEqual(report["oob_recovery"][sys.platform]["overflow"]["fatal"], "ArithmeticOverflow")
        self.assertEqual(report["linux_oob_shm_recovery_contract"], sys.platform == "linux" or bool(container))

    def test_kov_1324_server_reference_and_kov_1325_goosedb_raftkv_chaos(self) -> None:
        srv = (ROOT / "examples/server_reference/main.kova").read_text()
        goose = (ROOT / "examples/goosedb_ref/main.kova").read_text()
        raft = (ROOT / "examples/raftkv_ref/main.kova").read_text()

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

        no_panic_probe = (ROOT / "tests/research/range_proof_no_panic.kova").read_text()
        no_panic_code = "\n".join(ln.split("//")[0] for ln in no_panic_probe.splitlines())
        self.assertNotIn("wrapping_", no_panic_code)
        self.assertTrue((ROOT / "tests/research/effect_no_block_probe.kova").is_file())
        self.assertTrue((ROOT / "tests/research/sched_lanes_priority_inversion.kova").is_file())

        # Production compiler must NOT prematurely expose `@no_block` or `@no_panic` before research sign-off
        annotations_keel = (ROOT / "compiler/annotations.kova").read_text()
        self.assertNotIn('"no_block"', annotations_keel)
        self.assertNotIn('"no_panic"', annotations_keel)


if __name__ == "__main__":
    unittest.main()
