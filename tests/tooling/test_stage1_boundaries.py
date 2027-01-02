"""Tests for the stage1 acyclicity, facade, and layering boundary audit."""

from __future__ import annotations

from dataclasses import dataclass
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
    "package_counts",
    "facades",
    "cycles",
    "facade_inversions",
    "layering_violations",
    "package_layer_violations",
    "banned_legacy_files",
}
REQUIRED_FACADES = {
    "diagnostics/incident_bundle",
    "diagnostics/incident_trigger_model",
    "direct_aarch64/arm64_lower",
    "direct_x86_64/x64_lower",
    "driver_doc",
    "driver_fmt_lint",
    "driver_inspect",
    "driver_lsp",
    "driver_query",
    "host_debug_decode",
    "host_platform_services",
    "host_project_build",
    "kova_hir",
    "kova_hir_check",
    "kova_query",
    "kova_s1",
    "kova_syntax",
    "llvm_ir_analysis",
    "obs_runtime_contract",
    "pir/hir_to_cbpir",
    "v2/jit/mod",
}

BOUNDARY_STEP_NAME = "Enforce Stage-1 architecture boundaries"
AUDIT_COMMAND = "python3 -B scripts/audit_stage1_boundaries.py"
UNIT_TEST_COMMAND = (
    "python3 -B -m unittest -v tests/tooling/test_stage1_boundaries.py"
)
EXECUTABLE_RUN_LINES = (AUDIT_COMMAND, UNIT_TEST_COMMAND)


@dataclass(frozen=True)
class WorkflowStep:
    text: str
    entry: str
    keys: dict[str, str]
    run_lines: tuple[str, ...]


def prebuilt_suite_steps(workflow_text):
    lines = workflow_text.splitlines()
    try:
        job_start = lines.index("  prebuilt-suites:")
    except ValueError as error:
        raise ValueError("prebuilt-suites job not found") from error
    job_indent = len(lines[job_start]) - len(lines[job_start].lstrip())
    job_end = next(
        (
            index
            for index in range(job_start + 1, len(lines))
            if lines[index].strip()
            and len(lines[index]) - len(lines[index].lstrip()) <= job_indent
        ),
        len(lines),
    )
    try:
        steps_start = next(
            index
            for index in range(job_start + 1, job_end)
            if lines[index].strip() == "steps:"
            and len(lines[index]) - len(lines[index].lstrip()) == job_indent + 2
        )
    except StopIteration as error:
        raise ValueError("prebuilt-suites steps block not found") from error
    step_indent = job_indent + 4
    step_starts = [
        index
        for index in range(steps_start + 1, job_end)
        if (
            len(lines[index]) - len(lines[index].lstrip()) == step_indent
            and (
                lines[index].lstrip() == "-"
                or lines[index].lstrip().startswith("- ")
            )
        )
    ]
    if not step_starts:
        raise ValueError("prebuilt-suites has no steps")
    step_ends = step_starts[1:] + [job_end]
    return [
        parse_prebuilt_suite_step(lines[start:end], step_indent)
        for start, end in zip(step_starts, step_ends)
    ]


def parse_prebuilt_suite_step(step_lines, step_indent):
    text = "\n".join(step_lines)
    first_line = step_lines[0].strip()
    entry = first_line[1:].strip()
    key_indent = step_indent + 2
    keys = {}
    if entry and not entry.startswith("&"):
        key, separator, value = entry.partition(":")
        if separator:
            keys[key.strip()] = value.strip()

    for line in step_lines[1:]:
        if not line.strip():
            continue
        if len(line) - len(line.lstrip()) != key_indent:
            continue
        key, separator, value = line.strip().partition(":")
        if separator and key.strip() and not key.strip().startswith("#"):
            keys[key.strip()] = value.strip()

    run_lines = ()
    for index, line in enumerate(step_lines):
        if not line.strip():
            continue
        if len(line) - len(line.lstrip()) != key_indent:
            continue
        key, separator, value = line.strip().partition(":")
        if not separator or key.strip() != "run":
            continue
        value = value.strip()
        if value not in {"", "|", "|-", "|+", ">", ">-", ">+"}:
            run_lines = (value,)
            break
        block = []
        for block_line in step_lines[index + 1 :]:
            if block_line.strip():
                block_indent = len(block_line) - len(block_line.lstrip())
                if block_indent <= key_indent:
                    break
            block.append(block_line.strip())
        run_lines = tuple(block)
        break

    return WorkflowStep(
        text=text,
        entry=entry,
        keys=keys,
        run_lines=run_lines,
    )


def boundary_step_contract_errors(workflow_text):
    steps = prebuilt_suite_steps(workflow_text)
    errors = []
    boundary_indices = [
        index
        for index, step in enumerate(steps)
        if step.keys.get("name") == BOUNDARY_STEP_NAME
    ]
    if len(boundary_indices) != 1:
        return [
            f"expected exactly one {BOUNDARY_STEP_NAME!r} step, "
            f"found {len(boundary_indices)}"
        ]
    boundary_index = boundary_indices[0]
    boundary_step = steps[boundary_index]

    checkout_indices = [
        index
        for index, step in enumerate(steps)
        if step.entry == "&checkout"
        and step.keys.get("uses") == "actions/checkout@v6"
    ]
    if len(checkout_indices) != 1:
        errors.append(
            "expected exactly one checkout step anchored with &checkout and "
            "using actions/checkout@v6"
        )
    elif boundary_index != checkout_indices[0] + 1:
        errors.append(
            f"{BOUNDARY_STEP_NAME!r} must immediately follow the checkout step"
        )

    setup_kova_indices = [
        index
        for index, step in enumerate(steps)
        if step.keys.get("id") == "setup-kova"
    ]
    if len(setup_kova_indices) != 1:
        errors.append("expected exactly one setup-kova step")
    elif boundary_index >= setup_kova_indices[0]:
        errors.append(f"{BOUNDARY_STEP_NAME!r} must precede setup-kova")

    if "if" in boundary_step.keys:
        errors.append(
            f"{BOUNDARY_STEP_NAME!r} must not have a step-level if: guard"
        )
    continue_on_error = boundary_step.keys.get("continue-on-error")
    if (
        continue_on_error is not None
        and continue_on_error.strip().lower() == "true"
    ):
        errors.append(
            f"{BOUNDARY_STEP_NAME!r} must not set continue-on-error: true"
        )

    executable_lines = [
        line
        for line in boundary_step.run_lines
        if line and not line.startswith("#")
    ]
    if executable_lines != list(EXECUTABLE_RUN_LINES):
        errors.append(
            "boundary step executable run lines must be exactly "
            f"{list(EXECUTABLE_RUN_LINES)!r}, got {executable_lines!r}"
        )
    return errors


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
        self.assertEqual(
            set(report["package_counts"]),
            {"kova_driver", "kova_hir", "kova_llvm", "kova_pir", "kova_syntax"},
        )
        self.assertEqual(report["cycles"], [])
        self.assertEqual(report["facade_inversions"], [])
        self.assertEqual(report["layering_violations"], [])
        self.assertEqual(report["package_layer_violations"], [])
        self.assertEqual(report["banned_legacy_files"], [])
        self.assertEqual(set(report["facades"]), REQUIRED_FACADES)

    def test_hir_submodules_cannot_import_pir(self):
        violations = runpy.run_path(str(SCRIPT))["package_layer_violations"]
        graph = {
            "kova_hir_borrow": {"hir/cfg_place_state"},
            "pir/cleanup_obligations": {"hir/cfg_place_state"},
            "hir/cfg_place_state": {"pir/cbpir_format"},
        }
        self.assertEqual(violations(graph), [{
            "source": "hir/cfg_place_state", "source_package": "kova_hir",
            "target": "pir/cbpir_format", "target_package": "kova_pir",
        }])

    def test_ci_prebuilt_suites_runs_boundary_linter_and_tests(self):
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(
            encoding="utf-8"
        )
        self.assertEqual(boundary_step_contract_errors(workflow), [])

    def test_ci_boundary_step_rejects_commented_command_and_false_guard(self):
        workflow = """\
jobs:
  prebuilt-suites:
    steps:
      - &checkout
        uses: actions/checkout@v6
      - name: Enforce Stage-1 architecture boundaries
        run: |
          python3 -B scripts/audit_stage1_boundaries.py
          python3 -B -m unittest -v tests/tooling/test_stage1_boundaries.py
      - name: Install prebuilt Kova
        id: setup-kova
        uses: kova-pl/setup-kova@main
  next-job:
    steps: []
"""
        self.assertEqual(boundary_step_contract_errors(workflow), [])

        with self.subTest("commented audit command"):
            commented = workflow.replace(
                f"          {AUDIT_COMMAND}\n",
                f"          # {AUDIT_COMMAND}\n",
            )
            commented_errors = boundary_step_contract_errors(commented)
            self.assertTrue(
                any(
                    "boundary step executable run lines must be exactly" in error
                    for error in commented_errors
                ),
                commented_errors,
            )

        with self.subTest("shell-level if guard"):
            shell_guarded = workflow.replace(
                f"          {AUDIT_COMMAND}\n"
                f"          {UNIT_TEST_COMMAND}\n",
                "          if false; then\n"
                f"            {AUDIT_COMMAND}\n"
                f"            {UNIT_TEST_COMMAND}\n"
                "          fi\n",
            )
            shell_guarded_errors = boundary_step_contract_errors(shell_guarded)
            self.assertTrue(
                any(
                    "boundary step executable run lines must be exactly" in error
                    for error in shell_guarded_errors
                ),
                shell_guarded_errors,
            )

        with self.subTest("step-level if guard"):
            guarded = workflow.replace(
                f"      - name: {BOUNDARY_STEP_NAME}\n",
                f"      - name: {BOUNDARY_STEP_NAME}\n        if: false\n",
            )
            self.assertIn(
                f"{BOUNDARY_STEP_NAME!r} must not have a step-level if: guard",
                boundary_step_contract_errors(guarded),
            )

    def test_nested_block_comments_and_literals_hide_imports(self):
        root = self.temporary_repo()
        self.write_module(
            root,
            "compiler/hidden_target.kova",
            "fn hidden_target() -> i64 { return 0 }\n",
        )
        self.write_module(
            root,
            "compiler/scanner_safe.kova",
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
            "compiler/lazy_cycle_a.kova",
            "    lazy import lazy_cycle_b /* before dot */ . /* after dot */ { value }\n",
        )
        self.write_module(
            root,
            "compiler/lazy_cycle_b.kova",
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
            self.write_module(root, "compiler/dev_cache/main.kova", "import feature_gate\n")
            self.write_module(
                root,
                "compiler/dev_cache/feature_gate/feature_gate.kova",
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
            self.write_module(root, "compiler/layout/use.kova", "import target\n")
            self.write_module(
                root,
                "compiler/layout/target.kova",
                "import layout.use\n",
            )
            self.write_module(
                root,
                "compiler/layout/target/target.kova",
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
        self.write_module(root, "compiler/self_loop.kova", "import self_loop\n")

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
        self.write_module(root, "compiler/fallback_leaf.kova", "fn fallback_leaf() -> i64 { return 0 }\n")
        self.write_module(root, "compiler/local/parser.kova", "fn parse() -> i64 { return 0 }\n")
        self.write_module(root, "std/uses_leaf.kova", "import missing.fallback_leaf\n")
        self.write_module(root, "std/uses_local.kova", "import local.parser\n")
        self.write_module(
            root,
            "std/line_after_comment.kova",
            "/* outer\n"
            "   /* inner */\n"
            "*/\n"
            "\n"
            "import stage1.local\n",
        )
        self.write_module(root, "runtime/uses_leaf.kova", "import missing.fallback_leaf\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        violations = {
            (item["layer"], item["module"], item["import"])
            for item in report["layering_violations"]
        }
        self.assertEqual(
            violations,
            {
                ("std", "std/uses_leaf.kova", "missing.fallback_leaf"),
                ("std", "std/uses_local.kova", "local.parser"),
                ("std", "std/line_after_comment.kova", "stage1.local"),
                ("rt", "runtime/uses_leaf.kova", "missing.fallback_leaf"),
            },
        )
        line_after_comment = next(
            item
            for item in report["layering_violations"]
            if item["module"] == "std/line_after_comment.kova"
        )
        self.assertEqual(line_after_comment["line"], 5)

    def test_two_and_three_node_cycles(self):
        root = self.temporary_repo()
        self.write_module(
            root,
            "compiler/cycle_two_a.kova",
            '// import cycle_two_ignored\nimport cycle_two_b\n',
        )
        self.write_module(root, "compiler/cycle_two_b.kova", "import stage1.cycle_two_a\n")
        self.write_module(root, "compiler/cycle_three_a.kova", "import cycle_three_b\n")
        self.write_module(root, "compiler/cycle_three_b.kova", "import cycle_three_c\n")
        self.write_module(root, "compiler/cycle_three_c.kova", "import stage1.cycle_three_a\n")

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
        self.write_module(root, "compiler/foo.kova", "import foo_sub\nimport foo_a\n")
        self.write_module(root, "compiler/foo_sub.kova", "import foo\n")
        self.write_module(root, "compiler/foo_a.kova", "import helper\n")
        self.write_module(root, "compiler/helper.kova", "import foo\n")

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
            "compiler/candidate_consumer.kova",
            "fn consume() -> i64 { return 0 }\n",
        )

        with self.subTest("relative flat preferred over nested"):
            flat = self.write_module(
                root,
                "compiler/relative_flat.kova",
                "fn relative_flat() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "compiler/relative_flat/relative_flat.kova",
                "fn nested_relative_flat() -> i64 { return 0 }\n",
            )
            self.assertEqual(resolve_import(source, "relative_flat", root), flat)

        with self.subTest("relative nested fallback"):
            nested = self.write_module(
                root,
                "compiler/relative_nested/relative_nested.kova",
                "fn relative_nested() -> i64 { return 0 }\n",
            )
            self.assertEqual(resolve_import(source, "relative_nested", root), nested)

        with self.subTest("relative entry-root leaf before nested"):
            leaf = self.write_module(
                root,
                "compiler/entry_leaf.kova",
                "fn entry_leaf() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "compiler/missing_relative/entry_leaf/entry_leaf.kova",
                "fn nested_entry_leaf() -> i64 { return 0 }\n",
            )
            self.assertEqual(
                resolve_import(source, "missing_relative.entry_leaf", root),
                leaf,
            )

        with self.subTest("explicit logical stage1 flat preferred over nested"):
            flat = self.write_module(
                root,
                "compiler/explicit_flat.kova",
                "fn explicit_flat() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "compiler/explicit_flat/explicit_flat.kova",
                "fn nested_explicit_flat() -> i64 { return 0 }\n",
            )
            self.assertEqual(resolve_import(source, "stage1.explicit_flat", root), flat)

        with self.subTest("explicit logical stage1 nested fallback retains stage1 prefix"):
            self.write_module(
                root,
                "compiler/explicit_nested/explicit_nested.kova",
                "fn explicit_nested() -> i64 { return 0 }\n",
            )
            self.assertIsNone(resolve_import(source, "stage1.explicit_nested", root))
            retained = self.write_module(
                root,
                "compiler/stage1/explicit_nested.kova",
                "fn retained_explicit_nested() -> i64 { return 0 }\n",
            )
            self.assertEqual(
                resolve_import(source, "stage1.explicit_nested", root),
                retained,
            )

        with self.subTest("explicit logical stage1 entry-root leaf before nested"):
            leaf = self.write_module(
                root,
                "compiler/explicit_entry_leaf.kova",
                "fn explicit_entry_leaf() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "compiler/explicit_missing/explicit_entry_leaf/explicit_entry_leaf.kova",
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
                "std/mounted_std/mounted_std.kova",
                "fn mounted_std() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "std/mounted_std.kova",
                "fn flat_std() -> i64 { return 0 }\n",
            )
            rt_nested = self.write_module(
                root,
                "runtime/mounted_rt/mounted_rt.kova",
                "fn mounted_rt() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "runtime/mounted_rt.kova",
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
                "std/flat_std.kova",
                "fn flat_std_only() -> i64 { return 0 }\n",
            )
            rt_flat = self.write_module(
                root,
                "runtime/flat_rt.kova",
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

    def test_kova_s1_entrypoint_direct_and_transitive_inversions(self):
        root = self.temporary_repo()
        self.write_module(
            root,
            "compiler/kova_s1.kova",
            "import driver_main\n"
            "import kova_s1_check\n"
            "\n"
            "fn main() -> i64 { return 0 }\n",
        )
        self.write_module(root, "compiler/driver_main.kova", "import kova_s1\n")
        self.write_module(root, "compiler/kova_s1_check.kova", "import helper\n")
        self.write_module(root, "compiler/helper.kova", "import kova_s1\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        self.assertEqual(report["facades"], ["kova_s1"])
        self.assertEqual(
            report["facade_inversions"],
            [
                {
                    "facade": "kova_s1",
                    "child": "driver_main",
                    "path": ["driver_main", "kova_s1"],
                },
                {
                    "facade": "kova_s1",
                    "child": "kova_s1_check",
                    "path": ["kova_s1_check", "helper", "kova_s1"],
                },
            ],
        )

    def test_thin_non_prefix_facade_inversion(self):
        root = self.temporary_repo()
        self.write_module(root, "compiler/facade.kova", "import alpha\nimport beta\n")
        self.write_module(root, "compiler/alpha.kova", "import facade\n")
        self.write_module(root, "compiler/beta.kova", "fn beta() -> i64 { return 0 }\n")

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
            "import parser_api_core\n"
            "import parser_api_helper\n"
            "\n"
            "fn parse() -> i64 { return 0 }\n"
        )
        with self.subTest("clean"):
            root = self.temporary_repo()
            self.write_module(root, "compiler/parser_api.kova", parser_source)
            self.write_module(
                root,
                "compiler/parser_api_core.kova",
                "fn parse_core() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "compiler/parser_api_helper.kova",
                "fn parse_helper() -> i64 { return 0 }\n",
            )

            result, report = self.audit_json(root)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("parser_api", report["facades"])
            self.assertEqual(report["facade_inversions"], [])

        with self.subTest("inverted"):
            root = self.temporary_repo()
            self.write_module(root, "compiler/parser_api.kova", parser_source)
            self.write_module(
                root,
                "compiler/parser_api_core.kova",
                "fn parse_core() -> i64 { return 0 }\n",
            )
            self.write_module(
                root,
                "compiler/parser_api_helper.kova",
                "import parser_api\nfn parse_helper() -> i64 { return 0 }\n",
            )

            result, report = self.audit_json(root)

            self.assertEqual(result.returncode, 1)
            self.assertIn(
                {
                    "facade": "parser_api",
                    "child": "parser_api_helper",
                    "path": ["parser_api_helper", "parser_api"],
                },
                report["facade_inversions"],
            )

    def test_peeled_facade_rejects_transitive_child_back_import(self):
        root = self.temporary_repo()
        self.write_module(
            root,
            "compiler/parser_api.kova",
            "import parser_api_core\n"
            "import parser_api_sub\n"
            "\n"
            "fn parse() -> i64 { return 0 }\n",
        )
        self.write_module(
            root,
            "compiler/parser_api_core.kova",
            "fn parse_core() -> i64 { return 0 }\n",
        )
        self.write_module(root, "compiler/parser_api_sub.kova", "import helper\n")
        self.write_module(root, "compiler/helper.kova", "import parser_api\n")

        result, report = self.audit_json(root)

        self.assertEqual(result.returncode, 1)
        self.assertIn(
            {
                "facade": "parser_api",
                "child": "parser_api_sub",
                "path": ["parser_api_sub", "helper", "parser_api"],
            },
            report["facade_inversions"],
        )

    def test_repository_layering_violations(self):
        root = self.temporary_repo()
        self.write_module(root, "compiler/compiler.kova", "fn compile() -> i64 { return 0 }\n")
        self.write_module(root, "std/local/parser.kova", "fn parse() -> i64 { return 0 }\n")
        self.write_module(root, "std/local/use_parser.kova", "import parser\n")
        self.write_module(
            root,
            "std/clean.kova",
            '// import rt.mem\nfn clean() { let text = "import stage1.compiler" }\n',
        )
        self.write_module(root, "std/uses_rt.kova", "import rt.mem\n")
        self.write_module(root, "std/uses_rt_atomic.kova", "import rt.atomic\n")
        self.write_module(root, "std/uses_core.kova", "import core.obs.events\n")
        self.write_module(root, "std/uses_stage1.kova", "import stage1.compiler\n")
        self.write_module(root, "runtime/uses_rt.kova", "import rt.mem\n")
        self.write_module(root, "runtime/uses_stage1.kova", "import stage1.compiler\n")
        self.write_module(root, "core/legacy.kova", "fn leaf() {}\n")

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
                ("core", "core/legacy.kova", ""),
                ("std", "std/uses_core.kova", "core.obs.events"),
                ("std", "std/uses_rt.kova", "rt.mem"),
                ("std", "std/uses_stage1.kova", "stage1.compiler"),
                ("rt", "runtime/uses_stage1.kova", "stage1.compiler"),
            },
        )

    def test_json_report_schema(self):
        result, report = self.audit_json(ROOT)

        self.assertEqual(result.returncode, 0)
        self.assertEqual(set(report), REPORT_KEYS)
        self.assertIsInstance(report["ok"], bool)
        self.assertIsInstance(report["stage1_modules"], int)
        self.assertIsInstance(report["stage1_edges"], int)
        self.assertIsInstance(report["package_counts"], dict)
        self.assertIsInstance(report["facades"], list)
        self.assertIsInstance(report["cycles"], list)
        self.assertIsInstance(report["facade_inversions"], list)
        self.assertIsInstance(report["layering_violations"], list)
        self.assertIsInstance(report["package_layer_violations"], list)
        self.assertIsInstance(report["banned_legacy_files"], list)


if __name__ == "__main__":
    unittest.main()
