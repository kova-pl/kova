#!/usr/bin/env python3
"""KOV-1875 Formal Witness Tests: Manager Permissions, Lifecycle, ABA & CoW Isolation.

Verifies:
  1. Positive proofs (`tests/verify/v2_manager_lifecycle_witness.kova`) are 100% Z3-proved
     in pure Mode A (0 `@trusted_premise`, 0 `unknown`, every expected witness function proved).
  2. Positive witness spec executes cleanly at runtime (`kova run --sanitize=mem`), exercising
     concrete inputs (witnessing precondition satisfiability & zero-cost `@ghost` layout erasure).
  3. Negative counterexample corpus (`tests/verify/v2_manager_lifecycle_disproved.kova`) rejects
     all 16 safety violations with `exit 10`, `status == "failed"`, and concrete non-empty Z3
     counterexamples (never vacuously proved or `unknown`).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[2]


def find_kova_bin() -> Path:
    exe = "kova.exe" if os.name == "nt" else "kova"
    env_bin = os.environ.get("KOVA_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
        if os.name == "nt" and p.suffix.lower() != ".exe":
            for cand in (p.with_suffix(".exe"), Path(f"{p}.exe")):
                if cand.is_file():
                    return cand
    for rel in (
        f"build/local-dev/{exe}",
        f"build/macos-arm64-release/stage1-bin/{exe}",
        f"build/macos-arm64-release/{exe}",
        f"build/linux-x64-release/stage1-bin/{exe}",
        f"build/linux-x64-release/{exe}",
        f"build/windows-x64-release/stage1-bin/{exe}",
        f"build/windows-x64-release/{exe}",
        f"build/{exe}",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return cand
    raise FileNotFoundError("Could not locate compiled `kova` binary; set KOVA_BIN")


def find_z3_bin() -> str | None:
    z3_env = os.environ.get("Z3_BIN")
    if z3_env and shutil.which(z3_env):
        return shutil.which(z3_env)
    return shutil.which("z3")


EXPECTED_POSITIVE_FNS = {
    # Part A: Pooled Generational Slot Manager
    "pool_acquire",
    "pool_read_addr",
    "pool_write_unique",
    "pool_transfer",
    "pool_release",
    "pool_reuse",
    "pool_cow_clone",
    "pool_cow_write",
    "pool_cow_release",
    "pool_lifecycle_e2e_witness",
    # Part B: Plain / Unique Ownership Manager
    "owned_acquire",
    "owned_read_addr",
    "owned_write_unique",
    "owned_transfer",
    "owned_release",
    "owned_reset_epoch",
    "owned_reuse",
    "owned_destroy_arena",
    "owned_cow_clone",
    "owned_cow_write",
    "owned_cow_release",
    "owned_lifecycle_e2e_witness",
    # Part C: Heterogeneous Cross-Manager Handoff
    "pool_to_owned_transfer",
    "owned_to_pool_transfer",
}

# Map each negative test function to its EXACT sole expected failing VC goal name,
# ensuring every setup transition succeeds and the bug is caught for the intended reason.
EXPECTED_NEGATIVE_FNS = {
    # Category 1: Double-free
    "neg_pool_double_free_direct": "call_requires_p_release",
    "neg_pool_double_free_copied_handle": "call_requires_p_release",
    "neg_owned_double_free": "call_requires_o_release",
    # Category 2: Stale generation / ABA
    "neg_pool_aba_stale_read_after_reuse": "call_requires_p_read",
    "neg_pool_aba_stale_release_after_reuse": "call_requires_p_release",
    "neg_pool_reuse_without_gen_bump": "ensures_1",
    "neg_owned_aba_stale_epoch_after_reset": "call_requires_o_read",
    # Category 3: Expired permission / revoked lease / un-detached CoW write
    "neg_pool_use_after_transfer": "call_requires_p_read",
    "neg_owned_use_after_transfer": "call_requires_o_read",
    "neg_owned_use_after_arena_destroy": "call_requires_o_read",
    "neg_pool_reclaim_while_lease_active": "call_requires_p_release",
    "neg_owned_reclaim_while_lease_active": "call_requires_o_release",
    "neg_pool_cow_write_without_detach": "call_requires_p_write_unique",
    "neg_pool_cow_inplace_breaks_isolation": "ensures_1",
    "neg_owned_cow_write_without_detach": "call_requires_o_write_unique",
    "neg_owned_cow_inplace_breaks_isolation": "ensures_1",
}


class TestKovaManagerLifecycleWitness(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()
        cls.z3 = find_z3_bin()
        cls.witness_ok = ROOT / "tests/verify/v2_manager_lifecycle_witness.kova"
        cls.witness_bad = ROOT / "tests/verify/v2_manager_lifecycle_disproved.kova"

    def run_kova(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        return subprocess.run(
            [str(self.kova), *args],
            cwd=ROOT,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=120,
        )

    def test_positive_witness_all_proved_mode_a(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        res = self.run_kova(["verify", "--json", "--solver", self.z3, str(self.witness_ok)])
        self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
        payload = json.loads(res.stdout)
        self.assertEqual(payload["schema"], "kova.verify.v1")
        self.assertEqual(payload["status"], "proved")
        self.assertEqual(payload["summary"]["goals_failed"], 0)
        self.assertEqual(payload["summary"]["goals_unknown"], 0)
        self.assertEqual(payload["summary"]["trusted_premise_count"], 0)
        self.assertEqual(payload["trusted_premises"], [])

        proved_fns = {r["function"] for r in payload["results"]}
        missing = EXPECTED_POSITIVE_FNS - proved_fns
        self.assertEqual(missing, set(), f"Expected positive witness functions missing from verify output: {missing}")

        for r in payload["results"]:
            self.assertEqual(r["status"], "proved", f"Non-proved goal: {r}")
            self.assertFalse(r["has_trusted_premises"], f"Unexpected trusted premise in Mode A witness: {r}")
            self.assertLess(r["elapsed_ms"], 5000, f"Slow Z3 goal: {r}")

    def test_positive_witness_executable_runtime_and_ghost_erasure(self) -> None:
        res = self.run_kova(["run", "--sanitize=mem", str(self.witness_ok)])
        self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")

    def test_negative_counterexamples_disproved_with_concrete_models(self) -> None:
        if not self.z3:
            self.skipTest("z3 not installed in environment")
        for fn_name, expected_goal in EXPECTED_NEGATIVE_FNS.items():
            with self.subTest(fn=fn_name):
                res = self.run_kova(
                    ["verify", "--json", "--solver", self.z3, "--fn", fn_name, str(self.witness_bad)]
                )
                self.assertEqual(
                    res.returncode,
                    10,
                    f"Expected exit 10 (disproved) for {fn_name}: stdout={res.stdout}\nstderr={res.stderr}",
                )
                payload = json.loads(res.stdout)
                self.assertEqual(payload["status"], "failed", f"Expected failed status for {fn_name}: {payload}")
                self.assertEqual(payload["summary"]["goals_unknown"], 0, f"Unexpected unknown goal for {fn_name}: {payload}")
                failed = [r for r in payload["results"] if r["status"] == "failed"]
                self.assertEqual(
                    len(failed),
                    1,
                    f"Expected exactly 1 failed VC ({expected_goal}) for {fn_name}, got: {failed}",
                )
                self.assertEqual(
                    failed[0]["goal"],
                    expected_goal,
                    f"Wrong failed VC goal for {fn_name}: expected {expected_goal}, got {failed[0]}",
                )
                self.assertTrue(
                    bool(failed[0].get("counterexample")),
                    f"Expected concrete Z3 counterexample for {fn_name}, got: {failed[0]}",
                )


if __name__ == "__main__":
    unittest.main()
