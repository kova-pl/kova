#!/usr/bin/env python3
"""KOV-1978 nested invariant coverage and branch-guard matrix.

Runs isolated `.kova` fixtures through `kova verify --json` and compares the
expected and observed goal count, goal origins, branch guards, and truncation
honesty. The emit-only pass is deterministic and solver-free; the solver pass
is included whenever a usable Z3 executable is discovered.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "tests/verify/kov1978_nested_invariant_matrix.json"
SDK_BIN = Path("C:/Users/jihua/kova-ci-parity-1091cec1/keel-llvm-sdk/bin")


def find_kova_bin() -> Path:
    candidates: list[Path] = []
    if os.environ.get("KOVA_BIN"):
        candidates.append(Path(os.environ["KOVA_BIN"]))
    # The task names this binary explicitly; prefer it over old worktree builds.
    candidates.append(Path("C:/Users/jihua/.gemini/antigravity/scratch/kova/build/win-rel/kova.exe"))
    for rel in (
        "build/win-rel/kova.exe",
        "build/win-rel/stage1-bin/kova.exe",
        "build/kova.exe",
        "build/kova",
    ):
        candidates.append(ROOT / rel)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("Could not locate a usable `kova` binary; set KOVA_BIN")


def find_z3_bin() -> Path | None:
    candidates: list[Path] = []
    if os.environ.get("Z3_BIN"):
        candidates.append(Path(os.environ["Z3_BIN"]))
    candidates.append(SDK_BIN / "z3.exe")
    candidates.append(SDK_BIN / "z3")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    found = shutil.which("z3")
    return Path(found) if found else None


def verify_env(kova: Path, z3: Path | None) -> dict[str, str]:
    env = os.environ.copy()
    env["KOVA_NO_CACHE"] = "1"
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    # The required SDK-bin location must be visible to the compiler bridge.
    if SDK_BIN.is_dir():
        env["PATH"] = str(SDK_BIN) + ";" + env.get("PATH", "")
    if z3:
        env["Z3_BIN"] = str(z3)
    return env


def read_matrix() -> dict:
    return json.loads(ARTIFACT.read_text(encoding="utf-8"))


def run_kova(kova: Path, z3: Path | None, args: list[str], *, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(kova), *args],
        cwd=ROOT,
        env=verify_env(kova, z3),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
    )


def parse_verify(result: subprocess.CompletedProcess[str]) -> dict:
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise AssertionError(
            f"verify did not emit JSON (exit={result.returncode})\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        ) from error


def observed_case(verify: dict) -> dict:
    results = verify.get("results", [])
    return {
        "status": verify["status"],
        "exit_code": verify["exit_code"],
        "goals_total": verify["summary"]["goals_total"],
        "goals_proved": verify["summary"]["goals_proved"],
        "goals_failed": verify["summary"]["goals_failed"],
        "goals_unknown": verify["summary"]["goals_unknown"],
        "goals_unsupported": verify["summary"]["goals_unsupported"],
        "skipped_targets": verify["summary"]["skipped_targets"],
        "origins": [f"{r['function']}::{r['goal']}" for r in results],
        "kinds": [r["kind"] for r in results],
        "details": [r["detail"] for r in results],
        "smt2_paths": [r.get("smt2_path", "") for r in results],
        "has_truncation_marker": any(
            "depth" in (r["detail"] + " " + r.get("error", "") + " " + r["kind"]).lower()
            and ("partial" in (r["detail"] + " " + r.get("error", "")).lower()
                 or "unsupported" in r["kind"].lower()
                 or "skipped" in r["kind"].lower())
            for r in results
        ),
    }


class TestKov1978NestedInvariantCoverage(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = find_kova_bin()
        cls.z3 = find_z3_bin()
        cls.matrix = read_matrix()
        cls.cases = cls.matrix["cases"]

    def test_matrix_is_complete_and_structurally_valid(self) -> None:
        required = {"depth_5", "depth_6", "depth_7", "depth_8", "depth_9_floor", "recursive", "option", "result"}
        self.assertEqual(set(self.cases), required, self.cases)
        for case in self.cases.values():
            self.assertIn("expected", case)
            self.assertIn("live_baseline", case)
            fixture = ROOT / case["fixture"]
            self.assertTrue(fixture.is_file(), fixture)
            self.assertIn("goal_count", case["expected"])
            self.assertIn("origins", case["expected"])
            self.assertIn("truncation", case["expected"])

    def test_emit_only_matrix_matches_expected_counts_and_origins(self) -> None:
        for name, case in self.cases.items():
            with self.subTest(case=name):
                fixture = ROOT / case["fixture"]
                result = run_kova(self.kova, self.z3, ["verify", "--json", "--emit-only", str(fixture)])
                self.assertEqual(result.returncode, 0, result.stderr)
                verify = parse_verify(result)
                expected = case["expected"]
                observed = observed_case(verify)
                self.assertEqual(observed["goals_total"], expected["goal_count"], case)
                self.assertEqual(observed["origins"], expected["origins"], case)
                self.assertEqual(observed["kinds"], expected["kinds"], case)
                if expected["truncation"] == "explicit_partial":
                    self.assertTrue(observed["goals_unsupported"] > 0 or observed["skipped_targets"] > 0, case)
                elif expected["truncation"] == "none":
                    self.assertEqual(observed["goals_unsupported"] + observed["skipped_targets"], 0, case)
                else:
                    self.assertEqual(observed["goals_unsupported"] + observed["skipped_targets"], 0, case)
                self.assertIn(observed["status"], expected["allowed_status"], case)

    def test_solver_matrix_observes_fail_or_prove_without_false_full_coverage(self) -> None:
        if not self.z3:
            self.skipTest("z3 not available")
        for name, case in self.cases.items():
            with self.subTest(case=name):
                fixture = ROOT / case["fixture"]
                result = run_kova(self.kova, self.z3, ["verify", "--json", "--solver", str(self.z3), str(fixture)])
                verify = parse_verify(result)
                observed = observed_case(verify)
                expected = case["expected"]
                self.assertEqual(result.returncode, expected["solver_exit"], case)
                self.assertEqual(verify["status"], expected["solver_status"], case)
                self.assertEqual(observed["goals_total"], expected["goal_count"], case)
                self.assertEqual(observed["goals_failed"], expected["solver_failed"], case)
                self.assertEqual(observed["goals_proved"], expected["solver_proved"], case)
                if expected["truncation"] == "explicit_partial":
                    self.assertGreater(observed["goals_unsupported"] + observed["skipped_targets"], 0, case)
                    self.assertNotEqual(verify["status"], "proved", case)

    def test_depth_truncation_is_never_silently_fully_verified(self) -> None:
        for name in ("depth_5", "depth_6", "depth_7", "depth_8"):
            case = self.cases[name]
            with self.subTest(case=name):
                fixture = ROOT / case["fixture"]
                payload = parse_verify(run_kova(self.kova, self.z3, ["verify", "--json", "--emit-only", str(fixture)]))
                observed = observed_case(payload)
                if observed["status"] in {"proved", "premised"}:
                    self.fail(
                        f"{name} was reported as fully verified despite an intentionally invalid inner value "
                        f"and declared truncation={case['expected']['truncation']}: {observed}"
                    )
                if observed["goals_unsupported"] + observed["skipped_targets"] > 0:
                    self.assertEqual(case["expected"]["truncation"], "explicit_partial", case)
                else:
                    self.assertIn(
                        observed["status"],
                        {"not_checked", "emitted", "failed", "no_goals", "partial", "unknown"},
                        case,
                    )
                    if observed["status"] == "no_goals" and observed["goals_total"] == 0:
                        self.assertIn(
                            case["expected"]["truncation"],
                            {"silent", "explicit_partial"},
                            case,
                        )

    def test_branch_guards_some_none_ok_err(self) -> None:
        for name in ("option", "result"):
            case = self.cases[name]
            for variant, entry in case["variants"].items():
                with self.subTest(case=name, variant=variant):
                    fixture = ROOT / entry["fixture"]
                    emit = run_kova(self.kova, self.z3, ["verify", "--json", "--emit-only", str(fixture)])
                    payload = parse_verify(emit)
                    origins = [f"{r['function']}::{r['goal']}" for r in payload["results"]]
                    self.assertEqual(origins, entry["expected_origins"], payload)
                    if payload["results"]:
                        return_goals = [r for r in payload["results"] if "return_edge" in r["goal"]] or payload["results"]
                        self.assertTrue(all(entry["guard_token"] in r["detail"] or entry["guard_token"] in r["goal"] for r in return_goals))
                    if self.z3 and entry.get("solver_available"):
                        solved = run_kova(self.kova, self.z3, ["verify", "--json", "--solver", str(self.z3), str(fixture)])
                        self.assertEqual(solved.returncode, entry["solver_exit"], solved.stdout + solved.stderr)

    def test_recursive_type_reports_only_immediate_invariant(self) -> None:
        case = self.cases["recursive"]
        fixture = ROOT / case["fixture"]
        payload = parse_verify(run_kova(self.kova, self.z3, ["verify", "--json", "--emit-only", str(fixture)]))
        self.assertEqual(
            [f"{r['function']}::{r['goal']}" for r in payload["results"]],
            case["expected"]["origins"],
        )
        self.assertEqual(payload["summary"]["goals_total"], case["expected"]["goal_count"])
        self.assertTrue(any(gap.startswith("RESIDUAL_GAP") for gap in case["gaps"]), case)

    def test_depth9_declared_floor_is_never_proved(self) -> None:
        case = self.cases.get("depth_9_floor")
        if not case:
            return
        fixture = ROOT / case["fixture"]
        payload = parse_verify(run_kova(self.kova, self.z3, ["verify", "--json", "--emit-only", str(fixture)]))
        self.assertNotEqual(payload["status"], "proved")
        self.assertLessEqual(payload["summary"]["goals_proved"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
