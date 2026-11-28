import copy
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest

from scripts.obs_hunt.kir_vc import (
    compare_analysis, integer, invoke_compiler, lower_analysis, read_capture, render_mlw, var,
)


FIXTURES = Path(__file__).resolve().parent / "fixtures"
SOURCE = FIXTURES / "rfc12_contracts.keel"
CAPTURE = FIXTURES / "rfc12_analysis.json"
KEELC = os.environ.get("KEELC", "/Users/jihuayu/code/keel/build/keelc")
Z3 = os.environ.get("RFC12_Z3", "/opt/homebrew/bin/z3")
SMT_OPS = {
    "and": "and", "or": "or", "implies": "=>", "eq": "=", "lt": "<", "le": "<=",
    "add": "+", "sub": "-", "not": "not", "ite": "ite", "mul_const": "*",
}


def smt(term, names):
    op, *args = term
    if op == "v":
        return names[args[0]]
    if op == "bool":
        return str(args[0]).lower()
    if op == "int":
        value, = args
        return f"(- {value[1:]})" if value.startswith("-") else value
    return f"({SMT_OPS[op]} {' '.join(smt(arg, names) for arg in args)})"


def solve(vc, constraints=()):
    """Independent acceptance check of feasibility and A ∧ ¬G via the Z3 CLI."""
    names = {name: f"x{i}" for i, name in enumerate(vc["symbols"])}
    prelude = [
        "(set-option :print-success false)", "(set-option :produce-models true)",
        "(set-option :produce-unsat-cores true)", "(set-logic QF_LIA)",
    ]
    prelude.extend(f"(declare-const {names[name]} {sort})" for name, sort in vc["symbols"].items())
    for i, premise in enumerate([*(p["expr"] for p in vc["premises"]), *constraints]):
        prelude.append(f"(assert (! {smt(premise, names)} :named p{i}))")

    def run(lines):
        query = "\n".join([*lines, ""])
        result = subprocess.run([Z3, "-smt2", "-in"], input=query,
                                text=True, capture_output=True, timeout=15)
        if result.returncode or result.stderr or "(error" in result.stdout:
            raise AssertionError((query, result))
        output = result.stdout.strip().splitlines()
        if not output or output[0] not in ("sat", "unsat", "unknown"):
            raise AssertionError((query, result))
        return query, output

    feasibility, feasible = run([*prelude, "(check-sat)"])
    evidence = {"feasibility_query": feasibility, "feasibility": feasible}
    if feasible == ["sat"]:
        negated = f"(assert (! (not {smt(vc['goal'], names)}) :named negated_goal))"
        commands = [*prelude, negated, "(check-sat)"]
        query, response = run(commands)
        status = {"unsat": "proved", "sat": "countermodel", "unknown": "unknown"}[response[0]]
        if status == "countermodel" and names:
            query, response = run([*commands, f"(get-value ({' '.join(names.values())}))"])
            inverse = {value: key for key, value in names.items()}
            values = re.findall(r"\((x\d+) (\(- \d+\)|\d+|true|false)\)", "\n".join(response[1:]))
            if set(name for name, _ in values) != set(inverse):
                raise AssertionError((query, response))
            evidence["model"] = {
                inverse[name]: {"true": True, "false": False}[value] if value in ("true", "false")
                else int(value) if value.isdecimal() else -int(value[3:-1])
                for name, value in values
            }
        evidence.update(query=query, transcript=response)
    else:
        status = "infeasible" if feasible == ["unsat"] else "unknown"
    return {"version": 1, "vc_id": vc["id"], "scope": vc["scope"], "status": status,
            "reason": "", "evidence": evidence}


def equal(name, value):
    return ["eq", var(name), integer(value)]


class KirVCTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.live = invoke_compiler(SOURCE)
        cls.captured = read_capture(CAPTURE)
        cls.live_output = lower_analysis(cls.live, SOURCE)
        cls.captured_output = lower_analysis(cls.captured, SOURCE)

    def vc(self, output, function, kind):
        matches = [vc for vc in output.vcs
                   if f".{function}:" in vc["id"] and f":{kind}" in vc["id"]]
        self.assertEqual(len(matches), 1, [vc["id"] for vc in matches])
        return matches[0]

    def verdict(self, vc, status, *constraints):
        verdict = solve(vc, constraints)
        self.assertEqual((verdict["scope"], verdict["status"]), ("program", status), verdict)
        return verdict["evidence"].get("model")

    def test_live_compiler_build_matches_checked_capture(self):
        compare_analysis(self.live, self.captured)
        self.assertEqual(self.live_output, self.captured_output)
        self.assertEqual(self.live_output.diagnostics, [])
        with TemporaryDirectory() as directory:
            temp = Path(directory)
            analysis = temp / "analysis.json"
            kir = temp / "fixture.kir"
            subprocess.run(
                [KEELC, "build", str(SOURCE), f"--emit-analysis={analysis}",
                 f"--emit-kir={kir}", "-o", str(temp / "fixture")],
                check=True, capture_output=True, text=True, timeout=60,
            )
            compare_analysis(read_capture(analysis), self.captured)
            self.assertTrue(kir.read_text().startswith("KIR 2\n"))
            self.assertIn("(SLICE_RANGE (var data) (var lo) (var hi))", kir.read_text())

    def test_bounds_controls_from_live_and_capture(self):
        for evidence, output in [("live", self.live_output), ("capture", self.captured_output)]:
            with self.subTest(evidence=evidence):
                self.verdict(self.vc(output, "index_guarded", "index.bounds"), "proved")
                weak = self.vc(output, "index_weak", "index.bounds")
                model = self.verdict(weak, "countermodel")
                self.assertEqual(model["i"], model["data_len"])
                model = self.verdict(weak, "countermodel", equal("data_len", 0))
                self.assertEqual(model["i"], 0)
                signed = self.vc(output, "index_signed", "index.bounds")
                model = self.verdict(signed, "countermodel", equal("i", -1))
                self.assertLess(model["i"], 0)
                guarded = self.vc(output, "slice_guarded", "slice.bounds")
                self.verdict(guarded, "proved")
                self.verdict(guarded, "proved", equal("lo", 0), equal("hi", 0), equal("data_len", 0))
                self.verdict(guarded, "proved", equal("lo", 4), equal("hi", 4), equal("data_len", 4))
                self.verdict(self.vc(output, "slice_weak", "slice.bounds"), "countermodel")

    def test_vcv1_and_why3_bounds(self):
        guarded, weak, sub = [
            self.vc(self.live_output, function, family) for function, family in
            [("index_guarded", "index.bounds"), ("index_weak", "index.bounds"),
             ("slice_guarded", "slice.bounds")]
        ]
        for vc, spelling in [(guarded, b"data[i]"), (weak, b"data[i]"), (sub, b"data[lo..hi]")]:
            self.assertEqual(vc["version"], 1)
            self.assertEqual(vc["scope"], "program")
            self.assertEqual(vc["profile"], "QF_LIA")
            self.assertIsNone(vc["bound"])
            self.assertEqual({p["basis"] for p in vc["premises"]}, {"path", "semantics"})
            span = vc["origin"]["source"]
            self.assertEqual(SOURCE.read_bytes()[span["offset"]:span["end_offset"]], spelling)
        mlw = render_mlw([guarded, weak, sub])
        self.assertIn("use keel_prelude.Rfc12Bounds", mlw)
        self.assertEqual(mlw.count("Rfc12Bounds.in_bounds "), 2)
        self.assertEqual(mlw.count("Rfc12Bounds.in_slice "), 1)
        self.assertIn("(v1 < v0)", mlw)
        self.assertIn("(v1 <= v0)", mlw)

    def test_checked_and_wrapping_arithmetic(self):
        for output in (self.live_output, self.captured_output):
            for op, limit in [("add", 255), ("sub", -128)]:
                with self.subTest(op=op, evidence="live" if output is self.live_output else "capture"):
                    kind = f"arithmetic.checked_{op}"
                    self.verdict(self.vc(output, f"{op}_guarded", kind), "proved")
                    model = self.verdict(self.vc(output, f"{op}_weak", kind), "countermodel")
                    self.assertEqual((model["a"], model["b"]), (limit, 1))

            for function, lhs, expected in [("wrap_add", 127, -128), ("wrap_sub", 0, 255)]:
                op = function.removeprefix("wrap_")
                vc = self.vc(output, function, f"arithmetic.wrapping_{op}")
                self.verdict(vc, "proved")
                result, = [name for name in vc["symbols"] if name.startswith("wrap_")]
                self.verdict(vc, "proved", equal("a", lhs), equal("b", 1), equal(result, expected))
                self.verdict(vc, "infeasible", equal("a", lhs), equal("b", 1),
                             ["not", equal(result, expected)])

    def test_missing_arithmetic_width_and_mode(self):
        for field in ("type_ref", "mode"):
            with self.subTest(field=field):
                changed = copy.deepcopy(self.captured)
                function = next(f for f in changed["functions"] if f["name"] == "wrap_add")
                if field == "type_ref":
                    function["params"][0].pop("type_ref")
                else:
                    function["kir_body"][1][1][1] = ""
                output = lower_analysis(changed, SOURCE)
                issue, = [d for d in output.diagnostics if ".wrap_add:" in d["vc_id"]]
                self.assertEqual(issue["status"], "unsupported")
                self.assertTrue(issue["evidence"]["obligation"].startswith("arithmetic."))
                self.assertIn({"type_ref": "width_and_signedness", "mode": "overflow_mode"}[field],
                              issue["evidence"]["missing_field"])
                self.assertFalse(any(".wrap_add:" in vc["id"] for vc in output.vcs))

    def test_variants_use_discriminants_independently_of_payload(self):
        controls = [
            ("option_guarded", "value_some", "value_payload", b"Some(payload)"),
            ("result_guarded", "value_ok", "value_payload", b"Ok(payload)"),
            ("unpack_union", None, "value_error_0_0_payload", b".Alpha(code)"),
        ]
        for output in (self.live_output, self.captured_output):
            for function, tag, payload, spelling in controls:
                with self.subTest(function=function, evidence="live" if output is self.live_output else "capture"):
                    vc = self.vc(output, function, "variant.payload")
                    span = vc["origin"]["source"]
                    self.assertEqual(SOURCE.read_bytes()[span["offset"]:span["end_offset"]], spelling)
                    constraints = [equal(payload, 0)]
                    if function == "unpack_union":
                        constraints.append(["not", var("value_ok")])
                    self.verdict(vc, "proved", *constraints)
                    # Drop only the matching projection's dominating guard.
                    weak = {**vc, "premises": vc["premises"][:-1]}
                    self.assertEqual(vc["premises"][-1]["basis"], "path")
                    model = self.verdict(weak, "countermodel", *constraints)
                    self.assertEqual(model[payload], 0)
                    if tag:
                        self.assertIs(model[tag], False)
                    else:
                        self.assertEqual(model["value_error_member"], 1)
            self.verdict(self.vc(output, "option_zero", "variant.payload"), "proved")

    def test_null_checks_and_error_propagation(self):
        for output in (self.live_output, self.captured_output):
            self.verdict(self.vc(output, "nonnull_guarded", "null.dereference"), "proved")
            model = self.verdict(self.vc(output, "nonnull_weak", "null.dereference"), "countermodel")
            self.assertEqual(model["address"], 0)
            for function, spelling in [("propagate", b"value?"), ("propagate_union", b"try value")]:
                failed = self.vc(output, function, "variant.propagation")
                span = failed["origin"]["source"]
                self.assertEqual(SOURCE.read_bytes()[span["offset"]:span["end_offset"]], spelling)
                self.verdict(failed, "proved", ["not", var("value_ok")])
                self.verdict(failed, "infeasible", var("value_ok"))
                succeeded = self.vc(output, function, "variant.try_payload")
                self.verdict(succeeded, "proved", equal("value_payload", 0))
                self.verdict(succeeded, "infeasible", ["not", var("value_ok")])

    def test_missing_variant_discriminants(self):
        changed = copy.deepcopy(self.captured)
        function = next(f for f in changed["functions"] if f["name"] == "option_guarded")
        guard = function["kir_body"][2][1]
        guard[3][1] = None
        changed["enums"][0]["variants"][0].pop("tag")
        output = lower_analysis(changed, SOURCE)
        for function, missing in [("option_guarded", "kir.match_expr.arm.discriminant"),
                                  ("unpack_union", "analysis.enums.variants.tag")]:
            issue, = [d for d in output.diagnostics if f".{function}:" in d["vc_id"]]
            self.assertEqual(issue["status"], "unsupported")
            self.assertEqual(issue["evidence"]["obligation"], "variant.payload")
            self.assertEqual(issue["evidence"]["missing_field"], missing)
            self.assertFalse(any(f".{function}:" in vc["id"] for vc in output.vcs))

    def test_version_digest_and_missing_endpoint(self):
        changed = copy.deepcopy(self.captured)
        changed["schema"] = "keel.analysis.v2"
        with self.assertRaisesRegex(ValueError, "schema"):
            lower_analysis(changed, SOURCE)
        with TemporaryDirectory() as directory:
            source = Path(directory) / SOURCE.name
            source.write_bytes(SOURCE.read_bytes() + b"\n")
            with self.assertRaisesRegex(ValueError, "source bytes"):
                lower_analysis(self.captured, source)
        changed = copy.deepcopy(self.captured)
        function = next(f for f in changed["functions"] if f["name"] == "index_guarded")
        function["params"][0].pop("type_ref")
        output = lower_analysis(changed, SOURCE)
        matching = [issue for issue in output.diagnostics if ".index_guarded:" in issue["vc_id"]]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["status"], "unsupported")
        self.assertEqual(matching[0]["evidence"]["missing_field"], "kir.slice.length")
