# CBPIR Authoritative Semantics Contract (0.5.3 Tier B-2)

Status: Implemented on `feat/053-b2-cbpir-semantic-unify` (base `f9b97f422`).
Source audit: `/tmp/kova-fullrepo-astra-max-s2-codegen-verify.md` §5.

## Semantic Ownership Matrix

| Semantic decision | Authoritative producer | Wire encoding | Consumers |
|---|---|---|---|
| Stackless coroutine entry role | `compiler/pir/pir_coro_split.kova`, `compiler/pir/hir_to_cbpir_agg.kova` | `CbpirFuncDecl.effect_mask` bits `60..62` (`CBPIR_SL_ROLE_MASK`), alongside `CBPIR_FN_SL_ENTRY` | `cbpir_cgu.kova`, `llvm_cgu_analysis.kova`, `abi_consistency_gate.kova`, `cbpir_verify.kova`, `bridge/pir_lower.cpp` |
| Trap-helper `noreturn` termination | `compiler/pir/pir_coro_frame.kova` (`coro_declare_extern`) | `CbpirFuncDecl.effect_mask` bit `59` (`CBPIR_WIRE_NORETURN`) | `cbpir_opt_bce.kova`, `bridge/pir_lower.cpp`, `bridge/pir_lower_rt.cpp`, `bridge/pir_lower_expr.cpp` |
| Shared monomorphization ownership | `compiler/pir/cbpir_format.kova` | `CbpirFuncDecl.effect_mask` bit `63` (`CBPIR_WIRE_SHARED_MONO`, decoded to `CBPIR_LOCAL_SHARED_MONO`) | `cbpir_cgu.kova`, `llvm_cgu_analysis.kova`, `bridge/pir_lower.cpp` |
| Raw-SSA CFG classification | `compiler/llvm_cgu_analysis.kova` (fallback in `bridge/pir_lower.cpp`) | `CguAnalysisV1.flags` bit `CGU_AN_FLAG_REQUIRES_RAW_SSA` | `bridge/pir_lower.cpp` (`lower_pod`) |
| Checked integer arithmetic | CBPIR `CBPIR_IF_NUW`, `CBPIR_IF_NSW`, `CBPIR_FLAG_NO_OVERFLOW` + `CBPIR_FN_SL_ENTRY` | `CbpirInst.flags` + `CbpirFuncDecl.flags` | `bridge/pir_lower.cpp` (`fctx.needs_checked_arith`), `bridge/pir_lower_expr.cpp` |
| Canonical PCO optimization-site identity | `compiler/pir/pco_plan.kova::pco_build_site_key` | `SiteKey` | `compiler/pir/cbpir_emit.kova::pco_site`, `compiler/pir/pco_plan.kova::pco_accept` |

## Wire Encoding Details (`sizeof(CbpirFuncDecl) == 48` unchanged)

High bits of `CbpirFuncDecl.effect_mask` (byte offset `40`):

- Bit `63` (`0x8000_0000_0000_0000`): `CBPIR_WIRE_SHARED_MONO` (existing).
- Bits `60..62` (`0x7000_0000_0000_0000`): `CBPIR_SL_ROLE_*` (3-bit explicit coroutine entry role):
  - `0`: `CBPIR_SL_ROLE_NONE`
  - `1`: `CBPIR_SL_ROLE_INIT` (`$sl_init`, suffix length 8)
  - `2`: `CBPIR_SL_ROLE_INIT_IN_PLACE` (`$sl_init_in_place`, suffix length 17)
  - `3`: `CBPIR_SL_ROLE_RAW_INIT` (`$sl_raw_init`, suffix length 12)
  - `4`: `CBPIR_SL_ROLE_VINIT` (`$sl_vinit`, suffix length 9)
  - `5`: `CBPIR_SL_ROLE_SYNC_THUNK` (`$sl_sync_thunk`, suffix length 14)
  - `6`: `CBPIR_SL_ROLE_RESUME` (`$sl_resume`, suffix length 10)
  - `7`: `CBPIR_SL_ROLE_DESTROY` (`$sl_destroy`, suffix length 11)
- Bit `59` (`0x0800_0000_0000_0000`): `CBPIR_WIRE_NORETURN` (canonical trap helpers: `keel_trap`, `keel_trap_with_kind`, `keel_rt_fatal_trap`).

Bits `0..14` remain reserved for `HIR_EFF_*`. Packing role and `noreturn` metadata into the high bits of `effect_mask` preserves zero-copy binary compatibility (`CBPIR_VERSION == 1`, `sizeof(CbpirFuncDecl) == 48`).

### Legacy / Synthetic Fallback

For synthetic test blobs constructed with `CBPIR_FN_SL_ENTRY` and `effect_mask == 0`, `cbpir_strip_sl_parent_name` (Kova) and `cbpir::cbpir_sl_parent_name` (C++) fall back to the single canonical 7-entry suffix table (which includes `$sl_init_in_place`). All compiler-emitted entries carry explicit role bits, so suffix guessing is eliminated from `cbpir_cgu.kova`, `llvm_cgu_analysis.kova`, `abi_consistency_gate.kova`, `cbpir_verify.kova`, and `bridge/pir_lower.cpp`.

## Canonical PCO `SiteKey` Builder

`stage1.pir.pco_plan.pco_build_site_key` is the single builder used by `stage1.pir.cbpir_emit.pco_site`:

- `function_key`: `pco_function(ctx, pkg, concrete_link_sym, fid)`
- `operation_id`: `"stmt:<hir_stmt_id>"` or `"expr:<hir_expr_id>"`
- `operation_kind`: `"add" | "sub" | "mul" | "neg" | "index" | "option.some" | "update.{add,sub,mul}"`
- `operand_identity`: `"<lhs_expr_id>/<rhs_expr_id_or_none>"`
- `type_identity`: `"<canonical_base_type_key>/<canonical_op_type_key>"`
- `control_flow_context`: `"body:<body_id>/<source_digest>"`

## Follow-Ups Outside Tier B-2 Write-Set

- `compiler/verify/proof_session.kova:460` still formats `type_identity` with numeric `hir_fmt_u32(base_tid) + "/" + hir_fmt_u32(tid)` (left over from the concurrent 0.5.2 lane 2 vs lane 5 merge). It should be switched to `hir.pool.canonical_type_key(base_tid) + "/" + hir.pool.canonical_type_key(tid)` (or delegate directly to `pco_build_site_key` once layering permits) so `tests/wave052/audit_smt_u128/test_pco_site_parity.kova` passes against `cbpir_emit.pco_site`.
