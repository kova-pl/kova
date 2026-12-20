"""Build and test keel-verify with python3 tools/kova_verify/test_cli.py path/to/kova."""

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


CONTRACT = """\
package verify_smoke

@pure
@no_suspend
fn in_range(x: i64) -> bool { return x >= 0 && x < 100 }

@requires(in_range(x))
@ensures(result > old(x))
pub fn increment(x: i64) -> i64 {
    let mut cursor = 0
    @loop_invariant(cursor >= 0 && cursor <= x)
    while cursor < x { cursor += 1 }
    return BODY
}
"""


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class VerifierCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.z3 = os.environ.get("Z3_BIN") or shutil.which("z3")
        if cls.z3 is None:
            raise RuntimeError("Set Z3_BIN or put z3 on PATH")
        directory = tempfile.TemporaryDirectory(prefix="keel-verify-test-")
        cls.addClassCleanup(directory.cleanup)
        cls.scratch = Path(directory.name)
        cls.verifier = cls.scratch / "keel-verify"
        subprocess.run(
            [COMPILER, "build", "tools/kova_verify/main.kova", "-o", cls.verifier],
            cwd=ROOT, check=True, timeout=180,
        )

    def identity_receipt(self, *, two_goals=False):
        analysis = self.scratch / "identity.json"
        receipt = self.scratch / "identity-receipt.json"
        document = {"schema": "keel.analysis.v1", "has_todo": False, "functions": [{
            "qualified_name": "fixture_identity", "return_type_ref": "i64",
            "params": [{"name": "x", "type_ref": "i64"}],
            "annotations": [{"name": "ensures", "arguments": [{"source": '"result == x"'}]}],
            "kir_body": [["FN", "fixture_identity", "i64", "x:i64"], ["RET", ["var", "x"]]],
        }]}
        if two_goals:
            document["functions"][0]["annotations"].append(
                {"name": "ensures", "arguments": [{"source": '"result >= x"'}]})
        analysis.write_text(json.dumps(document))
        subprocess.run([self.verifier, "verify", f"--analysis-json={analysis}", f"--emit-receipt={receipt}"],
                       env={**os.environ, "Z3_BIN": self.z3}, check=True, timeout=60)
        subprocess.run([self.verifier, "verify-receipt", receipt, analysis], check=True, timeout=10)
        return analysis, receipt

    def test_agent_output(self):
        analysis, _ = self.identity_receipt()
        for flag, status in [("", 0), ("--filter=no_match", 1), ("--invalid", 2)]:
            with self.subTest(flag=flag):
                args = [self.verifier, "verify", f"--analysis-json={analysis}", "--format=agent"]
                result = subprocess.run(args + ([flag] if flag else []), capture_output=True,
                                        env={**os.environ, "Z3_BIN": self.z3}, timeout=60)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertFalse(result.stderr)
                self.assertLessEqual(len(result.stdout), 1024)
                *rows, summary = map(json.loads, result.stdout.splitlines())
                self.assertEqual(summary["schema"], "kova.agent/1")
                self.assertEqual(summary["success"], status == 0)
                self.assertEqual(summary["clean"], status == 0)
                self.assertTrue(summary["complete"])
                self.assertEqual(summary["warning_count"], 0)
                self.assertEqual(summary["total_errors"], int(status != 0))
                self.assertEqual(len(rows), summary["total_errors"])
                for row in rows:
                    self.assertTrue(row["code"] and row["loc"] and row["msg"])

    def test_discharge_set_is_exact_and_order_independent(self):
        analysis, receipt = self.identity_receipt(two_goals=True)
        original = json.loads(receipt.read_text())
        report, = original["functions"]
        first, second = report["discharges"]
        self.assertNotEqual(first["vc_id"], second["vc_id"])
        for rows, status in (([second, first], 0), ([first, first], 1), ([second], 1),
                             ([first, dict(second, verdict="UNKNOWN")], 1)):
            with self.subTest(rows=rows):
                report["discharges"] = rows
                receipt.write_text(json.dumps(original))
                result = subprocess.run([self.verifier, "verify-receipt", receipt, analysis], timeout=10)
                self.assertEqual(result.returncode, status)

    def test_rejects_incomplete_or_invalid_discharges(self):
        analysis, receipt = self.identity_receipt()
        original = json.loads(receipt.read_text())
        report, = original["functions"]
        discharge, = report["discharges"]
        self.assertTrue(discharge["vc_id"])
        self.assertEqual(discharge["verdict"], "PROVED")

        def reject(changed):
            receipt.write_text(json.dumps(changed))
            result = subprocess.run([self.verifier, "verify-receipt", receipt, analysis], timeout=10)
            self.assertEqual(result.returncode, 1, changed)

        reject(dict(original, functions=[]))
        reject(dict(original, functions=[report, report]))
        for rows in ([], [discharge, discharge], [{}], [{"verdict": "PROVED"}],
                     [dict(discharge, vc_id="other")], [{"vc_id": discharge["vc_id"]}]):
            reject(dict(original, functions=[dict(report, discharges=rows)]))
        for verdict in ("UNKNOWN", "SKIPPED", "FAILED", None):
            reject(dict(original, functions=[dict(report, verdict=verdict)]))
            reject(dict(original, functions=[dict(report, discharges=[dict(discharge, verdict=verdict)])]))
        for field in ("discharges", "verdict", "total_vcs", "discharged_vcs"):
            changed = copy.deepcopy(original)
            del changed["functions"][0][field]
            reject(changed)
        reject(dict(original, summary=dict(original["summary"], discharged_vcs=2)))

        # Keep all identity metadata and counts but change the actual goal.
        document = json.loads(analysis.read_text())
        document["functions"][0]["annotations"][0]["arguments"][0]["source"] = '"result != x"'
        analysis.write_text(json.dumps(document))
        reject(original)

    def test_requires_boolean_todo_evidence(self):
        analysis, receipt = self.identity_receipt()
        document = json.loads(analysis.read_text())
        for value in (None, 0, "false", [], {}, True, "missing"):
            with self.subTest(value=value):
                document["has_todo"] = value
                if value == "missing":
                    del document["has_todo"]
                analysis.write_text(json.dumps(document))
                for args in (["verify", f"--analysis-json={analysis}"], ["verify-receipt", receipt, analysis]):
                    result = subprocess.run([self.verifier, *args], timeout=10)
                    self.assertEqual(result.returncode, 1)

    def test_escaped_evidence_fields(self):
        analysis, receipt = self.identity_receipt()
        source = analysis.read_text()
        for spelling, status in ((r'"has_\u0074odo": false', 0),
                                 (r'"has_todo": false, "has_\u0074odo": true', 1),
                                 (r'"\has_todo": false', 1)):
            analysis.write_text(source.replace('"has_todo": false', spelling))
            for args in (["verify", f"--analysis-json={analysis}"], ["verify-receipt", receipt, analysis]):
                result = subprocess.run([self.verifier, *args], env={**os.environ, "Z3_BIN": self.z3}, timeout=60)
                self.assertEqual(result.returncode, status)
        analysis.write_text(source)
        receipt.write_text(receipt.read_text().replace('"PROVED"', r'"\PROVED"'))
        result = subprocess.run([self.verifier, "verify-receipt", receipt, analysis], timeout=10)
        self.assertEqual(result.returncode, 1)

    def test_kernel_check_is_unsupported(self):
        for args in (["--kernel-check"], ["verify", "--solver-proof", "--kernel-check"],
                     ["verify-receipt", "receipt", "analysis", "--kernel-check"]):
            result = subprocess.run([self.verifier, *args], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertIn("--kernel-check is not yet implemented; use --solver-proof", result.stderr)

    def verify(self, source_text, *, status, verdict, function, directory="."):
        source = self.scratch / directory / "source.kova"
        source.parent.mkdir(exist_ok=True)
        receipt = self.scratch / "receipt.json"
        receipt.unlink(missing_ok=True)
        source.write_text(source_text, encoding="utf-8")
        result = subprocess.run(
            [self.verifier, "verify", source, f"--filter=.{function}", f"--emit-receipt={receipt}"],
            env={**os.environ, "KOVA_BIN": str(COMPILER), "Z3_BIN": self.z3, "TMPDIR": str(self.scratch)},
            capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        self.assertTrue(receipt.is_file(), result.stdout + result.stderr)
        report, = json.loads(receipt.read_text(encoding="utf-8"))["functions"]
        self.assertTrue(report["qualified_name"].endswith(f".{function}"), report)
        self.assertEqual(report["verdict"], verdict, report)
        self.assertGreater(report["total_vcs"], 0, report)
        return report

    def assert_input_error(self, args, expected):
        for mode in ("", "--format=agent", "--format=json"):
            with self.subTest(args=args, mode=mode):
                result = subprocess.run([self.verifier, "verify", *args, *([mode] if mode else [])],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 2, result)
                if not mode:
                    self.assertEqual(result.stdout, "")
                    self.assertIn(expected, result.stderr)
                elif mode == "--format=agent":
                    row, summary = map(json.loads, result.stdout.splitlines())
                    self.assertIn(expected, row["msg"])
                    self.assertEqual(summary["total_errors"], 1)
                    self.assertFalse(summary["clean"])
                else:
                    row, = json.loads(result.stdout)["diagnostics"]
                    self.assertIn(expected, row["message"])

    def test_analysis_input_errors(self):
        first = "--analysis-json=first.json"
        empty = "--analysis-json="
        for args, expected in [
            ([first, "--analysis-json=second.json"], "duplicate"),
            ([empty], "non-empty"),
            ([empty, "a.kova"], "non-empty"),
            (["a.kova", first, first], "duplicate"),
            ([first, "a.kova"], "requires exactly one"),
            (["a.kova", first], "requires exactly one"),
        ]:
            self.assert_input_error(args, expected)

    def test_source_extension_and_help(self):
        for source in ("input.txt", "foo.keel"):
            self.assert_input_error([source], ".kova file")
        for args in (["--help"], ["verify", "--help"]):
            result = subprocess.run([self.verifier, *args], check=True, capture_output=True,
                                    text=True, timeout=10)
            self.assertIn("Only .kova files", result.stdout)
            self.assertNotIn(".keel", result.stdout)

    def test_usage_errors_go_to_stderr(self):
        for args, expected in [
            (["verify"], "requires exactly one"),
            (["verify", "a.kova", "b.kova"], "requires exactly one"),
            (["verify", "a.kova", "--analysis-json=missing.json"], "requires exactly one"),
            (["--typo"], "unknown option"),
            (["verify", "source.kova", "--typo"], "unknown option"),
            (["verify", "--analysis-json=missing.json", "--typo"], "unknown option"),
        ]:
            with self.subTest(args=args):
                result = subprocess.run([self.verifier, *args], capture_output=True, text=True, timeout=90)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertIn("error:", result.stderr)
                self.assertIn(expected, result.stderr)
                if "--typo" in args:
                    self.assertIn("--typo", result.stderr)

    def test_moving_body_does_not_prove_refinement(self):
        for directory, tier in (("contracts", "ModelProven"), ("src", "BodyContractProven")):
            with self.subTest(directory=directory):
                report = self.verify(CONTRACT.replace("BODY", "cursor + 1"), status=0,
                                     verdict="PROVED", function="increment", directory=directory)
                self.assertEqual(report["evidence_tier"], tier)

    def test_incomplete_helper_prevents_proof(self):
        self.assert_incomplete('fn helper() -> i64 { std.todo("pending") }', "helper()")

    def test_unused_generic_prevents_proof(self):
        self.assert_incomplete('fn unused[T](x: T) -> T { std.todo("unused") }', "1")

    def assert_incomplete(self, helper, body):
        source = self.scratch / "incomplete.kova"
        source.write_text(f"""package verify_smoke
{helper}
@ensures(result == 1)
pub fn target() -> i64 {{ return {body} }}
""")
        result = subprocess.run(
            [self.verifier, "verify", source, "--filter=.target"],
            env={**os.environ, "KOVA_BIN": str(COMPILER), "TMPDIR": str(self.scratch)},
            capture_output=True, text=True, timeout=90,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("E0242", result.stdout + result.stderr)
        self.assertIn("std.todo", result.stdout + result.stderr)

    def test_typed_loop_contract(self):
        for body, status, verdict in (("cursor + 1", 0, "PROVED"), ("cursor", 1, "REFUTED")):
            with self.subTest(body=body):
                report = self.verify(CONTRACT.replace("BODY", body), status=status,
                                     verdict=verdict, function="increment")
                self.assertEqual(report["pre"], ["in_range(x)"])
                self.assertEqual(report["post"], ["result > old(x)"])
                if verdict == "PROVED":
                    self.assertEqual(report["discharged_vcs"], report["total_vcs"])
                else:
                    self.assertTrue(report["counterexample_model"])

    def test_while_with_unmodeled_loop_jumps_fails_verification(self):
        for jump, update in (("break", ""), ("continue", "    n += 1\n")):
            with self.subTest(jump=jump):
                report = self.verify(f"""\
package verify_smoke

@ensures(result == 2)
pub fn target() -> i64 {{
    let mut n = 0
    @loop_invariant(n >= 0 && n <= 2)
    while n < 2 {{
        n += 1
        if n == 1 {{ {jump} }}
{update}    }}
    return n
}}
""", status=1, verdict="CONTRACT_COMPILE_ERROR", function="target")
                self.assertIn(jump.upper(), report["failure_detail"])

    def test_two_iteration_for_fails_verification(self):
        report = self.verify("""\
package verify_smoke

@ensures(result == 1)
pub fn target() -> i64 {
    let mut n = 0
    @loop_invariant(n >= 0 && n <= 2)
    for i in 0..2 { n += 1 }
    return n
}
""", status=1, verdict="CONTRACT_COMPILE_ERROR", function="target")
        self.assertIn("FOR", report["failure_detail"])

    def test_callee_requires_checked_when_inlined_and_summarized(self):
        for body in ("return 7", "let mut n = 6\n    while n < 7 { n += 1 }\n    return n"):
            for argument, status, verdict in ((1, 0, "PROVED"), (0, 1, "REFUTED")):
                with self.subTest(body=body, argument=argument):
                    report = self.verify(f"""\
package verify_smoke

@requires(x > 0)
@ensures(result == 7)
fn callee(x: i64) -> i64 {{
    {body}
}}

@ensures(result == 7)
pub fn target() -> i64 {{ return callee({argument}) }}
""", status=status, verdict=verdict, function="target")
                    if status:
                        self.assertIn("call_precondition", report["failure_detail"])

    def test_callee_contract_translation_errors_fail_verification(self):
        for clause, body in (
            ("requires", "return 7"),
            ("requires", "while false {}\n    return 7"),
            ("ensures", "while false {}\n    return 7"),
        ):
            with self.subTest(clause=clause, body=body):
                report = self.verify(f"""\
package verify_smoke

@pure
@no_suspend
fn unsupported(x: i64) -> bool {{
    if x == 0 {{ return false }}
    return true
}}

@{clause}(unsupported(x))
@ensures(result == 7)
fn callee(x: i64) -> i64 {{
    {body}
}}

@ensures(result == 7)
pub fn target() -> i64 {{ return callee(0) }}
""", status=1, verdict="CONTRACT_COMPILE_ERROR", function="target")
                self.assertIn(f"@{clause}", report["failure_detail"])
                self.assertIn("unsupported typed contract", report["failure_detail"])

    def test_aspect_wrapper_proves_identity_through_typed_inner(self):
        self.verify("""\
package verify_smoke

fn hook() {}

@pure
comptime fn aspect_factory() -> ComptimeClosure {
    return static_closure(hook)
}

@aspect(aspect_factory())
@ensures(result == x)
pub fn target(x: i64) -> i64 { return x }
""", status=0, verdict="PROVED", function="target")


if __name__ == "__main__":
    if len(sys.argv) == 2 and not sys.argv[1].startswith("-"):
        COMPILER = Path(sys.argv.pop()).resolve()
    unittest.main()
