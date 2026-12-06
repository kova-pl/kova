import json
import unittest
from pathlib import Path

from research.trv_formal_verif.r1_semantics.semantics import (
    ExitKind,
    I64_CHECKED_TRAP,
    I64_WRAPPING,
    SpecStrength,
    U64_CHECKED_ERROR,
    Verdict,
    build_frozen_theorems,
    check_domain_feasibility,
    check_exit_coverage,
    check_spec_weakening,
    eval_machine_add,
    eval_short_circuit_and,
)


class TestTrvR1Semantics(unittest.TestCase):
    def test_machine_int_distinct_from_math_int(self) -> None:
        # Negative case 1: wrong numeric semantics (i64 max + 1 must NOT silently return MathInt 2^63)
        i64_max = (1 << 63) - 1
        trap_res = eval_machine_add(I64_CHECKED_TRAP, i64_max, 1)
        self.assertEqual(trap_res.exit_kind, ExitKind.TRAP)

        wrap_res = eval_machine_add(I64_WRAPPING, i64_max, 1)
        self.assertEqual(wrap_res.exit_kind, ExitKind.RETURN)
        self.assertEqual(wrap_res.value, -(1 << 63))

        u64_max = (1 << 64) - 1
        err_res = eval_machine_add(U64_CHECKED_ERROR, u64_max, 1)
        self.assertEqual(err_res.exit_kind, ExitKind.ERROR)

    def test_short_circuit_suppresses_rhs_trap(self) -> None:
        called = {"rhs": False}

        def lhs():
            return eval_machine_add(I64_CHECKED_TRAP, 0, 0).__class__(ExitKind.RETURN, False)

        def rhs():
            called["rhs"] = True
            return eval_machine_add(I64_CHECKED_TRAP, (1 << 63) - 1, 1)

        res = eval_short_circuit_and(lhs, rhs)
        self.assertEqual(res.exit_kind, ExitKind.RETURN)
        self.assertFalse(res.value)
        self.assertFalse(called["rhs"])

    def test_vacuous_precondition_detected_as_infeasible(self) -> None:
        # Negative case 2: empty input domain (x > 5 && x < 3)
        samples = [{"x": i} for i in range(-10, 11)]
        verdict = check_domain_feasibility(samples, lambda s: s["x"] > 5 and s["x"] < 3)
        self.assertEqual(verdict, Verdict.INFEASIBLE)

    def test_omitted_exit_rejected(self) -> None:
        # Negative case 3: omitting ERROR/TRAP exit on hir_cfg_unwind
        theorems = {t.theorem_id: t for t in build_frozen_theorems()}
        unwind = theorems["THM-CFG-UNWIND-TRACE"]
        ok, missing = check_exit_coverage(unwind, {ExitKind.RETURN})
        self.assertFalse(ok)
        self.assertIn("error", missing)
        self.assertIn("trap", missing)

    def test_spec_weakening_rejected(self) -> None:
        # Negative case 4: weakening biconditional to conservative safety
        theorems = {t.theorem_id: t for t in build_frozen_theorems()}
        ref_thm = theorems["THM-REF-SUBTYPE-EXACT"]
        ok, reason = check_spec_weakening(ref_thm, SpecStrength.CONSERVATIVE_SAFETY, ref_thm.statement)
        self.assertFalse(ok)
        self.assertEqual(reason, "spec_weakened_from_exact_biconditional_to_conservative")

        ok2, reason2 = check_spec_weakening(ref_thm, SpecStrength.EXACT_BICONDITIONAL, "true")
        self.assertFalse(ok2)
        self.assertEqual(reason2, "frozen_theorem_statement_modified")

    def test_frozen_theorems_json_matches_digests(self) -> None:
        path = Path(__file__).resolve().parents[1] / "research/trv_formal_verif/r1_semantics/frozen_theorems.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], "trv.frozen_theorems.v1")
        self.assertEqual(len(data["theorems"]), 4)
        for item in data["theorems"]:
            self.assertEqual(len(item["canonical_digest"]), 64)
            self.assertGreaterEqual(len(item["preconditions"]), 1)


if __name__ == "__main__":
    unittest.main()
