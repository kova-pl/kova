"""RFC 0053 comparison only. Native verify has no Agent or reachability reporter."""

import json
from pathlib import Path
import tempfile
import unittest

from tests.cli import test_kova_verify_honesty as honesty
from tools.fv_verify.e1_four_way_parity import build_e1_corpus, eval_reference_oracle


def classify(report):
    """Keep the aggregate raw status even when individual goals succeeded."""
    raw = report["status"]
    counts = report["summary"]
    if raw == "no_goals":
        return "zero-target"
    if raw == "timeout":
        return "timeout"
    if report.get("premises_consistent") is False:
        return "contradictory-premises"
    if report.get("reachable") is False:
        return "unreachable"
    if raw == "vacuous" or report.get("empty_domain"):
        return "vacuous"
    if raw == "premised" and (counts["trusted_premise_count"] or counts["builtin_assume_count"]):
        return "conditional"
    return raw


def fixture_views(report):
    # These projections do not claim backend support for the extra fields.
    fields = dict(status=report["status"], evidence=classify(report), scope="fixture")
    yield json.loads(json.dumps(fields))
    line = " ".join(f"{key}={value}" for key, value in fields.items())
    yield dict(token.split("=", 1) for token in line.split())
    agent = json.dumps({"schema": "kova.agent/1", "verification": fields}) + "\n"
    yield json.loads(agent)["verification"]


class Evidence(unittest.TestCase):
    def check_views(self, report, raw, evidence):
        for view in fixture_views(report):
            self.assertEqual(view, dict(status=raw, evidence=evidence, scope="fixture"))

    def test_fixture_only_reachability_and_solver_outcomes(self):
        # Independent annotations. Failure to reach a goal need not mean
        # the premises themselves are inconsistent.
        unknown = dict(status="unknown", summary={"goals_unknown": 1})
        self.check_views(unknown, "unknown", "unknown")
        self.check_views(dict(unknown, premises_consistent=False, reachable=False),
                         "unknown", "contradictory-premises")
        self.check_views(dict(unknown, premises_consistent=True, reachable=False),
                         "unknown", "unreachable")
        self.check_views(dict(status="timeout", summary={"goals_timeout": 1}),
                         "timeout", "timeout")
        self.check_views(dict(status="premised", summary={"trusted_premise_count": 0,
                                                          "builtin_assume_count": 1}),
                         "premised", "conditional")

    def test_empty_range_is_true_without_evidence_for_the_body(self):
        case = next(c for c in build_e1_corpus() if c.case_id == "logic_forall_range_empty_vacuous")
        oracle = eval_reference_oracle(case)
        self.assertEqual((oracle.status, oracle.value), ("ok", True))
        self.check_views(dict(status=oracle.status, empty_domain=True, summary={"goals_total": 0}),
                         "ok", "vacuous")
        self.check_views(dict(status="vacuous", summary={"goals_total": 0}),
                         "vacuous", "vacuous")

    def verify_views(self, args, raw, evidence, exit_code=0):
        # Reuse KOV-1817's runner, inputs and receipt integrity fields.
        runner = honesty.TestKovaVerifyHonesty()
        runner.setUpClass()
        result = runner.run_kova(["verify", "--json", *args])
        self.assertEqual(result.returncode, exit_code, result.stderr)
        doc = json.loads(result.stdout)
        self.assertEqual(doc["schema"], "kova.verify.v1")
        self.assertEqual(doc["receipt_digest"], honesty.compute_receipt_digest(doc))
        self.assertEqual((doc["status"], doc["verdict"]), (raw, raw.upper()))
        human = runner.run_kova(["verify", *args])
        self.assertEqual(human.returncode, doc["exit_code"], human.stderr)
        self.assertIn("kova verify: " + raw.upper(), human.stdout)
        self.assertNotIn("kova verify: PROVED", human.stdout)
        self.check_views(doc, raw, evidence)
        return doc

    def test_zero_target(self):
        doc = self.verify_views(["--emit-only", "--filter", "no_such_target_*",
                                 "tests/verify/proved_kernels.kova"], "no_goals", "zero-target")
        self.assertEqual(doc["summary"]["goals_total"], 0)
        self.assertEqual(doc["results"], [])

    def test_unknown_with_existing_backend(self):
        solver = honesty.find_z3_bin()
        if not solver:
            self.skipTest("z3 unavailable")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "unsupported.kova"
            path.write_text("package unsupported\n"
                            "@ensures(res => res > builtin.size_of[i64]())\n"
                            "pub fn unsupported_goal() -> i64 { return 16 }\n", encoding="utf-8")
            doc = self.verify_views(["--solver", solver, str(path)], "unknown", "unknown", 10)
            self.assertEqual(doc["summary"]["goals_unsupported"], 1)

    def test_conditional_with_existing_backend(self):
        solver = honesty.find_z3_bin()
        if not solver:
            self.skipTest("z3 unavailable")
        doc = self.verify_views(["--solver", solver, "--fn", "player_slot_addr_mode_b",
                                 "tests/verify/v2_unsafe_managers.kova"], "premised", "conditional")
        self.assertGreater(doc["summary"]["trusted_premise_count"], 0)
        self.assertGreater(doc["summary"]["goals_proved"], 0)


if __name__ == "__main__":
    unittest.main()
