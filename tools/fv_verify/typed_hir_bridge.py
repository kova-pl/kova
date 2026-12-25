#!/usr/bin/env python3
"""DEPRECATED — Legacy offline Python regex source model (`kova.fv.typed_hir.v1`).

SUPERSEDED BY: native in-compiler `kova verify` (`compiler/verify/` + `compiler/driver_verify.kova`),
which translates real compiler `TypedHir` directly to SMT-LIB2 (`QF_BV`/`QF_ABV`) and invokes Z3.

This offline Python shell has NO compiler HIR exporter and NO proof of correspondence
to compiler `TypedHir`. Retained temporarily only for legacy unit-test compatibility;
do not add new verification logic here.
"""

from __future__ import annotations

import hashlib
import json
import warnings
from typing import Any

from tools.fv_verify.auto_vc_lean4 import verify_keel_function_end_to_end
from tools.fv_verify.structured_vc_prover import parse_structured_fn, verify_structured_function

TYPED_HIR_SCHEMA = "kova.fv.typed_hir.v1"

TYPE_BITS_TABLE = {
    "i64": {"bits": 64, "signed": True},
    "u64": {"bits": 64, "signed": False},
    "i32": {"bits": 32, "signed": True},
    "bool": {"bits": 1, "signed": False},
}


def compute_type_table_sha256(params: list[dict[str, Any]], ret_type: dict[str, Any]) -> str:
    canonical = json.dumps({"params": params, "ret": ret_type}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def export_typed_hir_unit(source: str, *, package: str = "kova_app", source_file: str = "lib.kova") -> dict[str, Any]:
    """DEPRECATED: Build offline `kova.fv.typed_hir.v1` JSON payload from regex-parsed source.

    Use native `kova verify` (`compiler/verify/`) instead.
    """
    warnings.warn(
        "tools.fv_verify.typed_hir_bridge is deprecated; use native `kova verify` (compiler/verify/) instead.",
        DeprecationWarning,
        stacklevel=2,
    )
    fn = parse_structured_fn(source)
    typed_params = []
    for pname, pty in fn.params:
        meta = TYPE_BITS_TABLE.get(pty, {"bits": 64, "signed": True})
        typed_params.append({"name": pname, "ty": pty, "bits": meta["bits"], "signed": meta["signed"]})
    ret_meta = TYPE_BITS_TABLE.get(fn.ret_ty, {"bits": 64, "signed": True})
    ret_entry = {"ty": fn.ret_ty, "bits": ret_meta["bits"], "signed": ret_meta["signed"]}
    type_sha = compute_type_table_sha256(typed_params, ret_entry)

    loop_ir = None
    if fn.loop_spec is not None:
        loop_ir = {
            "cond": fn.loop_spec.cond,
            "invariants": list(fn.loop_spec.invariants),
            "decreases": fn.loop_spec.decreases,
            "body_stmts": list(fn.loop_spec.body_stmts),
        }

    return {
        "schema": TYPED_HIR_SCHEMA,
        "origin": "offline_source_model",
        "symbol_id": f"{package}::{fn.name}",
        "source_file": source_file,
        "fn_name": fn.name,
        "params": typed_params,
        "return_type": ret_entry,
        "type_table_sha256": type_sha,
        "contracts": {
            "requires": list(fn.requires_exprs),
            "ensures": list(fn.ensures_exprs),
        },
        "effects": {
            "has_while_loop": loop_ir is not None,
            "has_unmodeled_unsafe_or_ffi": False,
            "is_trusted": False,
        },
        "hir_body": {
            "pre_stmts": list(fn.pre_stmts),
            "loop": loop_ir,
            "post_stmts": list(fn.post_stmts),
        },
    }


def _reconstruct_canonical_kovar_from_typed_hir(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    for r in payload["contracts"]["requires"]:
        lines.append(f"@requires({r})")
    for e in payload["contracts"]["ensures"]:
        lines.append(f"@ensures({e})")
    params_str = ", ".join(f"{p['name']}: {p['ty']}" for p in payload["params"])
    lines.append(f"pub fn {payload['fn_name']}({params_str}) -> {payload['return_type']['ty']} {{")
    for st in payload["hir_body"]["pre_stmts"]:
        lines.append(f"    {st}")
    lp = payload["hir_body"]["loop"]
    if lp is not None:
        for inv in lp["invariants"]:
            lines.append(f"    @loop_invariant({inv})")
        if lp.get("decreases") is not None:
            lines.append(f"    @decreases({lp['decreases']})")
        lines.append(f"    while {lp['cond']} {{")
        for bst in lp["body_stmts"]:
            lines.append(f"        {bst}")
        lines.append("    }")
    for pst in payload["hir_body"]["post_stmts"]:
        lines.append(f"    {pst}")
    lines.append("}")
    return "\n".join(lines)


def verify_from_typed_hir_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate `kova.fv.typed_hir.v1` envelope integrity and run Z3 + Lean 4.14.0 verification."""
    try:
        return _verify_payload(payload)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        return {"accepted": False, "verdict": "unsupported", "reason": f"malformed_payload:{exc}"}


def _verify_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("schema") != TYPED_HIR_SCHEMA:
        return {"accepted": False, "verdict": "unsupported", "reason": "schema_version_mismatch"}

    expected_sha = compute_type_table_sha256(payload["params"], payload["return_type"])
    if payload.get("type_table_sha256") != expected_sha:
        return {"accepted": False, "verdict": "unsupported", "reason": "type_table_digest_tampered"}

    for p in payload["params"] + [payload["return_type"]]:
        meta = TYPE_BITS_TABLE.get(p["ty"])
        if meta is None or p["bits"] != meta["bits"] or p["signed"] is not meta["signed"]:
            return {"accepted": False, "verdict": "unsupported", "reason": f"bitwidth_or_sign_mismatch:{p['ty']}"}

    eff = payload.get("effects", {})
    if eff.get("has_unmodeled_unsafe_or_ffi") or eff.get("is_trusted"):
        return {"accepted": False, "verdict": "unsupported", "reason": "unmodeled_unsafe_or_ffi_effect"}

    canonical_src = _reconstruct_canonical_kovar_from_typed_hir(payload)
    ext = ".kova"
    if payload["hir_body"]["loop"] is not None:
        res = verify_structured_function(canonical_src, require_total=True, source_ext=ext)
    else:
        res = verify_keel_function_end_to_end(canonical_src)
    return {
        "schema": TYPED_HIR_SCHEMA,
        "origin": "offline_source_model",
        "symbol_id": payload["symbol_id"],
        **res,
    }
