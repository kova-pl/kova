"""Inventory and differential checks for annotation permissions (KOV-2020)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
EXPECTED_PATH = HERE / "expected-baselines.json"
SCHEMA_PATH = ROOT / "tools/baselines/annotation-permissions/schema-v1.json"
RUNNER_PATH = ROOT / "tools/baselines/annotation-permissions/run.py"
CANONICAL_LEGACY_FIXTURE = ROOT / "tests/conformance/comptime_hof_aspect_modal_effects.kova"


sys.path.insert(0, str(RUNNER_PATH.parent))
try:
    import run as runner
finally:
    sys.path.pop(0)


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def kova_bin_from_env() -> Path | None:
    configured = os.environ.get("KOVA_BIN")
    if not configured:
        return None
    path = Path(configured).expanduser().resolve()
    return path if path.is_file() else None


def compiler_env() -> dict[str, str]:
    return {
        **os.environ,
        "KEEL_FRONTEND_CACHE": "0",
        "KEEL_CGU_COUNT": "1",
        "KOVA_CGU_JOBS": "1",
        "KOVA_QUERY_JOBS": "1",
        "KOVA_STD_DIR": str(ROOT / "std"),
        "KEEL_STD_DIR": str(ROOT / "std"),
        "KOVA_SOURCE_ROOT": str(ROOT),
        "KEEL_SOURCE_ROOT": str(ROOT),
        "KOVA_INSTALLED_ROOT": str(ROOT),
        "KEEL_INSTALLED_ROOT": str(ROOT),
    }


class AnnotationPermissionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.expected = load_json(EXPECTED_PATH)
        cls.schema = load_json(SCHEMA_PATH)
        cls.validator = runner.JsonSchemaV1(cls.schema)

    def test_expectation_inventory_conforms_to_schema_v1(self):
        errors = []
        self.validator._validate(self.expected, self.schema["$defs"]["expectationFixture"], "$", errors)
        self.assertEqual(errors, [])
        self.assertEqual(self.expected["schema_version"], 1)
        self.assertEqual(self.expected["artifact_id"], "annotation-permissions")
        self.assertEqual(sorted(self.expected["permission_classes"]), sorted(runner.PERMISSION_CLASSES))

    def test_source_audit_names_every_required_source(self):
        audit = self.expected["source_audit"]
        for required in (
            "docs/annotations.md",
            "compiler/kova_emit_analysis.kova",
            "examples/sql_demo/v1_spring_aop_replacement.kova",
            "tests/conformance/comptime_hof_aspect_modal_effects.kova",
            "tests/cli/test_uninit_arith_fastmath.py",
            "tests/conformance/fast_math_test.kova",
        ):
            self.assertIn(required, audit)
        for relative in audit:
            self.assertTrue((ROOT / relative).is_file(), relative)

    def test_records_have_unique_sorted_ids_and_all_fixtures_are_declared(self):
        ids = [record["id"] for record in self.expected["records"]]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(ids), len(set(ids)))
        declared = {record["fixture_id"] for record in self.expected["records"]}
        actual = {
            runner.repo_relative(ROOT, path)
            for path in (HERE / "fixtures").glob("*.kova")
        }
        self.assertEqual(declared, actual)
        for relative in declared:
            self.assertTrue((ROOT / relative).is_file(), relative)

    def test_all_five_classes_and_plain_negative_rules_are_present(self):
        classes = {record["permission_class"] for record in self.expected["records"]}
        self.assertEqual(classes, set(runner.PERMISSION_CLASSES))
        ids = {record["id"] for record in self.expected["records"]}
        for required in (
            "plain-valid-no-consumers",
            "plain-wrong-target",
            "plain-missing-field",
            "plain-unknown-field",
            "plain-field-type",
            "plain-duplicate-rule",
            "builtin-repr-target",
            "declaration-derive",
            "legacy-aspect-hooked",
            "legacy-aspect-explicit-unhooked",
            "legacy-aspect-explicit-migration",
            "fast-math-annotated",
            "fast-math-plain-adjacent",
            "fast-math-non-function-target",
        ):
            self.assertIn(required, ids)
        valid = next(record for record in self.expected["records"] if record["id"] == "plain-valid-no-consumers")
        self.assertEqual(valid["expected"]["check_exit"], 0)
        self.assertIsNone(valid["pair_id"])
        wrong_target = next(record for record in self.expected["records"] if record["id"] == "plain-wrong-target")
        self.assertEqual(wrong_target["expected"]["diagnostic_codes"][0]["code"], "E0801")
        self.assertEqual(wrong_target["expected"]["diagnostic_category"], "target_mismatch")
        for name in ("plain-missing-field", "plain-unknown-field", "plain-field-type", "plain-duplicate-rule"):
            record = next(item for item in self.expected["records"] if item["id"] == name)
            self.assertEqual(record["expected"]["check_exit"], 0)
            self.assertEqual(record["expected"]["diagnostic_category"], "accepted_gap")
        self.assertIn("KOV-2028", json.dumps(self.expected["uncovered_items"]))

    def test_builtin_inventory_matches_registry_docs_dispatch_and_std(self):
        facts = runner.audit_sources(ROOT, self.expected)
        self.assertTrue(facts["registry"])
        self.assertTrue(facts["required_registry"])
        self.assertTrue(facts["secondary_registry"])
        self.assertTrue(facts["docs_core"])
        self.assertTrue(facts["frontend"])
        self.assertTrue(facts["abi"])
        self.assertIn("annotation", facts["required_registry"])
        self.assertIn("derive", facts["frontend"])
        self.assertNotIn("fast_math", facts["abi"])
        self.assertIn("codec", facts["required_registry"] | facts["std"])
        for name in facts["runtime_only_without_dispatch"]:
            entry = next(item for item in self.expected["builtin_rule_inventory"] if item["annotation_id"] == name)
            self.assertIn("runtime-only", entry["source"])
        for name in ("tls", "thread_local"):
            entry = next(item for item in self.expected["builtin_rule_inventory"] if item["annotation_id"] == name)
            self.assertIn("runtime-only", entry["source"])
        declared = {entry["annotation_id"] for entry in self.expected["builtin_rule_inventory"]}
        self.assertEqual(facts["listed"], declared)
        generated = {entry["annotation_id"].split(".")[-1] for entry in self.expected["declaration_generation_inventory"]}
        self.assertTrue({"annotation", "derive", "comptime_derive", "json", "error", "from", "sql", "codec", "validate"} <= generated)

    def test_legacy_pair_records_42_and_38_independently(self):
        pair = [
            record for record in self.expected["records"]
            if record["permission_class"] == "legacy_aspect"
            and record["pair_id"] == self.expected["pair_id"]
        ]
        self.assertEqual(len(pair), 3)
        hooked = next(record for record in pair if record["id"] == "legacy-aspect-hooked")
        unhooked = next(record for record in pair if record["id"] == "legacy-aspect-explicit-unhooked")
        migration = next(record for record in pair if record["id"] == "legacy-aspect-explicit-migration")
        self.assertEqual(hooked["expected"]["value"], 42)
        self.assertEqual(hooked["expected"]["check_exit"], 0)
        self.assertEqual(unhooked["expected"]["value"], 38)
        self.assertEqual(migration["expected"]["call_order"], ["add_offset", "bump_inner"])
        unhooked_source = (ROOT / unhooked["fixture_id"]).read_text(encoding="utf-8")
        self.assertIn('println(f"explicit_unhooked={value}")', unhooked_source)
        self.assertIn("assert_eq(bump_explicit_unhooked(mut value), 38)", unhooked_source)
        migration_source = (ROOT / migration["fixture_id"]).read_text(encoding="utf-8")
        self.assertIn("assert_eq(bump_hooked(mut hooked_value), 42)", migration_source)
        self.assertIn("assert_eq(bump_explicit_unhooked(mut explicit_value), 38)", migration_source)
        self.assertTrue(migration["expected"]["stdout_values"] == {"hooked": 42, "explicit_unhooked": 38})
        hook_index = migration_source.index("add_offset(4, mut value)")
        inner_index = migration_source.index("return bump_inner(mut value)", hook_index)
        self.assertLess(hook_index, inner_index)

    def test_history_and_non_intervention_boundaries_are_explicit(self):
        fast_records = [
            record for record in self.expected["records"]
            if record["permission_class"] == "historical_fast_math"
            and record["annotation_id"] == "fast_math"
        ]
        self.assertEqual(len(fast_records), 3)
        paired = [record for record in fast_records if record["pair_id"] == "fast-math-adjacent-f64-v1"]
        self.assertEqual(len(paired), 2)
        annotated = next(record for record in paired if record["id"] == "fast-math-annotated")
        plain = next(record for record in paired if record["id"] == "fast-math-plain-adjacent")
        self.assertNotEqual(annotated["fixture_id"], plain["fixture_id"])
        self.assertEqual(annotated["expected"]["diagnostic_codes"][0]["code"], "E0920")
        self.assertEqual(plain["expected"]["ir"]["forbidden"], ["reassoc", "contract"])
        self.assertIn("KOV-2040", json.dumps(fast_records))
        registry = (ROOT / "scripts/check_annotation_budget.py").read_text(encoding="utf-8")
        self.assertNotIn('"fast_math"', registry)

    def test_runner_inventory_report_is_deterministic_and_path_neutral(self):
        with tempfile.TemporaryDirectory(prefix="kov2020-inventory-") as directory:
            env = {**os.environ, "KOVA_ANNOTATION_PERMISSIONS_COMMIT": "0" * 40}
            first_dir = Path(directory) / "first"
            second_dir = Path(directory) / "second"
            reports = []
            for output in (first_dir, second_dir):
                result = subprocess.run(
                    [sys.executable, str(RUNNER_PATH), "--repo-root", str(ROOT), "--output-dir", str(output)],
                    cwd=ROOT,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                text = (output / "annotation-permissions.v1.json").read_text(encoding="utf-8")
                reports.append(text)
            self.assertEqual(reports[0], reports[1])
            report = json.loads(reports[0])
            self.assertEqual(report["schema_version"], 1)
            self.assertEqual(report["artifact_id"], "annotation-permissions")
            self.assertEqual(report["commit"], "0" * 40)
            self.assertEqual(report["mode"], "inventory")
            self.assertEqual([record["id"] for record in report["records"]], sorted(record["id"] for record in report["records"]))
            self.assertTrue(report["uncovered_items"])
            self.assertNotIn("timestamp", json.dumps(report).lower())
            for record in report["records"]:
                self.assertEqual(record["observed"], {})
                self.assertEqual(record["verdict"], "not_run")
            self.assertNotIn(str(ROOT), reports[0])
            self.assertNotIn("\\", reports[0])

    def test_runner_rejects_duplicate_record_ids(self):
        with tempfile.TemporaryDirectory(prefix="kov2020-duplicate-") as directory:
            root = Path(directory)
            expected = dict(self.expected)
            expected["records"] = list(self.expected["records"])
            expected["records"].append(dict(expected["records"][0]))
            original = runner.read_expected
            try:
                runner.read_expected = lambda _root: expected
                with self.assertRaisesRegex(runner.BaselineError, "duplicate record IDs"):
                    runner.build_report(
                        root=ROOT,
                        schema=self.schema,
                        expected=expected,
                        kova_bin=None,
                    )
            finally:
                runner.read_expected = original

    def test_optional_compiler_pairs_are_observed_independently(self):
        binary = kova_bin_from_env()
        if binary is None:
            return
        unhooked = next(record for record in self.expected["records"] if record["id"] == "legacy-aspect-explicit-unhooked")
        migration = next(record for record in self.expected["records"] if record["id"] == "legacy-aspect-explicit-migration")
        hooked = next(record for record in self.expected["records"] if record["id"] == "legacy-aspect-hooked")
        env = compiler_env()
        for fixture in (unhooked["fixture_id"], migration["fixture_id"], hooked["fixture_id"],
                        str(CANONICAL_LEGACY_FIXTURE.relative_to(ROOT))):
            check = subprocess.run(
                [str(binary), "check", fixture], cwd=ROOT, env=env,
                capture_output=True, text=True, timeout=120, check=False,
            )
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
            run = subprocess.run(
                [str(binary), "run", fixture], cwd=ROOT, env=env,
                capture_output=True, text=True, timeout=120, check=False,
            )
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        legacy = subprocess.run(
            [str(binary), "check", hooked["fixture_id"]], cwd=ROOT,
            env={**env, "KOVA_ASPECT_MODE": "strict"},
            capture_output=True, text=True, timeout=120, check=False,
        )
        self.assertEqual(legacy.returncode, 1)
        combined = legacy.stdout + legacy.stderr
        self.assertIn("W0801", combined)
        self.assertIn("ComptimeClosure", combined)
        self.assertIn("unmigrated behavioral @aspect", combined)
        genuine = subprocess.run(
            [str(binary), "check", str(CANONICAL_LEGACY_FIXTURE.relative_to(ROOT))],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=120, check=False,
        )
        self.assertEqual(genuine.returncode, 1)
        self.assertIn("W0801", genuine.stdout + genuine.stderr)
        rejected = subprocess.run(
            [str(binary), "check", "tests/cli/annotation-permissions/fixtures/fast_math_pair.kova"],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=120, check=False,
        )
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("E0920", rejected.stdout + rejected.stderr)
        ir = subprocess.run(
            [str(binary), "check", "tests/cli/annotation-permissions/fixtures/strict_math_plain.kova",
             "--emit-llvm", "--opt=0"],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=120, check=False,
        )
        self.assertEqual(ir.returncode, 0, ir.stdout + ir.stderr)
        plain_block = runner.function_ir(ir.stdout, "plain_kernel")
        self.assertIsNotNone(plain_block)
        self.assertIn("fmul double", plain_block)
        self.assertNotIn("reassoc", plain_block)
        self.assertNotIn("contract", plain_block)

    def test_optional_runner_compiler_mode_records_verdicts(self):
        binary = kova_bin_from_env()
        if binary is None:
            return
        for _ in range(2):
            with tempfile.TemporaryDirectory(prefix="kov2020-compiler-") as directory:
                result = subprocess.run(
                    [sys.executable, str(RUNNER_PATH), "--repo-root", str(ROOT),
                     "--output-dir", directory, "--kova-bin", str(binary)],
                    cwd=ROOT,
                    env={**os.environ, "KOVA_ANNOTATION_PERMISSIONS_COMMIT": "0" * 40},
                    capture_output=True, text=True, timeout=240,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                report = load_json(Path(directory) / "annotation-permissions.v1.json")
                self.assertEqual(report["mode"], "compiler")
                self.assertTrue(report["targets_checked"])
                for record in report["records"]:
                    self.assertIn(record["verdict"], ("pass", "fail", "not_run", "uncovered"))
                    if record["permission_class"] == "historical_fast_math":
                        self.assertEqual(record["verdict"], "pass", record)


if __name__ == "__main__":
    unittest.main()
