"""KOV-1155 / C12: Z3 QF_LIA Static Affine Interval Disjointness Prover with D3 Counterexample Output."""

from __future__ import annotations

import hashlib
from typing import Any

import z3


def prove_affine_stride_disjointness(
    *,
    worker_count: int,
    stride: int,
    width: int,
    base_offset: int,
    total_len: int,
    is_affine_index: bool = True,
) -> dict[str, Any]:
    """Proves pairwise disjointness & in-bounds safety for [base + i*stride, base + i*stride + width)."""
    if not is_affine_index:
        return {
            "proved": False,
            "diag_code": "E0996",
            "violated_hir_fact": "HIR_STATIC_AFFINE_INDEX_REQUIRED",
            "counterexample": "data-dependent index `idx[i]` is non-affine and cannot be statically proven disjoint",
            "verified_minimal_repair_hint": "Fallback to runtime-checked `buffer.partition_mut(k)` (C5) for non-affine gather/scatter.",
        }

    i = z3.Int("i")
    j = z3.Int("j")
    x = z3.Int("x")

    start_i = base_offset + i * stride
    end_i = start_i + width
    start_j = base_offset + j * stride
    end_j = start_j + width

    s_overlap = z3.Solver()
    s_overlap.add(i >= 0, i < worker_count, j >= 0, j < worker_count, i != j)
    s_overlap.add(width > 0)
    s_overlap.add(x >= start_i, x < end_i, x >= start_j, x < end_j)

    if s_overlap.check() == z3.sat:
        m = s_overlap.model()
        ce = f"workers i={m[i]} and j={m[j]} both write element x={m[x]}"
        return {
            "proved": False,
            "diag_code": "E0996",
            "violated_hir_fact": "HIR_STATIC_INTERVAL_DISJOINTNESS",
            "counterexample": ce,
            "verified_minimal_repair_hint": f"Ensure slice width ({width}) <= stride ({stride}) or use `buffer.partition_mut({worker_count})`.",
        }

    s_oob = z3.Solver()
    s_oob.add(i >= 0, i < worker_count, width > 0)
    s_oob.add(z3.Or(start_i < 0, end_i > total_len))
    if s_oob.check() == z3.sat:
        m = s_oob.model()
        ce = f"worker i={m[i]} accesses [{base_offset + m[i].as_long() * stride}..{base_offset + m[i].as_long() * stride + width}) outside [0..{total_len})"
        return {
            "proved": False,
            "diag_code": "E0996",
            "violated_hir_fact": "HIR_STATIC_INTERVAL_BOUNDS",
            "counterexample": ce,
            "verified_minimal_repair_hint": f"Guard `total_len >= {base_offset + (worker_count - 1) * stride + width}` via `@requires` before parallel dispatch.",
        }

    spec_repr = f"QF_LIA:k={worker_count},stride={stride},width={width},base={base_offset},len={total_len}->UNSAT"
    return {
        "proved": True,
        "diag_code": None,
        "evidence_kind": "z3_qf_lia_unsat",
        "proof_obligation_sha256": hashlib.sha256(spec_repr.encode("utf-8")).hexdigest(),
    }
