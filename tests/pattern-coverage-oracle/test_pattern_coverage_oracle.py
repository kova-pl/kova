"""Executable checks for KOV-2087's independent pattern coverage oracle."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import oracle


CORPUS = HERE / "corpus-v1.json"
MUTATIONS = HERE / "mutations-v1.json"
REDUCERS = HERE / "reducers-v1.json"


def compiler() -> Path:
    value = os.environ.get("KOVA_BIN")
    if value and Path(value).is_file():
        return Path(value).resolve()
    raise unittest.SkipTest("set KOVA_BIN to the prebuilt kova binary")


def committed_bytes(path: Path) -> bytes | None:
    try:
        relative = path.resolve().relative_to(ROOT)
        proc = subprocess.run(
            ["git", "-C", str(ROOT), "cat-file", "blob",
             f"HEAD:{relative.as_posix()}"],
            capture_output=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def autocrlf_checkout() -> bool:
    if os.name != "nt":
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(ROOT), "config", "--bool", "core.autocrlf"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and proc.stdout.strip() in {"true", "input"}


class PatternCoverageOracleTest(unittest.TestCase):
    maxDiff = None

    def test_domain_axes_are_present(self) -> None:
        self.assertIn("bool-complete", oracle.CASE_BY_ID)
        self.assertIn("bool-option-complete", oracle.CASE_BY_ID)
        self.assertIn("shape-complete", oracle.CASE_BY_ID)
        self.assertIn("slice-rest-complete", oracle.CASE_BY_ID)
        def patterns(pattern: oracle.Pattern):
            yield pattern
            for child in pattern.args:
                yield from patterns(child)

        self.assertTrue(any(node.kind == "or"
                            for case in oracle.CASES
                            for arm in case.arms
                            for node in patterns(arm.pattern)))
        self.assertTrue(any(arm.guard != "none"
                            for case in oracle.CASES for arm in case.arms))
        self.assertEqual(set(oracle.CASE_BY_ID["open-wildcard"].open_variants),
                         {"Gate.Extension"})
        self.assertEqual(len(oracle.CASES), 22)

    def test_independent_observation_and_frozen_corpus(self) -> None:
        actual = oracle.corpus_json()
        frozen = CORPUS.read_text(encoding="utf8")
        self.assertEqual(actual, frozen)
        for case in oracle.CASES:
            observation = oracle.observe(case)
            self.assertEqual(observation.static_complete, case.expect_static, case.case_id)
            self.assertEqual(observation.runtime_complete, case.expect_runtime, case.case_id)

    def test_reducer_produces_minimal_witnesses(self) -> None:
        expected = {
            "bool-missing-true": "true",
            "option-payload-gap": "Some(Flag.Off)",
            "bool-option-gap": "Some(true)",
            "shape-pair-gap": "Shape.Pair(Flag.On, Flag.On)",
            "slice-runtime-gap": "[1,2,3]",
            "guard-false-missing": "true",
            "open-extension-reachable": "Gate.Extension",
        }
        frozen = json.loads(REDUCERS.read_text(encoding="utf8"))
        for name, minimal in expected.items():
            actual = oracle.shrink_counterexample(oracle.CASE_BY_ID[name])
            self.assertEqual(actual["minimal"], minimal)
            self.assertEqual(frozen[name], actual)

    def test_mutation_kills_are_deterministic(self) -> None:
        actual = oracle.all_mutation_evidence()
        frozen = json.loads(MUTATIONS.read_text(encoding="utf8"))
        self.assertEqual(actual, frozen)
        kinds = {mutation.kind for mutation in oracle.MUTATIONS}
        self.assertEqual(kinds, {"delete-arm", "swap-order", "guard-only-arm",
                                 "add-variant", "constructor-shadowing"})
        groups = {
            "Bool": {case.case_id for case in oracle.CASES if case.subject_type == "bool"},
            "Option": {case.case_id for case in oracle.CASES
                       if case.subject_type.startswith("Option[")},
            "Enum": {"flag-constructor", "shape-complete", "shape-pair-gap"},
            "Slice": {case.case_id for case in oracle.CASES if case.subject_type.startswith("[]")},
            "Nested-OR": {"option-nested-or", "shape-complete"},
            "Guard": {case.case_id for case in oracle.CASES
                      if any(arm.guard != "none" for arm in case.arms)},
            "Open-Variant": {case.case_id for case in oracle.CASES if case.open_variants},
        }
        self.assertEqual(set.union(*groups.values()), set(oracle.CASE_BY_ID))
        for group, case_ids in groups.items():
            with self.subTest(group=group):
                self.assertTrue(case_ids)
                self.assertTrue(any(row["killed"] for name in case_ids
                                    for row in actual["cases"][name]))
        for name, rows in actual["cases"].items():
            with self.subTest(case=name):
                self.assertTrue(rows, "case has no applicable mutations")
                self.assertTrue(any(row["killed"] for row in rows), "case has no semantic kill")
        overlap = next(row for row in actual["cases"]["slice-head-tail"]
                       if row["id"] == "swap-overlapping-arms")
        self.assertTrue(overlap["killed"])
        self.assertFalse(any(row["id"] == "add-extension-variant"
                             for row in actual["cases"]["bool-wildcard"]))
        wildcard = next(row for row in actual["cases"]["open-wildcard"]
                        if row["id"] == "add-extension-variant")
        self.assertFalse(wildcard["killed"])
        for rows in actual["cases"].values():
            for row in rows:
                if row["id"] == "constructor-shadowing":
                    self.assertFalse(row["killed"])

    def test_mutant_domain_validation_rejects_mismatched_values(self) -> None:
        from dataclasses import replace
        case = oracle.CASE_BY_ID["shape-complete"]
        mutation = next(item for item in oracle.MUTATIONS if item.kind == "constructor-shadowing")
        mutant = oracle.mutate(case, mutation)
        oracle.validate_mutant(mutant)
        with self.assertRaises(ValueError):
            oracle.validate_mutant(replace(mutant, runtime_values=case.runtime_values))

    def test_static_rejection_is_check_only(self) -> None:
        case = oracle.CASE_BY_ID["bool-missing-true"]
        report = {"targets": [{"path": case.case_id + ".kova", "diagnostics": [
            {"severity": "error", "code": "E0846"}]}]}
        checked = subprocess.CompletedProcess([], 1, json.dumps(report), "")
        self.assertIsNone(oracle.compare_runtime(case, checked, None)["run_rc"])
        for rc in (0, -11, 1):
            ran = subprocess.CompletedProcess([], rc, "", "")
            with self.subTest(rc=rc), self.assertRaises(AssertionError):
                oracle.compare_runtime(case, checked, ran)

    def test_generated_mutants_typecheck(self) -> None:
        kova = compiler()
        with tempfile.TemporaryDirectory(prefix="kov2087-mutants-") as directory:
            work = Path(directory)
            for name, kind in (("shape-complete", "constructor-shadowing"),
                               ("option-complete", "constructor-shadowing"),
                               ("open-wildcard", "add-variant")):
                case = oracle.CASE_BY_ID[name]
                mutation = next(item for item in oracle.MUTATIONS if item.kind == kind)
                mutant = oracle.mutate(case, mutation)
                source = work / f"{name}.kova"
                source.write_text(oracle.generated_source(mutant), encoding="utf8", newline="\n")
                checked = oracle.check_sources(kova, [source], work)
                self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)

    def test_static_and_runtime_verdicts_are_distinct(self) -> None:
        guard_only = oracle.observe(oracle.CASE_BY_ID["bool-guard-only"])
        self.assertFalse(guard_only.static_complete)
        self.assertTrue(guard_only.runtime_complete)
        open_subset = oracle.observe(oracle.CASE_BY_ID["open-closed-arms"])
        self.assertFalse(open_subset.static_complete)
        self.assertTrue(open_subset.runtime_complete)
        bounded = oracle.observe(oracle.CASE_BY_ID["slice-or-bounded"])
        self.assertFalse(bounded.static_complete)
        self.assertTrue(bounded.runtime_complete)

    def test_constructor_shadowing_keeps_adjacent_domains_typed(self) -> None:
        kova = compiler()
        cases = [oracle.CASE_BY_ID["bool-complete"],
                 oracle.CASE_BY_ID["option-complete"],
                 oracle.CASE_BY_ID["shape-complete"]]
        with tempfile.TemporaryDirectory(prefix="kov2087-shadow-") as directory:
            work = Path(directory)
            for case in cases:
                harness, shadow = oracle.compile_probes(case)
                probes = [("shadow", shadow)]
                if harness:
                    probes.insert(0, ("harness", harness))
                for label, text in probes:
                    source = work / f"{case.case_id}-{label}.kova"
                    source.write_text(text, encoding="utf8", newline="\n")
                    checked = oracle.check_sources(kova, [source], work)
                    self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
                    self.assertIn('"diagnostics":[]', checked.stdout.replace(" ", ""),
                                  f"{case.case_id}/{label}")

    def test_live_replay_matches_frozen_expectations(self) -> None:
        kova = compiler()
        results = oracle.replay_cases(kova)
        self.assertEqual(len(results), len(oracle.CASES))
        for case, result in zip(oracle.CASES, results):
            self.assertEqual(result["case"], case.case_id)
            self.assertEqual(result["runtime_complete"], case.expect_runtime, case.case_id)
            self.assertEqual(result["check_status"] == "pass", case.expect_static, case.case_id)
            path, static_complete, runtime_complete = oracle.FROZEN_VERDICTS[case.case_id]
            self.assertEqual((result["runtime_path"], case.expect_static,
                              case.expect_runtime), (path, static_complete, runtime_complete))
        self.assertTrue(any(result["runtime_path"] == "executed" for result in results))

    def test_slice_coverage_and_missing_witnesses(self) -> None:
        kova = compiler()
        expected = {
            "slice-rest-complete": (True, None),
            "slice-or-bounded": (False, "missing witness: [_, _, _, _, ..]"),
            "slice-runtime-gap": (False, "missing witness: [_, _, _, ..]"),
            "slice-head-tail": (True, None),
        }
        for name, (complete, marker) in expected.items():
            result = oracle.check_case(oracle.CASE_BY_ID[name], kova)
            self.assertEqual(result["check_status"] == "pass", complete, result)
            if marker is not None:
                self.assertTrue(any(marker in message for message in result["messages"]),
                                result)

    def test_replay_cli_and_emit(self) -> None:
        kova = compiler()
        replay = subprocess.run(
            [sys.executable, "-B", str(HERE / "oracle.py"), "--kova", str(kova),
             "replay", "--case", "bool-complete"],
            cwd=str(ROOT), text=True, capture_output=True, timeout=300,
        )
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertIn('"runtime_path": "executed"', replay.stdout)
        emit = subprocess.run(
            [sys.executable, "-B", str(HERE / "oracle.py"),
             "emit", "slice-runtime-gap"],
            cwd=str(ROOT), text=True, capture_output=True, timeout=60,
        )
        self.assertEqual(emit.returncode, 0, emit.stderr)
        self.assertIn("[1, 2, 3]", emit.stdout)

    def test_no_compiler_internal_imports(self) -> None:
        source = (HERE / "oracle.py").read_text(encoding="utf8")
        for forbidden in ("kova_hir_check", "hir_to_cbpir_match", "pattern_coverage",
                          "compiler.coverage"):
            self.assertNotIn(f"import {forbidden}", source)
            self.assertNotIn(f"from {forbidden}", source)

    def test_files_are_lf_and_have_no_conflict_markers(self) -> None:
        paths = [HERE / "oracle.py", HERE / "test_pattern_coverage_oracle.py",
                 CORPUS, MUTATIONS, REDUCERS]
        markers = tuple(marker * 7 for marker in (b"<", b"=", b">"))
        for path in paths:
            working = path.read_bytes()
            committed = committed_bytes(path)
            lf_data = committed if committed is not None else working
            if committed is None and autocrlf_checkout():
                lf_data = None
            if lf_data is not None:
                self.assertNotIn(b"\r", lf_data, path)
            for data in (working, committed):
                if data is None:
                    continue
                for marker in markers:
                    self.assertNotIn(marker, data, path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
