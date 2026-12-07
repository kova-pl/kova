"""Tests for the stage1 acyclicity, facade, and layering boundary audit."""

from __future__ import annotations

import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "audit_stage1_boundaries.py"
REPORT_KEYS = {
    "ok",
    "stage1_modules",
    "stage1_edges",
    "facades",
    "cycles",
    "facade_inversions",
    "layering_violations",
}
REQUIRED_FACADES = {
    "bmeta",
    "state",
    "driver_doc",
    "host_artifact_cache",
    "host_debug_decode",
    "host_frontend_cache",
    "host_project_build",
    "llvm_ir_analysis",
    "llvm_kir_parse",
    "host_wasm_split",
    "comptime_vm",
    "diagnostics/incident_bundle",
    "diagnostics/incident_trigger_model",
    "keelc_s1",
}


def prebuilt_suite_steps(workflow_text):
    lines = workflow_text.splitlines()
    job_start = lines.index("  prebuilt-suites:")
    job_end = next(
        index
        for index in range(job_start + 1, len(lines))
        if lines[index].startswith("  ") and not lines[index].startswith("    ")
    )
    steps_start = lines.index("    steps:", job_start, job_end)
    step_starts = [
        index
        for index in range(steps_start + 1, job_end)
        if lines[index].startswith("      - ")
    ]
    return [
        "\n".join(lines[start:end])
        for start, end in zip(step_starts, step_starts[1:] + [job_end])
    ]


class Stage1BoundaryTests(unittest.TestCase):
    def run_audit(self, root, *, json_output=True):
        command = [sys.executable, str(SCRIPT), "--root", str(root)]
        if json_output:
            command.append("--json")
        return subprocess.run(
            command,
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

    def audit_json(self, root):
        result = self.run_audit(root)
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            self.fail(
                f"audit did not emit valid JSON: {error}\n"
                f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}"
            )
        return result, report

    def write_module(self, root, relative, source):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def temporary_repo(self):
        return Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_live_repository_passes(self):
        plain = self.run_audit(ROOT, json_output=False)
        self.assertEqual(plain.returncode, 0, plain.stdout + plain.stderr)

        result, report = self.audit_json(ROOT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report["ok"])
        self.assertGreater(report["stage1_modules"], 0)
        self.assertGreater(report["stage1_edges"], 0)
        self.assertEqual(report["cycles"], [])
        self.assertEqual(report["facade_inversions"], [])
        self.assertEqual(report["layering_violations"], [])
        missing = REQUIRED_FACADES - set(report["facades"])
        self.assertEqual(missing, set(), f"missing detected facades: {sorted(missing)}")

    def test_ci_prebuilt_suites_runs_boundary_linter_and_tests(self):
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(
            encoding="utf-8"
        )
        steps = prebuilt_suite_steps(workflow)
        matches = [
            step
            for step in steps
            if "python3 -B scripts/audit_stage1_boundaries.py" in step
            and "python3 -B -m unittest -v tests/tooling/test_stage1_boundaries.py"
            in step
        ]

        self.assertEqual(len(matches), 1, matches)
        step = matches[0]
        self.assertIn("- name: Enforce Stage-1 architecture boundaries", step)
        self.assertFalse(
            any(
                line.strip() == "continue-on-error: true"
                for line in step.splitlines()
            )
        )
        step_names = [candidate.splitlines()[0].strip() for candidate in steps]
        self.assertLess(
            step_names.index("- name: Enforce Stage-1 architecture boundaries"),
            step_names.index("- name: Install prebuilt Kova"),
        )

    def test_nested_block_comments_and_literals_hide_imports(self):
        root = self.temporary_repo()
        self.write_module(
            root,
            "stage1/hidden_target.keel",
            "fn hidden_target() -> i64 { return 0 }\n",
        )
        self.write_module(
            root,
            "stage1/scanner_safe.keel",
            "/* outer\n"
            "   /* inner */\n"
            "   import hidden_target\n"
            "*/\n"
            "// import hidden_target\n"
            "fn scanner_safe() -> i64 {\n"
            '    let line = "import hidden_target"\n'
            '    let escaped = "\\\" import hidden_target"\n'
            '    let template = f"import hidden_target {line} /* import hidden_target */"\n'
            "    let character = 'i'\n"
            "    return 0\n"
            "}\n",
        )

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report["stage1_edges"], 0)
        self.assertEqual(report["cycles"], [])

    def test_lazy_indented_and_pub_import_cycle(self):
        root = self.temporary_repo()
        self.write_module(
            root,
            "stage1/lazy_cycle_a.keel",
            "    lazy import lazy_cycle_b /* before dot */ . /* after dot */ { value }\n",
        )
        self.write_module(
            root,
            "stage1/lazy_cycle_b.keel",
            "package lazy_cycle\npub import lazy_cycle_a\n",
        )

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        paths = {tuple(cycle["path"]) for cycle in report["cycles"]}
        self.assertIn(
            ("lazy_cycle_a", "lazy_cycle_b", "lazy_cycle_a"),
            paths,
        )

    def test_nested_directory_module_resolution_and_preference(self):
        with self.subTest("nested module back-edge"):
            root = self.temporary_repo()
            self.write_module(root, "stage1/dev_cache/main.keel", "import feature_gate\n")
            self.write_module(
                root,
                "stage1/dev_cache/feature_gate/feature_gate.keel",
                "import dev_cache.main\n",
            )

            result, report = self.audit_json(root)

            self.assertEqual(result.returncode, 1)
            self.assertEqual(
                {frozenset(cycle["scc"]) for cycle in report["cycles"]},
                {frozenset({"dev_cache/main", "dev_cache/feature_gate/feature_gate"})},
            )

        with self.subTest("flat layout preferred over nested"):
            root = self.temporary_repo()
            self.write_module(root, "stage1/layout/use.keel", "import target\n")
            self.write_module(
                root,
                "stage1/layout/target.keel",
                "import layout.use\n",
            )
            self.write_module(
                root,
                "stage1/layout/target/target.keel",
                "fn nested_target() -> i64 { return 0 }\n",
            )

            result, report = self.audit_json(root)

            self.assertEqual(result.returncode, 1)
            self.assertEqual(
                {frozenset(cycle["scc"]) for cycle in report["cycles"]},
                {frozenset({"layout/target", "layout/use"})},
            )

    def test_singleton_self_loop(self):
        root = self.temporary_repo()
        self.write_module(root, "stage1/self_loop.keel", "import self_loop\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            {
                "scc": ["self_loop"],
                "path": ["self_loop", "self_loop"],
            },
            report["cycles"],
        )

    def test_layering_entry_root_fallbacks(self):
        root = self.temporary_repo()
        self.write_module(root, "stage1/fallback_leaf.keel", "fn fallback_leaf() -> i64 { return 0 }\n")
        self.write_module(root, "stage1/local/parser.keel", "fn parse() -> i64 { return 0 }\n")
        self.write_module(root, "std/uses_leaf.keel", "import missing.fallback_leaf\n")
        self.write_module(root, "std/uses_local.keel", "import local.parser\n")
        self.write_module(
            root,
            "std/line_after_comment.keel",
            "/* outer\n"
            "   /* inner */\n"
            "*/\n"
            "\n"
            "import stage1.local\n",
        )
        self.write_module(root, "rt/uses_leaf.keel", "import missing.fallback_leaf\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        violations = {
            (item["layer"], item["module"], item["import"])
            for item in report["layering_violations"]
        }
        self.assertEqual(
            violations,
            {
                ("std", "std/uses_leaf.keel", "missing.fallback_leaf"),
                ("std", "std/uses_local.keel", "local.parser"),
                ("std", "std/line_after_comment.keel", "stage1.local"),
                ("rt", "rt/uses_leaf.keel", "missing.fallback_leaf"),
            },
        )
        line_after_comment = next(
            item
            for item in report["layering_violations"]
            if item["module"] == "std/line_after_comment.keel"
        )
        self.assertEqual(line_after_comment["line"], 5)

    def test_two_and_three_node_cycles(self):
        root = self.temporary_repo()
        self.write_module(
            root,
            "stage1/cycle_two_a.keel",
            '// import cycle_two_ignored\nimport cycle_two_b\n',
        )
        self.write_module(root, "stage1/cycle_two_b.keel", "import stage1.cycle_two_a\n")
        self.write_module(root, "stage1/cycle_three_a.keel", "import cycle_three_b\n")
        self.write_module(root, "stage1/cycle_three_b.keel", "import cycle_three_c\n")
        self.write_module(root, "stage1/cycle_three_c.keel", "import stage1.cycle_three_a\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        self.assertFalse(report["ok"])
        paths = {tuple(cycle["path"]) for cycle in report["cycles"]}
        self.assertIn(("cycle_two_a", "cycle_two_b", "cycle_two_a"), paths)
        self.assertIn(
            ("cycle_three_a", "cycle_three_b", "cycle_three_c", "cycle_three_a"),
            paths,
        )

    def test_direct_and_transitive_facade_inversions(self):
        root = self.temporary_repo()
        self.write_module(root, "stage1/foo.keel", "import foo_sub\nimport foo_a\n")
        self.write_module(root, "stage1/foo_sub.keel", "import foo\n")
        self.write_module(root, "stage1/foo_a.keel", "import helper\n")
        self.write_module(root, "stage1/helper.keel", "import foo\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        self.assertFalse(report["ok"])
        inversions = {
            (item["facade"], item["child"], tuple(item["path"]))
            for item in report["facade_inversions"]
        }
        self.assertIn(("foo", "foo_sub", ("foo_sub", "foo")), inversions)
        self.assertIn(("foo", "foo_a", ("foo_a", "helper", "foo")), inversions)

    def test_import_candidate_precedence(self):
        resolve_import = runpy.run_path(str(SCRIPT))["resolve_import"]
        root = self.temporary_repo()
        source = self.write_module(
            root,
            "stage1/candidate_consumer.keel",
            "fn consume() -> i64 { return 0 }\n",
        )

        with self.subTest("relative flat preferred over nested"):
            flat = self.write_module(
                root,
                "stage1/relative_flat.keel",
                "fn relative_flat() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "stage1/relative_flat/relative_flat.keel",
                "fn nested_relative_flat() -> i64 { return 0 }\n",
            )
            self.assertEqual(resolve_import(source, "relative_flat", root), flat)

        with self.subTest("relative nested fallback"):
            nested = self.write_module(
                root,
                "stage1/relative_nested/relative_nested.keel",
                "fn relative_nested() -> i64 { return 0 }\n",
            )
            self.assertEqual(resolve_import(source, "relative_nested", root), nested)

        with self.subTest("relative entry-root leaf before nested"):
            leaf = self.write_module(
                root,
                "stage1/entry_leaf.keel",
                "fn entry_leaf() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "stage1/missing_relative/entry_leaf/entry_leaf.keel",
                "fn nested_entry_leaf() -> i64 { return 0 }\n",
            )
            self.assertEqual(
                resolve_import(source, "missing_relative.entry_leaf", root),
                leaf,
            )

        with self.subTest("explicit stage1 flat preferred over nested"):
            flat = self.write_module(
                root,
                "stage1/explicit_flat.keel",
                "fn explicit_flat() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "stage1/explicit_flat/explicit_flat.keel",
                "fn nested_explicit_flat() -> i64 { return 0 }\n",
            )
            self.assertEqual(resolve_import(source, "stage1.explicit_flat", root), flat)

        with self.subTest("explicit stage1 nested fallback retains stage1 prefix"):
            self.write_module(
                root,
                "stage1/explicit_nested/explicit_nested.keel",
                "fn explicit_nested() -> i64 { return 0 }\n",
            )
            self.assertIsNone(resolve_import(source, "stage1.explicit_nested", root))
            retained = self.write_module(
                root,
                "stage1/stage1/explicit_nested.keel",
                "fn retained_explicit_nested() -> i64 { return 0 }\n",
            )
            self.assertEqual(
                resolve_import(source, "stage1.explicit_nested", root),
                retained,
            )

        with self.subTest("explicit stage1 entry-root leaf before nested"):
            leaf = self.write_module(
                root,
                "stage1/explicit_entry_leaf.keel",
                "fn explicit_entry_leaf() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "stage1/explicit_missing/explicit_entry_leaf/explicit_entry_leaf.keel",
                "fn nested_explicit_entry_leaf() -> i64 { return 0 }\n",
            )
            self.assertEqual(
                resolve_import(
                    source,
                    "stage1.explicit_missing.explicit_entry_leaf",
                    root,
                ),
                leaf,
            )

        with self.subTest("mounted roots prefer nested before flat"):
            std_nested = self.write_module(
                root,
                "std/mounted_std/mounted_std.keel",
                "fn mounted_std() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "std/mounted_std.keel",
                "fn flat_std() -> i64 { return 0 }\n",
            )
            rt_nested = self.write_module(
                root,
                "rt/mounted_rt/mounted_rt.keel",
                "fn mounted_rt() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "rt/mounted_rt.keel",
                "fn flat_rt() -> i64 { return 0 }\n",
            )

            self.assertEqual(
                resolve_import(source, "std.mounted_std", root),
                std_nested,
            )
            self.assertEqual(
                resolve_import(source, "rt.mounted_rt", root),
                rt_nested,
            )

        with self.subTest("mounted roots use flat when nested is absent"):
            std_flat = self.write_module(
                root,
                "std/flat_std.keel",
                "fn flat_std_only() -> i64 { return 0 }\n",
            )
            rt_flat = self.write_module(
                root,
                "rt/flat_rt.keel",
                "fn flat_rt_only() -> i64 { return 0 }\n",
            )

            self.assertEqual(
                resolve_import(source, "std.flat_std", root),
                std_flat,
            )
            self.assertEqual(
                resolve_import(source, "rt.flat_rt", root),
                rt_flat,
            )

    def test_keelc_s1_entrypoint_direct_and_transitive_inversions(self):
        root = self.temporary_repo()
        self.write_module(
            root,
            "stage1/keelc_s1.keel",
            "import driver_main\n"
            "import keelc_s1_check\n"
            "\n"
            "fn main() -> i64 { return 0 }\n",
        )
        self.write_module(root, "stage1/driver_main.keel", "import keelc_s1\n")
        self.write_module(root, "stage1/keelc_s1_check.keel", "import helper\n")
        self.write_module(root, "stage1/helper.keel", "import keelc_s1\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        self.assertEqual(report["facades"], ["keelc_s1"])
        self.assertEqual(
            report["facade_inversions"],
            [
                {
                    "facade": "keelc_s1",
                    "child": "driver_main",
                    "path": ["driver_main", "keelc_s1"],
                },
                {
                    "facade": "keelc_s1",
                    "child": "keelc_s1_check",
                    "path": ["keelc_s1_check", "helper", "keelc_s1"],
                },
            ],
        )

    def test_thin_non_prefix_facade_inversion(self):
        root = self.temporary_repo()
        self.write_module(root, "stage1/facade.keel", "import alpha\nimport beta\n")
        self.write_module(root, "stage1/alpha.keel", "import facade\n")
        self.write_module(root, "stage1/beta.keel", "fn beta() -> i64 { return 0 }\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        self.assertEqual(report["facades"], ["facade"])
        self.assertEqual(
            report["facade_inversions"],
            [
                {
                    "facade": "facade",
                    "child": "alpha",
                    "path": ["alpha", "facade"],
                },
            ],
        )

    def test_peeled_facade_rejects_child_back_import(self):
        parser_source = (
            "import parser_core\n"
            "import parser_helper\n"
            "\n"
            "fn parse() -> i64 { return 0 }\n"
        )
        with self.subTest("clean"):
            root = self.temporary_repo()
            self.write_module(root, "stage1/parser.keel", parser_source)
            self.write_module(
                root,
                "stage1/parser_core.keel",
                "fn parse_core() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "stage1/parser_helper.keel",
                "fn parse_helper() -> i64 { return 0 }\n",
            )

            result, report = self.audit_json(root)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("parser", report["facades"])
            self.assertEqual(report["facade_inversions"], [])

        with self.subTest("inverted"):
            root = self.temporary_repo()
            self.write_module(root, "stage1/parser.keel", parser_source)
            self.write_module(
                root,
                "stage1/parser_core.keel",
                "fn parse_core() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "stage1/parser_helper.keel",
                "import parser\nfn parse_helper() -> i64 { return 0 }\n",
            )

            result, report = self.audit_json(root)

            self.assertEqual(result.returncode, 1)
            self.assertIn(
                {
                    "facade": "parser",
                    "child": "parser_helper",
                    "path": ["parser_helper", "parser"],
                },
                report["facade_inversions"],
            )

    def test_peeled_facade_rejects_transitive_child_back_import(self):
        root = self.temporary_repo()
        self.write_module(
            root,
            "stage1/parser.keel",
            "import parser_core\n"
            "import parser_sub\n"
            "\n"
            "fn parse() -> i64 { return 0 }\n",
        )
        self.write_module(
            root,
            "stage1/parser_core.keel",
            "fn parse_core() -> i64 { return 0 }\n",
        )
        self.write_module(root, "stage1/parser_sub.keel", "import helper\n")
        self.write_module(root, "stage1/helper.keel", "import parser\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            {
                "facade": "parser",
                "child": "parser_sub",
                "path": ["parser_sub", "helper", "parser"],
            },
            report["facade_inversions"],
        )

    def test_repository_layering_violations(self):
        root = self.temporary_repo()
        self.write_module(root, "stage1/compiler.keel", "fn compile() -> i64 { return 0 }\n")
        self.write_module(root, "std/local/parser.keel", "fn parse() -> i64 { return 0 }\n")
        self.write_module(root, "std/local/use_parser.keel", "import parser\n")
        self.write_module(
            root,
            "std/clean.keel",
            '// import rt.mem\nfn clean() { let text = "import stage1.compiler" }\n',
        )
        self.write_module(root, "std/uses_rt.keel", "import rt.mem\n")
        self.write_module(root, "std/uses_stage1.keel", "import stage1.compiler\n")
        self.write_module(root, "rt/uses_rt.keel", "import rt.mem\n")
        self.write_module(root, "rt/uses_stage1.keel", "import stage1.compiler\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        self.assertFalse(report["ok"])
        violations = {
            (item["layer"], item["module"], item["import"])
            for item in report["layering_violations"]
        }
        self.assertEqual(
            violations,
            {
                ("std", "std/uses_rt.keel", "rt.mem"),
                ("std", "std/uses_stage1.keel", "stage1.compiler"),
                ("rt", "rt/uses_stage1.keel", "stage1.compiler"),
            },
        )

    def test_json_report_schema(self):
        result, report = self.audit_json(ROOT)

        self.assertEqual(result.returncode, 0)
        self.assertEqual(set(report), REPORT_KEYS)
        self.assertIsInstance(report["ok"], bool)
        self.assertIsInstance(report["stage1_modules"], int)
        self.assertIsInstance(report["stage1_edges"], int)
        self.assertIsInstance(report["facades"], list)
        self.assertIsInstance(report["cycles"], list)
        self.assertIsInstance(report["facade_inversions"], list)
        self.assertIsInstance(report["layering_violations"], list)


if __name__ == "__main__":
    unittest.main()
