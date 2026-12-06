#!/usr/bin/env python3
"""Verification Condition (VC) generator, Z3 SMT solver bridge, and differential checker (TRV-R4 / KOV-846)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import z3

from research.trv_formal_verif.r1_semantics.semantics import VerificationLevel, Verdict
from research.trv_formal_verif.r4_lowering.keel_extractor import ExtractedFunction


@dataclass(frozen=True)
class VcSolveResult:
    symbol: str
    verdict: Verdict
    verification_level: VerificationLevel
    counterexample: dict[str, int] | None
    source_sha256: str
    ir_digest: str
    note: str = ""


def eval_ir(node: dict[str, Any], env: dict[str, int]) -> Any:
    """Deterministic Python reference evaluator for Verification IR (used for differential testing)."""
    op = node["op"]
    if op == "const_int":
        return int(node["value"])
    if op == "const_bool":
        return bool(node["value"])
    if op == "var":
        return env[node["name"]]
    if op == "not":
        return not bool(eval_ir(node["arg"], env))
    if op == "and":
        return bool(eval_ir(node["left"], env)) and bool(eval_ir(node["right"], env))
    if op == "or":
        return bool(eval_ir(node["left"], env)) or bool(eval_ir(node["right"], env))
    if op == "==":
        return eval_ir(node["left"], env) == eval_ir(node["right"], env)
    if op == "!=":
        return eval_ir(node["left"], env) != eval_ir(node["right"], env)
    if op == "<":
        return eval_ir(node["left"], env) < eval_ir(node["right"], env)
    if op == "<=":
        return eval_ir(node["left"], env) <= eval_ir(node["right"], env)
    if op == ">":
        return eval_ir(node["left"], env) > eval_ir(node["right"], env)
    if op == ">=":
        return eval_ir(node["left"], env) >= eval_ir(node["right"], env)
    if op == "ite":
        return eval_ir(node["then"], env) if bool(eval_ir(node["cond"], env)) else eval_ir(node["else"], env)
    raise ValueError(f"Unsupported IR op in evaluator: {op}")


def ir_to_z3(node: dict[str, Any], z3_vars: dict[str, z3.ExprRef]) -> z3.ExprRef:
    """Translate Verification IR deterministically to Z3 expressions."""
    op = node["op"]
    if op == "const_int":
        return z3.IntVal(int(node["value"]))
    if op == "const_bool":
        return z3.BoolVal(bool(node["value"]))
    if op == "var":
        return z3_vars[node["name"]]
    if op == "not":
        return z3.Not(ir_to_z3(node["arg"], z3_vars))
    if op == "and":
        return z3.And(ir_to_z3(node["left"], z3_vars), ir_to_z3(node["right"], z3_vars))
    if op == "or":
        return z3.Or(ir_to_z3(node["left"], z3_vars), ir_to_z3(node["right"], z3_vars))
    if op == "==":
        return ir_to_z3(node["left"], z3_vars) == ir_to_z3(node["right"], z3_vars)
    if op == "!=":
        return ir_to_z3(node["left"], z3_vars) != ir_to_z3(node["right"], z3_vars)
    if op == "<":
        return ir_to_z3(node["left"], z3_vars) < ir_to_z3(node["right"], z3_vars)
    if op == "<=":
        return ir_to_z3(node["left"], z3_vars) <= ir_to_z3(node["right"], z3_vars)
    if op == ">":
        return ir_to_z3(node["left"], z3_vars) > ir_to_z3(node["right"], z3_vars)
    if op == ">=":
        return ir_to_z3(node["left"], z3_vars) >= ir_to_z3(node["right"], z3_vars)
    if op == "ite":
        return z3.If(
            ir_to_z3(node["cond"], z3_vars),
            ir_to_z3(node["then"], z3_vars),
            ir_to_z3(node["else"], z3_vars),
        )
    raise ValueError(f"Unsupported IR op in Z3 lowering: {op}")


def solve_equivalence_z3(
    extracted: ExtractedFunction,
    domain_constraint_fn: Callable[[dict[str, z3.ExprRef]], z3.BoolRef],
    spec_fn: Callable[[dict[str, z3.ExprRef]], z3.ExprRef],
    override_ir: dict[str, Any] | None = None,
) -> VcSolveResult:
    """Prove exact equivalence between extracted Verification IR and independent Z3 spec.

    Always records verification_level=SMT_VERDICT (never kernel_checked).
    If coverage is incomplete, immediately returns UNSUPPORTED.
    """
    if not extracted.coverage.complete or (extracted.ir is None and override_ir is None):
        return VcSolveResult(
            symbol=extracted.symbol,
            verdict=Verdict.UNSUPPORTED,
            verification_level=VerificationLevel.UNSUPPORTED,
            counterexample=None,
            source_sha256=extracted.source_sha256,
            ir_digest=extracted.ir_digest(),
            note=f"incomplete_coverage:{list(extracted.coverage.unmodeled_constructs)}",
        )

    ir_node = override_ir if override_ir is not None else extracted.ir
    assert ir_node is not None
    z3_vars = {name: z3.Int(name) for name in extracted.params}
    dom = domain_constraint_fn(z3_vars)

    # First check domain feasibility (prevent vacuous proofs!)
    feas_solver = z3.Solver()
    feas_solver.add(dom)
    if feas_solver.check() == z3.unsat:
        return VcSolveResult(
            symbol=extracted.symbol,
            verdict=Verdict.INFEASIBLE,
            verification_level=VerificationLevel.SMT_VERDICT,
            counterexample=None,
            source_sha256=extracted.source_sha256,
            ir_digest=extracted.ir_digest(),
            note="precondition_domain_unsatisfiable",
        )

    impl_z3 = ir_to_z3(ir_node, z3_vars)
    spec_z3 = spec_fn(z3_vars)

    solver = z3.Solver()
    solver.add(dom)
    solver.add(impl_z3 != spec_z3)
    res = solver.check()
    if res == z3.unsat:
        return VcSolveResult(
            symbol=extracted.symbol,
            verdict=Verdict.PROVED,
            verification_level=VerificationLevel.SMT_VERDICT,
            counterexample=None,
            source_sha256=extracted.source_sha256,
            ir_digest=extracted.ir_digest(),
            note="z3_unsat_on_negated_exact_equivalence",
        )
    if res == z3.sat:
        model = solver.model()
        ce = {name: model.eval(var, model_completion=True).as_long() for name, var in z3_vars.items()}
        return VcSolveResult(
            symbol=extracted.symbol,
            verdict=Verdict.REFUTED,
            verification_level=VerificationLevel.SMT_VERDICT,
            counterexample=ce,
            source_sha256=extracted.source_sha256,
            ir_digest=extracted.ir_digest(),
            note="z3_counterexample_found",
        )
    return VcSolveResult(
        symbol=extracted.symbol,
        verdict=Verdict.UNKNOWN,
        verification_level=VerificationLevel.SMT_VERDICT,
        counterexample=None,
        source_sha256=extracted.source_sha256,
        ir_digest=extracted.ir_digest(),
        note="z3_unknown",
    )


def differential_check_ir_vs_oracle(
    ir_node: dict[str, Any],
    inputs: list[dict[str, int]],
    oracle_fn: Callable[[dict[str, int]], Any],
) -> list[dict[str, Any]]:
    """Run differential testing between Verification IR and independent oracle; return any mismatches."""
    mismatches: list[dict[str, Any]] = []
    for inp in inputs:
        got = eval_ir(ir_node, inp)
        want = oracle_fn(inp)
        if got != want:
            mismatches.append({"input": inp, "ir_result": got, "oracle_result": want})
    return mismatches
