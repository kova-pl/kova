import unittest

from research.trv_formal_verif.r3_contract_ast.contract_ast import (
    CONTRACT_AST_VERSION,
    ClauseKind,
    ContractType,
    FunctionContract,
)
from research.trv_formal_verif.r3_contract_ast.parser_typechecker import parse_and_check_contract


class TestTrvR3ContractAst(unittest.TestCase):
    def test_real_hir_ref_subtype_contract_roundtrip(self) -> None:
        contract, diags = parse_and_check_contract(
            symbol="hir_ref_subtype",
            params={"actual": ContractType.I64, "expected": ContractType.I64},
            return_type=ContractType.BOOL,
            raw_clauses=[
                (ClauseKind.REQUIRES, "actual >= 0 && actual <= 4 && expected >= 0 && expected <= 4", 122, None),
                (ClauseKind.ENSURES, "result <==> AllowedRefSubtype(actual, expected)", 123, None),
            ],
            file="stage1/hir_modal.keel",
        )
        self.assertEqual(diags, [])
        assert contract is not None
        self.assertEqual(contract.contract_version, CONTRACT_AST_VERSION)
        rt = FunctionContract.from_dict(contract.to_dict())
        self.assertEqual(rt.digest(), contract.digest())

    def test_result_in_requires_rejected(self) -> None:
        contract, diags = parse_and_check_contract(
            symbol="hir_ref_subtype",
            params={"actual": ContractType.I64, "expected": ContractType.I64},
            return_type=ContractType.BOOL,
            raw_clauses=[(ClauseKind.REQUIRES, "result == true", 10, None)],
        )
        self.assertIsNone(contract)
        self.assertTrue(any(d.code == "E_RESULT_OUT_OF_ENSURES" for d in diags))

    def test_impure_call_rejected(self) -> None:
        contract, diags = parse_and_check_contract(
            symbol="f",
            params={"x": ContractType.I64},
            return_type=ContractType.BOOL,
            raw_clauses=[(ClauseKind.ENSURES, "ivec_set(x) == true", 10, None)],
        )
        self.assertIsNone(contract)
        self.assertTrue(any(d.code == "E_IMPURE_OR_UNKNOWN_CALL" for d in diags))

    def test_math_int_vs_i64_mismatch_and_explicit_projection(self) -> None:
        bad, diags = parse_and_check_contract(
            symbol="add_bound",
            params={"x": ContractType.I64, "y": ContractType.I64},
            return_type=ContractType.I64,
            raw_clauses=[(ClauseKind.ENSURES, "to_math(result) == x + y", 20, None)],
        )
        self.assertIsNone(bad)
        self.assertTrue(any(d.code == "E_TYPE_MISMATCH" for d in diags))

        good, diags2 = parse_and_check_contract(
            symbol="add_bound",
            params={"x": ContractType.I64, "y": ContractType.I64},
            return_type=ContractType.I64,
            raw_clauses=[(ClauseKind.ENSURES, "to_math(result) == to_math(x) + to_math(y)", 20, None)],
        )
        self.assertEqual(diags2, [])
        self.assertIsNotNone(good)

    def test_unsupported_quantifier_and_result_shadowing(self) -> None:
        _, diags_q = parse_and_check_contract(
            symbol="f",
            params={"x": ContractType.I64},
            return_type=ContractType.BOOL,
            raw_clauses=[(ClauseKind.REQUIRES, "forall x >= 0", 1, None)],
        )
        self.assertTrue(any(d.code == "E_UNSUPPORTED_EXPR" for d in diags_q))

        _, diags_s = parse_and_check_contract(
            symbol="f",
            params={"result": ContractType.I64},
            return_type=ContractType.I64,
            raw_clauses=[(ClauseKind.ENSURES, "result >= 0", 1, None)],
        )
        self.assertTrue(any(d.code == "E_SHADOWING_RESULT" for d in diags_s))

    def test_loop_invariant_and_decreases_distinct_from_struct_validate(self) -> None:
        contract, diags = parse_and_check_contract(
            symbol="walk",
            params={"depth": ContractType.I64},
            return_type=ContractType.BOOL,
            raw_clauses=[
                (ClauseKind.LOOP_INVARIANT, "depth >= 0", 30, "loop_0"),
                (ClauseKind.DECREASES, "depth", 31, "loop_0"),
            ],
        )
        self.assertEqual(diags, [])
        assert contract is not None
        self.assertEqual(contract.clauses[0].loop_id, "loop_0")
        self.assertEqual(contract.clauses[1].kind, ClauseKind.DECREASES)


if __name__ == "__main__":
    unittest.main()
