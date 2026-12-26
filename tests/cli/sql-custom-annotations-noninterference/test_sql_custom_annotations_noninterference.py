"""KOV-2029: SQL samples and custom metadata do not interfere with execution.

Test/example only. No `compiler/`, `std/`, `runtime/`, or C++ edits, no new
keywords, and no relaxed safety checks.

The named sample `examples/sql_demo/v1_spring_aop_replacement.kova` cannot run
on this baseline: its pure-Kova SQL engine still calls retired std APIs
(`Bytes.create`, `Bytes.owned_with_capacity`, `Vec.try_owned_with_capacity`).
The executable twin `v1_spring_aop_replacement_noninterference.kova` keeps the
sample's annotation block verbatim and its admission/transaction/retry
contract while staying self-contained, so the differential controls below
actually execute. Controls mutate only explicitly marked regions of the twin.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
EXAMPLE = ROOT / "examples/sql_demo/v1_spring_aop_replacement.kova"
TWIN = ROOT / "examples/sql_demo/v1_spring_aop_replacement_noninterference.kova"

RETIRED_SQL_ENGINE_APIS = (
    "Bytes.create",
    "owned_with_capacity",
    "try_owned_with_capacity",
)

# Six explicit admission probes, in source order:
#   path, method, permission, remaining, admitted, permission-before-budget.
EXPECTED_ADMIT = "404/405/403/429/200/403"
EXPECTED_STDOUT = (
    f"admit={EXPECTED_ADMIT} "
    "member=1/0/1 guest=0/0/0 reject=0/1/1 sql=tenant,tenant_id\n"
)

R22_STDOUT = "404/405/403/429/200 committed=1/1 rejected=0/1/1\n"
R22_ORDER = ("404", "405", "403", "429", "200")

SYMBOL_PREFIX = "kova_fn_sql_demo_v1_spring_aop_replacement_noninterference__"
CALL_IN_FRAME = re.compile(
    r"call [^\n]*?@kova_fn_sql_demo_v1_spring_aop_replacement_noninterference__(\w+)\("
)

LOCATION = re.compile(r"([A-Za-z]:[\\/][^\"\n]*?\.kova|[^\"\n]*?\.kova)\s*:\s*\d+\s*:\s*\d+")
LITERAL = re.compile(r"@\.pir\.str\.\d+")

PASSIVE_MUTATIONS = (
    (
        "swap-auth-rate-limit",
        '@post("/orders")\n@auth(role: "member")\n@rate_limit(rps: 500)',
        '@post("/orders")\n@rate_limit(rps: 500)\n@auth(role: "member")',
    ),
    (
        "drop-auth",
        '@post("/orders")\n@auth(role: "member")\n@rate_limit(rps: 500)',
        '@post("/orders")\n@rate_limit(rps: 500)',
    ),
    (
        "drop-rate-limit",
        '@post("/orders")\n@auth(role: "member")\n@rate_limit(rps: 500)',
        '@post("/orders")\n@auth(role: "member")',
    ),
    ("auth-admin-everything", '@auth(role: "member")', '@auth(role: "admin", scopes: ["everything"])'),
    ("auth-no-role", '@auth(role: "member")', '@auth(who: "anyone", role: "guest")'),
    ("rate-limit-zero", "@rate_limit(rps: 500)", "@rate_limit(rps: 0, burst: 0)"),
    ("rate-limit-nonsense", "@rate_limit(rps: 500)", "@rate_limit(rps: 999999, burst: 100000)"),
    ("post-other-route", '@post("/orders")', '@post("/orders/{tenant}", method: "DELETE")'),
    (
        "auth-before-post",
        '@post("/orders")\n@auth(role: "member")',
        '@auth(role: "member")\n@post("/orders")',
    ),
    (
        "rate-limit-before-post",
        '@post("/orders")\n@auth(role: "member")\n@rate_limit(rps: 500)',
        '@rate_limit(rps: 500)\n@post("/orders")\n@auth(role: "member")',
    ),
)

POSITIVE_MUTATIONS = (
    (
        "drop-channel-guard",
        '    if remaining < 1 { return reject_budget() }\n',
        "",
        "admit=404/405/403/200/200/403",
    ),
    (
        "reorder-channel-guard",
        '\n    if role != "member" { return reject_permission() }\n    if remaining < 1 { return reject_budget() }',
        '\n    if remaining < 1 { return reject_budget() }\n    if role != "member" { return reject_permission() }',
        "admit=404/405/403/429/200/429",
    ),
    (
        "drop-permission-guard",
        '    if role != "member" { return reject_permission() }\n',
        "",
        "admit=404/405/200/429/200/429",
    ),
)

SAFETY_CONTROLS = (
    (
        "must-compliance-off-by-one",
        "    if attempt < 1 { return Err(11) }\n    return Ok(7)",
        "    if attempt > 1 { return Err(11) }\n    return Ok(7)",
        "branch",
    ),
    (
        "auth-target-mask-preserved",
        "struct OrderStore {",
        '@auth(role: "member")\nstruct OrderStore {',
        "E0801",
    ),
)

R22_CASES = (
    "r22_same_name_consumer.kova",
    "r22_unselected_rulepack.kova",
    "r22_no_handler.kova",
)


def kova_compiler() -> Path:
    configured = os.environ.get("KOVA_BIN")
    if not configured:
        raise unittest.SkipTest("KOVA_BIN is not configured")
    path = Path(configured).expanduser().resolve()
    if not path.is_file():
        raise unittest.SkipTest(f"KOVA_BIN is not a file: {path}")
    return path


def consume_compiler_arg() -> None:
    """Accept the CTest-style compiler path without letting unittest parse it as a test name."""
    for index, arg in enumerate(sys.argv[1:], start=1):
        if arg.startswith("-"):
            continue
        candidate = Path(arg)
        if candidate.is_file():
            os.environ.setdefault("KOVA_BIN", str(candidate.resolve()))
            sys.argv.pop(index)
            return


class NonInterferenceTest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.compiler = kova_compiler()
        cls.env = {
            **os.environ,
            "KEEL_FRONTEND_CACHE": "0",
            "KEEL_CGU_COUNT": "1",
            "KOVA_CGU_JOBS": "1",
            "KOVA_QUERY_JOBS": "1",
            "KOVA_NO_CACHE": "1",
            "KOVA_SOURCE_ROOT": str(ROOT),
            "KEEL_SOURCE_ROOT": str(ROOT),
            "KOVA_STD_DIR": str(ROOT / "std"),
            "KEEL_STD_DIR": str(ROOT / "std"),
            "KOVA_INSTALLED_ROOT": str(ROOT),
            "KEEL_INSTALLED_ROOT": str(ROOT),
        }
        cls.env.pop("KOVA_COMPLETE", None)

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="kov2029-")
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)

    # ---- process helpers ----

    def run_kova(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(self.compiler), *args],
            cwd=str(cwd or ROOT),
            env=self.env,
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )

    def diagnostics(self, source: Path | str) -> list[dict]:
        result = self.run_kova("check", str(source), "--format=json")
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        return [item for target in json.loads(result.stdout)["targets"] for item in target["diagnostics"]]

    def errors(self, source: Path | str) -> list[dict]:
        return [item for item in self.diagnostics(source) if item["severity"] == "error"]

    def run_fixture(self, source: Path | str, *, expect: int = 0) -> str:
        result = self.run_kova("run", str(source), "--opt=0")
        self.assertEqual(result.returncode, expect, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "", result.stderr)
        return result.stdout.replace("\r\n", "\n")

    def emit_ir(self, source: Path | str, opt: int = 0) -> str:
        result = self.run_kova("check", str(source), f"--opt={opt}", "--emit-llvm")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return self.normalize(result.stdout.replace("\r\n", "\n"))

    @staticmethod
    def normalize(ir: str) -> str:
        """Remove volatile source paths/lines, literal IDs, attribute/SSA numbers."""
        normalized = LOCATION.sub("<src>:<line>:<col>", ir)
        normalized = re.sub(r'\[[0-9]+ x i8\] c"<src>', '[N x i8] c"<src>', normalized)
        normalized = re.sub(r"(?<!memory\(none\))\bi32 (?:124|66|123)\b", "i32 <traplen>", normalized)
        normalized = LITERAL.sub("<literal>", normalized)
        normalized = re.sub(r"#[0-9]+", "#N", normalized)
        return re.sub(r"%(?:\d+|retry_err)", "%N", normalized)

    # ---- source helpers ----

    def mark(self, source: str, name: str) -> tuple[int, int, str]:
        start_marker = f"// BEGIN-{name}\n"
        end_marker = f"// END-{name}\n"
        self.assertEqual(source.count(start_marker), 1, start_marker)
        self.assertEqual(source.count(end_marker), 1, end_marker)
        start = source.index(start_marker) + len(start_marker)
        end = source.index(end_marker, start)
        return start, end, source[start:end]

    def replace_marked(self, source: str, name: str, replacement: str) -> str:
        start, end, _ = self.mark(source, name)
        text = replacement if not replacement or replacement.endswith("\n") else replacement + "\n"
        return source[:start] + text + source[end:]

    def replace_explicit(self, source: str, old: str, new: str) -> str:
        self.assertEqual(source.count(old), 1, old)
        return source.replace(old, new)

    def variant(self, source: str, name: str) -> Path:
        path = self.work / f"{name}.kova"
        path.write_text(source, encoding="utf-8")
        return path

    # ---- IR helpers ----

    def frames(self, ir: str, function: str) -> list[str]:
        lines = ir.splitlines()
        starts = [
            index for index, line in enumerate(lines)
            if line.startswith("define ") and f"@{SYMBOL_PREFIX}{function}(" in line
        ]
        frames = []
        for start in starts:
            frame = []
            for line in lines[start:]:
                frame.append(line)
                if len(frame) > 1 and line.startswith("}"):
                    break
            frames.append("\n".join(frame))
        return frames

    def frame(self, ir: str, function: str) -> str:
        frames = self.frames(ir, function)
        self.assertEqual(len(frames), 1, function)
        return frames[0]

    def called_symbols(self, ir: str, function: str) -> set[str]:
        return {match.group(1) for match in CALL_IN_FRAME.finditer(self.frame(ir, function))}

    def call_site_before(self, ir: str, function: str, first: str, second: str) -> bool:
        frame = self.frame(ir, function)
        first_at = frame.find(f"__{first}(")
        second_at = frame.find(f"__{second}(")
        self.assertGreaterEqual(first_at, 0, first)
        self.assertGreaterEqual(second_at, 0, second)
        return first_at < second_at

    # ---- baseline / inventory ----

    def test_example_currently_fails_only_on_retired_sql_engine(self):
        errors = self.errors(EXAMPLE)
        self.assertNotEqual(errors, [])
        engine = [item for item in errors if "std.bytes.Bytes" in item["message"] or "std.collections.Vec" in item["message"]]
        self.assertTrue(engine, errors[:5])
        engine_sources = "\n\n".join(
            (ROOT / relative).read_text(encoding="utf-8")
            for relative in (
                "examples/sql_demo/parser.kova",
                "examples/sql_demo/storage.kova",
                "examples/sql_demo/wal.kova",
            )
        )
        for api in RETIRED_SQL_ENGINE_APIS:
            self.assertIn(api, engine_sources)
        self.assertNotEqual(self.run_kova("run", str(EXAMPLE), "--opt=0").returncode, 0)

    def test_twin_keeps_annotation_block_verbatim(self):
        twin = TWIN.read_text(encoding="utf-8")
        _, _, block = self.mark(twin, "ANNOTATIONS")
        self.assertEqual(block, '@post("/orders")\n@auth(role: "member")\n@rate_limit(rps: 500)\n')
        example = EXAMPLE.read_text(encoding="utf-8")
        for line in block.splitlines():
            self.assertIn(line, example)

    def test_twin_is_the_only_marked_noninterference_driver(self):
        twin = TWIN.read_text(encoding="utf-8")
        for name in ("ANNOTATIONS", "SQL-ANNOTATION", "SQL-COLUMN-ANNOTATION", "CUSTOM-ANNOTATION"):
            self.mark(twin, name)
        self.assertIn("@derive(SqlRow)", twin)
        self.assertIn('@sql(column: "tenant_id")', twin)
        self.assertIn('@audit_tag(note: "load-order marker only")', twin)
        self.assertNotIn("wt-kov1904", twin)
        self.assertEqual(twin.count("fn main() -> i64"), 1)

    def test_twin_runs_and_matches_the_expected_contract(self):
        self.assertEqual(self.errors(TWIN), [])
        self.assertEqual(self.run_fixture(TWIN), EXPECTED_STDOUT)
        self.assertEqual(self.run_kova("check", str(TWIN)).returncode, 0)

    def test_kov2020_permission_baseline_still_anchors_the_example(self):
        baseline = json.loads(
            (ROOT / "tests/cli/annotation-permissions/expected-baselines.json").read_text(encoding="utf-8")
        )
        audit = baseline["source_audit"]
        self.assertIn("examples/sql_demo/v1_spring_aop_replacement.kova", audit)
        record = next(item for item in baseline["records"] if item["id"] == "plain-valid-no-consumers")
        self.assertIn("metadata is not inferred as auth or rate limiting", " ".join(record["evidence"]))
        self.assertEqual(record["expected"]["check_exit"], 0)
        self.assertIsNone(record["pair_id"])

    # ---- passive controls: zero interference ----

    def test_passive_mutations_keep_execution_result(self):
        twin = TWIN.read_text(encoding="utf-8")
        baseline = self.run_fixture(TWIN)
        self.assertEqual(baseline, EXPECTED_STDOUT)
        _, _, block = self.mark(twin, "ANNOTATIONS")
        for name, old, new in PASSIVE_MUTATIONS:
            with self.subTest(mutation=name):
                self.assertEqual(block.count(old), 1, old)
                mutated = self.replace_marked(twin, "ANNOTATIONS", new)
                self.assertLessEqual(mutated.count("@auth"), twin.count("@auth"), name)
                self.assertLessEqual(mutated.count("@rate_limit"), twin.count("@rate_limit"), name)
                path = self.variant(mutated, "passive_" + name)
                self.assertEqual(self.errors(path), [], name)
                self.assertEqual(self.run_fixture(path), baseline, name)
        print(f"passive mutations kept execution identical: {len(PASSIVE_MUTATIONS)}", file=sys.stderr)

    def test_passive_mutations_keep_failure_order_and_permissions(self):
        twin = TWIN.read_text(encoding="utf-8")
        baseline = self.run_fixture(TWIN)
        self.assertTrue(baseline.startswith("admit=" + EXPECTED_ADMIT), baseline)
        for name, _, new in PASSIVE_MUTATIONS:
            with self.subTest(mutation=name):
                path = self.variant(self.replace_marked(twin, "ANNOTATIONS", new), "order_" + name)
                self.assertEqual(self.run_fixture(path), baseline, name)

    def test_passive_mutations_do_not_change_emit_llvm(self):
        twin = TWIN.read_text(encoding="utf-8")
        for opt in (0, 2):
            baseline = self.emit_ir(TWIN, opt=opt)
            for name, _, new in PASSIVE_MUTATIONS:
                with self.subTest(opt=opt, mutation=name):
                    path = self.variant(self.replace_marked(twin, "ANNOTATIONS", new), f"llvm{opt}_" + name)
                    self.assertEqual(self.emit_ir(path, opt=opt), baseline, name)

    def test_passive_mutations_add_no_auth_retry_transaction_or_proxy_dependencies(self):
        twin = TWIN.read_text(encoding="utf-8")
        baseline = self.emit_ir(TWIN)
        route = self.frame(baseline, "route_orders")
        self.assertEqual(self.called_symbols(baseline, "route_orders"), {"reject_permission", "reject_budget"})
        self.assertEqual(self.called_symbols(baseline, "create_order"), {"insert_order"})
        for name, _, new in PASSIVE_MUTATIONS:
            with self.subTest(mutation=name):
                path = self.variant(self.replace_marked(twin, "ANNOTATIONS", new), "deps_" + name)
                mutated = self.emit_ir(path)
                self.assertEqual(self.frame(mutated, "route_orders"), route, name)
                self.assertEqual(self.called_symbols(mutated, "create_order"), {"insert_order"}, name)
                inserted = "\n".join(self.frames(mutated, "insert_order"))
                self.assertNotIn("auth", inserted.lower(), name)
                self.assertNotIn("rate_limit", inserted.lower(), name)

    def test_auth_is_passive_metadata_not_a_business_consistency_gate(self):
        twin = TWIN.read_text(encoding="utf-8")
        self.assertIn("never from @auth/@rate_limit", twin)
        self.assertIn("passive", twin)
        middleware = (ROOT / "std/http/middleware/middleware.kova").read_text(encoding="utf-8")
        self.assertIn("@annotation(targets: [.fn])\npub struct auth", middleware)
        docs = (ROOT / "docs/annotations.md").read_text(encoding="utf-8")
        self.assertIn("@annotation", docs)
        self.assertNotIn("annotation-vs-business", docs)
        stripped = self.replace_marked(
            self.replace_marked(twin, "ANNOTATIONS", ""), "SQL-COLUMN-ANNOTATION", ""
        )
        path = self.variant(stripped, "no_annotations")
        _, _, block = self.mark(path.read_text(encoding="utf-8"), "ANNOTATIONS")
        self.assertEqual(block, "")
        self.assertEqual(self.errors(path), [])
        self.assertEqual(
            self.run_fixture(path),
            "admit=404/405/403/429/200/403 member=1/0/1 guest=0/0/0 reject=0/1/1 sql=tenant,note\n",
        )
        self.assertEqual(self.called_symbols(self.emit_ir(path), "create_order"), {"insert_order"})
        unsafe = self.variant(
            self.replace_explicit(twin, "struct OrderStore {", '@auth(role: "member")\nstruct OrderStore {'),
            "auth_on_struct",
        )
        codes = [item["code"] for item in self.errors(unsafe)]
        self.assertIn("E0801", codes, codes)

    # ---- positive controls: explicit code changes DO change behavior ----

    def test_positive_routing_controls_change_failure_order(self):
        twin = TWIN.read_text(encoding="utf-8")
        baseline = self.run_fixture(TWIN)
        baseline_ir = self.emit_ir(TWIN)
        for name, old, new, expected in POSITIVE_MUTATIONS:
            with self.subTest(control=name):
                path = self.variant(self.replace_explicit(twin, old, new), "positive_" + name)
                out = self.run_fixture(path)
                self.assertNotEqual(out, baseline, name)
                self.assertTrue(out.startswith(expected), (name, out))
                self.assertEqual(self.errors(path), [], name)
                mutated = self.emit_ir(path)
                self.assertNotEqual(self.frame(mutated, "route_orders"), self.frame(baseline_ir, "route_orders"), name)

    def test_positive_transaction_controls_change_counters(self):
        twin = TWIN.read_text(encoding="utf-8")
        for name, old, new, expected_member in (
            (
                "commit-and-rollback",
                "        committed: store.committed + 1,\n        rolled_back: store.rolled_back,",
                "        committed: store.committed + 1,\n        rolled_back: store.rolled_back + 1,",
                "member=1/1/1",
            ),
            (
                "rollback-only",
                "        committed: store.committed + 1,\n        rolled_back: store.rolled_back,",
                "        committed: store.committed,\n        rolled_back: store.rolled_back + 1,",
                "member=0/1/1",
            ),
        ):
            with self.subTest(control=name):
                path = self.variant(self.replace_explicit(twin, old, new), "txn_" + name)
                out = self.run_fixture(path)
                self.assertIn(expected_member, out, name)
                self.assertNotEqual(out, EXPECTED_STDOUT, name)

    def test_positive_sql_column_rename_changes_metadata(self):
        twin = TWIN.read_text(encoding="utf-8")
        renamed = self.variant(
            self.replace_marked(twin, "SQL-COLUMN-ANNOTATION", '@sql(column: "renamed_id")'),
            "sql_rename",
        )
        out = self.run_fixture(renamed)
        self.assertIn("sql=tenant,renamed_id", out)
        self.assertNotEqual(out, EXPECTED_STDOUT)
        self.assertEqual(self.errors(renamed), [])
        removed = self.variant(self.replace_marked(twin, "SQL-COLUMN-ANNOTATION", ""), "sql_removed")
        self.assertIn("sql=tenant,note", self.run_fixture(removed))
        self.assertNotEqual(self.emit_ir(removed), self.emit_ir(TWIN))

    def test_passive_custom_annotation_mutation_keeps_execution_identical(self):
        twin = TWIN.read_text(encoding="utf-8")
        for replacement in ('@audit_tag(note: "admin override")', '@audit_tag(note: "audit", severity: 3)'):
            with self.subTest(replacement=replacement):
                path = self.variant(self.replace_marked(twin, "CUSTOM-ANNOTATION", replacement), "custom_annotation")
                self.assertEqual(self.errors(path), [])
                self.assertEqual(self.run_fixture(path), EXPECTED_STDOUT)
                # A declared-but-unconsumed custom annotation is not emitted as code at all;
                # any surviving difference would be source-location text only.
                self.assertEqual(
                    self.called_symbols(self.emit_ir(path), "marker_anchor"),
                    self.called_symbols(self.emit_ir(TWIN), "marker_anchor"),
                )

    def test_safety_rules_are_not_relaxed(self):
        twin = TWIN.read_text(encoding="utf-8")
        baseline = self.emit_ir(TWIN)
        for name, old, new, kind in SAFETY_CONTROLS:
            with self.subTest(control=name):
                path = self.variant(self.replace_explicit(twin, old, new), "safety_" + name)
                if kind == "E0801":
                    self.assertIn("E0801", [item["code"] for item in self.errors(path)])
                    self.assertNotEqual(self.run_kova("run", str(path), "--opt=0").returncode, 0)
                else:
                    self.assertEqual(self.errors(path), [])
                    self.assertNotEqual(self.emit_ir(path), baseline)
                    self.assertEqual(self.run_fixture(path), EXPECTED_STDOUT)
        for token in ("bypass_auth", "annotation_vs_business", "general_annotation_gate"):
            for relative in ("compiler/kova_hir_model.kova", "compiler/kova_hir_resolve_exports.kova"):
                self.assertNotIn(token, (ROOT / relative).read_text(encoding="utf-8"), relative)

    # ---- R22 addendum ----

    def test_fixture_family_compiles_without_errors(self):
        for fixture in (
            "r22_same_name_pkg_a.kova",
            "r22_same_name_pkg_b.kova",
            "r22_same_name_consumer.kova",
            "r22_same_name_consumer_plain.kova",
            "r22_unselected_rulepack.kova",
            "r22_unselected_rulepack_plain.kova",
            "r22_no_handler.kova",
            "r22_no_handler_plain.kova",
        ):
            self.assertEqual(self.errors(FIXTURES / fixture), [], fixture)

    def test_r22_same_name_across_packages(self):
        annotated = self.run_fixture(FIXTURES / "r22_same_name_consumer.kova")
        plain = self.run_fixture(FIXTURES / "r22_same_name_consumer_plain.kova")
        self.assertEqual(annotated, plain)
        self.assertEqual(annotated, R22_STDOUT)
        source = (FIXTURES / "r22_same_name_consumer.kova").read_text(encoding="utf-8")
        self.assertIn("audit_tag as alpha_audit_tag", source)
        self.assertIn("audit_tag as beta_audit_tag", source)
        self.assertIn('@alpha_audit_tag(note: "same name, package a")', source)
        package_a = (FIXTURES / "r22_same_name_pkg_a.kova").read_text(encoding="utf-8")
        package_b = (FIXTURES / "r22_same_name_pkg_b.kova").read_text(encoding="utf-8")
        self.assertIn("pub struct audit_tag", package_a)
        self.assertIn("pub struct audit_tag", package_b)
        self.assertNotEqual(package_a, package_b)

    def test_r22_unselected_rulepack(self):
        annotated = self.run_fixture(FIXTURES / "r22_unselected_rulepack.kova")
        plain = self.run_fixture(FIXTURES / "r22_unselected_rulepack_plain.kova")
        self.assertEqual(annotated, plain)
        self.assertEqual(annotated, R22_STDOUT)
        source = (FIXTURES / "r22_unselected_rulepack.kova").read_text(encoding="utf-8")
        self.assertIn('@sql(column: "tenant_id")', source)
        self.assertIn('@json(rename: "wire_tenant")', source)
        self.assertNotIn("@derive", source)

    def test_r22_annotation_without_handler(self):
        annotated = self.run_fixture(FIXTURES / "r22_no_handler.kova")
        plain = self.run_fixture(FIXTURES / "r22_no_handler_plain.kova")
        self.assertEqual(annotated, plain)
        self.assertEqual(annotated, R22_STDOUT)
        source = (FIXTURES / "r22_no_handler.kova").read_text(encoding="utf-8")
        self.assertIn("@annotation(targets: [.fn])", source)
        self.assertIn('@audit_tag(note: "no handler installed")', source)
        self.assertNotIn("@comptime_derive", source)
        self.assertEqual(self.errors(FIXTURES / "r22_no_handler.kova"), [])

    def test_r22_three_cases_share_execution_failure_order_and_permissions(self):
        for fixture in R22_CASES:
            with self.subTest(fixture=fixture):
                stdout = self.run_fixture(FIXTURES / fixture)
                order = tuple(stdout.split(" committed=", 1)[0].split("/"))
                self.assertEqual(order, R22_ORDER)
                self.assertEqual(stdout, R22_STDOUT)
                self.assertEqual(order[2], "403")

    def test_r22_cases_add_zero_runtime_dependencies(self):
        baseline = self.run_fixture(FIXTURES / "r22_no_handler_plain.kova")
        self.assertEqual(baseline, R22_STDOUT)
        for fixture in R22_CASES:
            with self.subTest(fixture=fixture):
                self.assertEqual(self.run_fixture(FIXTURES / fixture), baseline)
                ir = self.emit_ir(FIXTURES / fixture)
                calls = {
                    match.group(1)
                    for match in re.finditer(r"@kova_fn_kova2029_r22_(\w+__\w+)\(", ir)
                }
                self.assertIn("common__exercise", calls, fixture)
                others = {call for call in calls if not call.startswith("common__")}
                self.assertTrue(others, fixture)
                self.assertTrue(all(call.endswith("__handler") for call in others), others)


if __name__ == "__main__":
    consume_compiler_arg()
    unittest.main()
