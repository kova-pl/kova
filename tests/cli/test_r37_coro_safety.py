"""Regression tests for coroutine cleanup plan capacity and malloc-null OOM traps (R37 PR-04)."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


def extract_function_ir(ir: str, fn_suffix: str) -> str:
    pattern = rf'(?ms)^define [^\n]*@[^\n(]*{re.escape(fn_suffix)}"?\([^\n]*\n(.*?)^\}}'
    match = re.search(pattern, ir)
    if match is None:
        raise AssertionError(f"Could not find LLVM IR definition for function matching {fn_suffix!r}")
    return match.group(0)


def extract_block_ir(fn_ir: str, label: str) -> str:
    pattern = rf'(?ms)^{re.escape(label)}:(?:[^\n]*)\n(.*?)(?=^[A-Za-z0-9_.-]+:|^\}}\s*$|\Z)'
    match = re.search(pattern, fn_ir)
    if match is None:
        raise AssertionError(f"Could not find basic block {label!r} in:\n{fn_ir}")
    return match.group(1)


CORO_PLAN_DRIVER = """\
package r37_coro_plan_driver

import stage1.pir.cbpir_format.{
    CBPIR_BLKF_ENTRY, CBPIR_CONST_INT, CBPIR_FN_MAY_SUSPEND, CBPIR_IF_AUX_A,
    CBPIR_MEM_CTX_PUSH, CBPIR_MEM_PUSH, CBPIR_NONE, CBPIR_OP_CONST, CBPIR_OP_DEFER,
    CBPIR_OP_MEM_OP, CBPIR_OP_RETURN, CBPIR_OP_SUSPEND_YIELD, CBPIR_OP_WITH_CTX,
    CBPIR_OP_WITH_EXPR, CBPIR_OP_WITH_MEM, CBPIR_TY_I64, CBPIR_TY_VOID,
    CBPIR_XTAG_VALUE, CbpirBlock, CbpirFuncDecl, CbpirInst, CbpirInternPool,
    CbpirPod, CbpirType,
}
import stage1.pir.pir_coro_frame.{
    CORO_CLEANUP_CTX_POP, CORO_CLEANUP_DEFER, CORO_CLEANUP_ERRDEFER, CORO_CLEANUP_MEM_POP,
    CORO_MAX_CLEANUP_SITES, cf_i64, cf_u32, coro_build_plan_with_abi,
    coro_collect_split_abi_facts, coro_intern_abi_types,
}
import stage1.storage.vec.{DomainVec}
import std.fmt.{fmt_i64}

extern "C" fn keel_rt_audit_live_handles() -> i64
extern "C" fn keel_rt_audit_live_bytes() -> i64

fn prim_ty(kind: u8) -> CbpirType {
    return CbpirType {
        kind: kind, flags: 0, tag_bits: 0, align: 0,
        name_sym: CBPIR_NONE, pkg_fp_sym: CBPIR_NONE,
        first: CBPIR_NONE, second: CBPIR_NONE, extra_start: 0, extra_len: 0,
    }
}

fn contains_substr(haystack: String, needle: String) -> bool {
    let hb = haystack.as_bytes()
    let nb = needle.as_bytes()
    if nb.len() == 0 { return true }
    if hb.len() < nb.len() { return false }
    let limit = hb.len() - nb.len() + 1
    for i in 0..limit {
        let mut ok = true
        for j in 0..nb.len() {
            if hb[i + j] != nb[j] {
                ok = false
                break
            }
        }
        if ok { return true }
    }
    return false
}

// extra_kind:
//   0 = none
//   1 = DEFER
//   2 = ERRDEFER
//   3 = WITH_MEM
//   4 = WITH_CTX
//   5 = WITH_EXPR (with CBPIR_MEM_PUSH)
//   6 = CBPIR_MEM_CTX_PUSH
//   7 = WITH_EXPR (without CBPIR_MEM_PUSH; should NOT consume a cleanup slot)
fn run_plan_case(fn_name: String, base_defers: i64, extra_kind: i64, mixed: bool) -> Result[i64, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()
    let abi = coro_intern_abi_types(pool)?

    let t_void = pool.intern_type("void", prim_ty(CBPIR_TY_VOID))?
    let t_i64 = pool.intern_type("i64", prim_ty(CBPIR_TY_I64))?
    let s_fn = pool.intern_sym(fn_name)?
    let c0 = pool.intern_const_scalar(0, CBPIR_CONST_INT, t_i64)?

    let insts_start = cf_u32(pool.insts.len())
    let mut next_id: i64 = 0
    let entry_insts = DomainVec[u32].with_capacity(96)
    defer entry_insts.drop()

    // Emit a suspend point so the pod models a real stackless coroutine.
    let y_id = cf_u32(next_id)
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_SUSPEND_YIELD, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: 0, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    entry_insts.push(y_id)
    next_id += 1

    // Constant used by MEM_CTX_PUSH / non-mem WITH_EXPR payloads.
    let const_id = cf_u32(next_id)
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_CONST, flags: 0, result_id: const_id, type_id: t_i64,
        op0: c0, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    next_id += 1

    // Helper MEM_PUSH instruction referenced by WITH_EXPR.
    let mem_push_id = cf_u32(next_id)
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_MEM_OP, flags: 0, result_id: mem_push_id, type_id: t_void,
        op0: 0, op1: 0, op2: CBPIR_MEM_PUSH, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    next_id += 1

    let expected_kinds = DomainVec[u32].with_capacity(80)
    defer expected_kinds.drop()
    let expected_insts = DomainVec[i64].with_capacity(80)
    defer expected_insts.drop()

    for idx in 0..base_defers {
        let kind_sel = if mixed { idx % 6 } else { 0 }
        let cur_id = cf_u32(next_id)
        if kind_sel == 0 {
            pool.insts.push(CbpirInst {
                opcode: CBPIR_OP_DEFER, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
                op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
            })
            expected_kinds.push(CORO_CLEANUP_DEFER)
        } else if kind_sel == 1 {
            pool.insts.push(CbpirInst {
                opcode: CBPIR_OP_DEFER, flags: CBPIR_IF_AUX_A, result_id: CBPIR_NONE, type_id: t_void,
                op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
            })
            expected_kinds.push(CORO_CLEANUP_ERRDEFER)
        } else if kind_sel == 2 {
            pool.insts.push(CbpirInst {
                opcode: CBPIR_OP_WITH_MEM, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
                op0: 0, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
            })
            expected_kinds.push(CORO_CLEANUP_MEM_POP)
        } else if kind_sel == 3 {
            pool.insts.push(CbpirInst {
                opcode: CBPIR_OP_WITH_CTX, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
                op0: 0, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
            })
            expected_kinds.push(CORO_CLEANUP_CTX_POP)
        } else if kind_sel == 4 {
            let es = pool.push_extra(CBPIR_XTAG_VALUE)?
            let _ = pool.push_extra(mem_push_id)?
            pool.insts.push(CbpirInst {
                opcode: CBPIR_OP_WITH_EXPR, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
                op0: es, op1: 2, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
            })
            expected_kinds.push(CORO_CLEANUP_MEM_POP)
        } else {
            let es = pool.push_extra(CBPIR_XTAG_VALUE)?
            let _ = pool.push_extra(const_id)?
            pool.insts.push(CbpirInst {
                opcode: CBPIR_OP_MEM_OP, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
                op0: es, op1: 2, op2: CBPIR_MEM_CTX_PUSH, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
            })
            expected_kinds.push(CORO_CLEANUP_CTX_POP)
        }
        entry_insts.push(cur_id)
        expected_insts.push(next_id)
        next_id += 1
    }

    if extra_kind != 0 {
        let cur_id = cf_u32(next_id)
        if extra_kind == 1 {
            pool.insts.push(CbpirInst {
                opcode: CBPIR_OP_DEFER, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
                op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
            })
        } else if extra_kind == 2 {
            pool.insts.push(CbpirInst {
                opcode: CBPIR_OP_DEFER, flags: CBPIR_IF_AUX_A, result_id: CBPIR_NONE, type_id: t_void,
                op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
            })
        } else if extra_kind == 3 {
            pool.insts.push(CbpirInst {
                opcode: CBPIR_OP_WITH_MEM, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
                op0: 0, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
            })
        } else if extra_kind == 4 {
            pool.insts.push(CbpirInst {
                opcode: CBPIR_OP_WITH_CTX, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
                op0: 0, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
            })
        } else if extra_kind == 5 {
            let es = pool.push_extra(CBPIR_XTAG_VALUE)?
            let _ = pool.push_extra(mem_push_id)?
            pool.insts.push(CbpirInst {
                opcode: CBPIR_OP_WITH_EXPR, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
                op0: es, op1: 2, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
            })
        } else if extra_kind == 6 {
            let es = pool.push_extra(CBPIR_XTAG_VALUE)?
            let _ = pool.push_extra(const_id)?
            pool.insts.push(CbpirInst {
                opcode: CBPIR_OP_MEM_OP, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
                op0: es, op1: 2, op2: CBPIR_MEM_CTX_PUSH, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
            })
        } else if extra_kind == 7 {
            let es = pool.push_extra(CBPIR_XTAG_VALUE)?
            let _ = pool.push_extra(const_id)?
            pool.insts.push(CbpirInst {
                opcode: CBPIR_OP_WITH_EXPR, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
                op0: es, op1: 2, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
            })
        }
        entry_insts.push(cur_id)
        next_id += 1
    }

    let ret_id = cf_u32(next_id)
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: const_id, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    entry_insts.push(ret_id)
    next_id += 1

    let blk_start = cf_u32(pool.blocks.len())
    let b0_start = cf_u32(pool.extra_u32.len())
    for k in 0..entry_insts.len() {
        let _ = pool.push_extra(entry_insts.index_get(k))?
    }
    pool.blocks.push(CbpirBlock {
        insts_start: b0_start, insts_len: cf_u32(entry_insts.len()), tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY,
    })
    pool.blocks.push(CbpirBlock {
        insts_start: 0, insts_len: 0, tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: 0,
    })

    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn, link_sym: s_fn, export_sym: CBPIR_NONE, ret_type: t_i64,
        params_start: 0, params_len: 0, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: CBPIR_FN_MAY_SUSPEND, pod_index: 0, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 0, blocks_start: blk_start, blocks_len: 2,
        insts_start: insts_start, insts_len: cf_u32(next_id),
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0,
        decl_span_id: CBPIR_NONE, entry_block: 0, reserved: 0,
    })

    let may_susp = DomainVec[bool].with_capacity(2)
    defer may_susp.drop()
    may_susp.push(true)
    let abi_facts = coro_collect_split_abi_facts(pool)
    let plan = coro_build_plan_with_abi(pool, abi, 0, 0, may_susp, abi_facts)?
    defer plan.destroy()

    let count = plan.cleanups.len()
    if count != expected_kinds.len() {
        return Err("unexpected cleanup count: got " + fmt_i64(count) + " expected " + fmt_i64(expected_kinds.len()))
    }
    for k in 0..count {
        let cs = plan.cleanups.index_get(k)
        if cf_i64(cs.bit_idx) != k {
            return Err("non-unique bit_idx at " + fmt_i64(k))
        }
        if cs.kind != expected_kinds.index_get(k) {
            return Err("unexpected cleanup kind at " + fmt_i64(k))
        }
        let orig = expected_insts.index_get(k)
        if cf_i64(cs.orig_inst) != orig {
            return Err("unexpected orig_inst at " + fmt_i64(k))
        }
        if cf_i64(plan.inst_cleanup_idx.index_get(orig)) != k {
            return Err("inst_cleanup_idx mismatch at " + fmt_i64(k))
        }
    }
    return Ok(count)
}

fn expect_overflow(name: String, extra_kind: i64) -> Result[void, String] {
    let handles_before = unsafe { keel_rt_audit_live_handles() }
    let bytes_before = unsafe { keel_rt_audit_live_bytes() }
    let res = run_plan_case(name, CORO_MAX_CLEANUP_SITES, extra_kind, false)
    let handles_after = unsafe { keel_rt_audit_live_handles() }
    let bytes_after = unsafe { keel_rt_audit_live_bytes() }
    if handles_after != handles_before {
        return Err("overflow leaked handles for " + name + ": before=" + fmt_i64(handles_before) + " after=" + fmt_i64(handles_after))
    }
    if bytes_after != bytes_before {
        return Err("overflow leaked bytes for " + name + ": before=" + fmt_i64(bytes_before) + " after=" + fmt_i64(bytes_after))
    }
    if let Ok(cnt) = res {
        return Err("expected overflow error for " + name + ", got Ok(" + fmt_i64(cnt) + ")")
    }
    if let Err(msg) = res {
        if !contains_substr(msg, "exceeds maximum of 64 cleanup sites") || !contains_substr(msg, name) {
            return Err("unexpected error message for " + name + ": " + msg)
        }
    }
    return Ok(void)
}

fn main() -> i64 {
    if CORO_MAX_CLEANUP_SITES != 64 {
        println("CORO_MAX_CLEANUP_SITES must be 64")
        return 1
    }
    let c64 = run_plan_case("coro_64_defers", 64, 0, false) catch err {
        println("64 defers failed: " + err)
        return 2
    }
    if c64 != 64 { println("expected 64"); return 3 }

    let cmix = run_plan_case("coro_64_mixed", 64, 0, true) catch err {
        println("64 mixed failed: " + err)
        return 4
    }
    if cmix != 64 { println("expected 64 mixed"); return 5 }

    let cnonmem = run_plan_case("coro_64_plus_nonmem_with_expr", 64, 7, false) catch err {
        println("64 + non-mem WITH_EXPR failed: " + err)
        return 6
    }
    if cnonmem != 64 { println("expected 64 with non-mem WITH_EXPR"); return 7 }

    expect_overflow("overflow_defer", 1) catch err { println(err); return 10 }
    expect_overflow("overflow_errdefer", 2) catch err { println(err); return 11 }
    expect_overflow("overflow_with_mem", 3) catch err { println(err); return 12 }
    expect_overflow("overflow_with_ctx", 4) catch err { println(err); return 13 }
    expect_overflow("overflow_with_expr", 5) catch err { println(err); return 14 }
    expect_overflow("overflow_ctx_push", 6) catch err { println(err); return 15 }

    println("CORO_PLAN_OK")
    return 0
}
"""


ALLOC_OOM_CBPIR_DRIVER = """\
package r37_alloc_oom_cbpir_driver

import stage1.pir.cbpir_format.{
    CBPIR_BLKF_ENTRY, CBPIR_BOX_ALLOC, CBPIR_BOX_FREE, CBPIR_CHAN_PACK, CBPIR_NONE,
    CBPIR_OP_BOX_OP, CBPIR_OP_CHANNEL_OP, CBPIR_OP_IF_EXPR, CBPIR_OP_RETURN,
    CBPIR_OP_VAR, CBPIR_TYF_STRUCT_C, CBPIR_TY_BOOL, CBPIR_TY_I64, CBPIR_TY_STRUCT,
    CBPIR_TY_VOID, CBPIR_XTAG_TYPE, CBPIR_XTAG_VALUE, CbpirBlock, CbpirField,
    CbpirFuncDecl, CbpirInst, CbpirInternPool, CbpirPod, CbpirType,
}
import stage1.pir.cbpir_verify.{cbpir_verify}
import stage1.llvm_ir_lower.{LilLowerOptions, LilTarget, lil_lower_pir_blob_to_ll}

fn prim_ty(kind: u8) -> CbpirType {
    return CbpirType {
        kind: kind, flags: 0, tag_bits: 0, align: 0,
        name_sym: CBPIR_NONE, pkg_fp_sym: CBPIR_NONE,
        first: CBPIR_NONE, second: CBPIR_NONE, extra_start: 0, extra_len: 0,
    }
}

fn build_and_lower() -> Result[String, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()

    let t_void = pool.intern_type("void", prim_ty(CBPIR_TY_VOID))?
    let t_bool = pool.intern_type("bool", prim_ty(CBPIR_TY_BOOL))?
    let t_i64 = pool.intern_type("i64", prim_ty(CBPIR_TY_I64))?

    // 16-byte struct (> 8 bytes) so CBPIR_CHAN_PACK takes the boxed malloc path.
    let s_pair = pool.intern_sym("Pair16")?
    let s_a = pool.intern_sym("a")?
    let s_b = pool.intern_sym("b")?
    let pair_fstart = builtin.truncate[u32](pool.fields.len())
    pool.fields.push(CbpirField { name_sym: s_a, type_id: t_i64, align: 8, flags: 0 })
    pool.fields.push(CbpirField { name_sym: s_b, type_id: t_i64, align: 8, flags: 0 })
    let t_pair = pool.intern_type("Pair16", CbpirType {
        kind: CBPIR_TY_STRUCT, flags: CBPIR_TYF_STRUCT_C, tag_bits: 0, align: 8,
        name_sym: s_pair, pkg_fp_sym: CBPIR_NONE,
        first: CBPIR_NONE, second: CBPIR_NONE,
        extra_start: pair_fstart, extra_len: 2,
    })?

    let s_cond = pool.intern_sym("cond")?
    let s_x = pool.intern_sym("x")?
    let s_p = pool.intern_sym("p")?
    let s_fn_box = pool.intern_sym("r37_box_alloc_i64")?
    let s_fn_chan_boxed = pool.intern_sym("r37_chan_pack_boxed")?
    let s_fn_chan_inline = pool.intern_sym("r37_chan_pack_unboxed")?
    let s_fn_box_div = pool.intern_sym("r37_box_alloc_diverging")?
    let s_fn_chan_div = pool.intern_sym("r37_chan_pack_diverging")?
    let s_fn_free_div = pool.intern_sym("r37_box_free_diverging")?

    // ------------------------------------------------------------------
    // Function 0: r37_box_alloc_i64(x: i64) -> i64
    //   CBPIR_OP_BOX_OP / CBPIR_BOX_ALLOC
    // ------------------------------------------------------------------
    let p0_start = builtin.truncate[u32](pool.fields.len())
    pool.fields.push(CbpirField { name_sym: s_x, type_id: t_i64, align: 8, flags: 0 })
    let box_es = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(0)?

    let f0_inst_start = builtin.truncate[u32](pool.insts.len())
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_VAR, flags: 0, result_id: 0, type_id: t_i64,
        op0: s_x, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_BOX_OP, flags: 0, result_id: 1, type_id: t_i64,
        op0: box_es, op1: 2, op2: CBPIR_BOX_ALLOC, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    let f0_blk_start = builtin.truncate[u32](pool.blocks.len())
    let f0_b0 = pool.push_extra(2)?
    pool.blocks.push(CbpirBlock {
        insts_start: f0_b0, insts_len: 1, tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY,
    })
    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn_box, link_sym: s_fn_box, export_sym: CBPIR_NONE, ret_type: t_i64,
        params_start: p0_start, params_len: 1, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: 0, pod_index: 0, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 0, blocks_start: f0_blk_start, blocks_len: 1,
        insts_start: f0_inst_start, insts_len: 3,
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0,
        decl_span_id: CBPIR_NONE, entry_block: 0, reserved: 0,
    })

    // ------------------------------------------------------------------
    // Function 1: r37_chan_pack_boxed(p: Pair16) -> i64
    //   CBPIR_OP_CHANNEL_OP / CBPIR_CHAN_PACK (boxed because sizeof(Pair16) == 16 > 8)
    // ------------------------------------------------------------------
    let p1_start = builtin.truncate[u32](pool.fields.len())
    pool.fields.push(CbpirField { name_sym: s_p, type_id: t_pair, align: 8, flags: 0 })
    let chan_boxed_es = pool.push_extra(CBPIR_XTAG_TYPE)?
    let _ = pool.push_extra(t_pair)?
    let _ = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(0)?

    let f1_inst_start = builtin.truncate[u32](pool.insts.len())
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_VAR, flags: 0, result_id: 0, type_id: t_pair,
        op0: s_p, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_CHANNEL_OP, flags: 0, result_id: 1, type_id: t_i64,
        op0: chan_boxed_es, op1: 4, op2: CBPIR_CHAN_PACK, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    let f1_blk_start = builtin.truncate[u32](pool.blocks.len())
    let f1_b0 = pool.push_extra(2)?
    pool.blocks.push(CbpirBlock {
        insts_start: f1_b0, insts_len: 1, tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY,
    })
    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn_chan_boxed, link_sym: s_fn_chan_boxed, export_sym: CBPIR_NONE, ret_type: t_i64,
        params_start: p1_start, params_len: 1, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: 0, pod_index: 1, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 1, blocks_start: f1_blk_start, blocks_len: 1,
        insts_start: f1_inst_start, insts_len: 3,
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0,
        decl_span_id: CBPIR_NONE, entry_block: 0, reserved: 0,
    })

    // ------------------------------------------------------------------
    // Function 2: r37_chan_pack_unboxed(x: i64) -> i64
    //   CBPIR_OP_CHANNEL_OP / CBPIR_CHAN_PACK (unboxed because sizeof(i64) == 8 <= 8)
    // ------------------------------------------------------------------
    let p2_start = builtin.truncate[u32](pool.fields.len())
    pool.fields.push(CbpirField { name_sym: s_x, type_id: t_i64, align: 8, flags: 0 })
    let chan_inline_es = pool.push_extra(CBPIR_XTAG_TYPE)?
    let _ = pool.push_extra(t_i64)?
    let _ = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(0)?

    let f2_inst_start = builtin.truncate[u32](pool.insts.len())
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_VAR, flags: 0, result_id: 0, type_id: t_i64,
        op0: s_x, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_CHANNEL_OP, flags: 0, result_id: 1, type_id: t_i64,
        op0: chan_inline_es, op1: 4, op2: CBPIR_CHAN_PACK, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    let f2_blk_start = builtin.truncate[u32](pool.blocks.len())
    let f2_b0 = pool.push_extra(2)?
    pool.blocks.push(CbpirBlock {
        insts_start: f2_b0, insts_len: 1, tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY,
    })
    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn_chan_inline, link_sym: s_fn_chan_inline, export_sym: CBPIR_NONE, ret_type: t_i64,
        params_start: p2_start, params_len: 1, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: 0, pod_index: 2, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 2, blocks_start: f2_blk_start, blocks_len: 1,
        insts_start: f2_inst_start, insts_len: 3,
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0,
        decl_span_id: CBPIR_NONE, entry_block: 0, reserved: 0,
    })

    // ------------------------------------------------------------------
    // Function 3: r37_box_alloc_diverging(cond: bool, x: i64) -> i64
    //   CBPIR_BOX_ALLOC whose operand is a both-branch-returning IF_EXPR.
    // ------------------------------------------------------------------
    let p3_start = builtin.truncate[u32](pool.fields.len())
    pool.fields.push(CbpirField { name_sym: s_cond, type_id: t_bool, align: 1, flags: 0 })
    pool.fields.push(CbpirField { name_sym: s_x, type_id: t_i64, align: 8, flags: 0 })
    let box_div_es = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(4)?

    let f3_inst_start = builtin.truncate[u32](pool.insts.len())
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_VAR, flags: 0, result_id: 0, type_id: t_bool,
        op0: s_cond, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_VAR, flags: 0, result_id: 1, type_id: t_i64,
        op0: s_x, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_IF_EXPR, flags: 0, result_id: 4, type_id: t_i64,
        op0: 0, op1: 1, op2: 2, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_BOX_OP, flags: 0, result_id: 5, type_id: t_i64,
        op0: box_div_es, op1: 2, op2: CBPIR_BOX_ALLOC, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: 5, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    let f3_blk_start = builtin.truncate[u32](pool.blocks.len())
    let f3_b0 = pool.push_extra(6)?
    let f3_b1 = pool.push_extra(2)?
    let f3_b2 = pool.push_extra(3)?
    pool.blocks.push(CbpirBlock {
        insts_start: f3_b0, insts_len: 1, tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY,
    })
    pool.blocks.push(CbpirBlock {
        insts_start: f3_b1, insts_len: 1, tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: 0,
    })
    pool.blocks.push(CbpirBlock {
        insts_start: f3_b2, insts_len: 1, tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: 0,
    })
    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn_box_div, link_sym: s_fn_box_div, export_sym: CBPIR_NONE, ret_type: t_i64,
        params_start: p3_start, params_len: 2, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: 0, pod_index: 3, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 3, blocks_start: f3_blk_start, blocks_len: 3,
        insts_start: f3_inst_start, insts_len: 7,
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0,
        decl_span_id: CBPIR_NONE, entry_block: 0, reserved: 0,
    })

    // ------------------------------------------------------------------
    // Function 4: r37_chan_pack_diverging(cond: bool, x: i64) -> i64
    //   Boxed CBPIR_CHAN_PACK whose operand is a both-branch-returning IF_EXPR.
    // ------------------------------------------------------------------
    let p4_start = builtin.truncate[u32](pool.fields.len())
    pool.fields.push(CbpirField { name_sym: s_cond, type_id: t_bool, align: 1, flags: 0 })
    pool.fields.push(CbpirField { name_sym: s_x, type_id: t_i64, align: 8, flags: 0 })
    let chan_div_es = pool.push_extra(CBPIR_XTAG_TYPE)?
    let _ = pool.push_extra(t_pair)?
    let _ = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(4)?

    let f4_inst_start = builtin.truncate[u32](pool.insts.len())
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_VAR, flags: 0, result_id: 0, type_id: t_bool,
        op0: s_cond, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_VAR, flags: 0, result_id: 1, type_id: t_i64,
        op0: s_x, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_IF_EXPR, flags: 0, result_id: 4, type_id: t_pair,
        op0: 0, op1: 1, op2: 2, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_CHANNEL_OP, flags: 0, result_id: 5, type_id: t_i64,
        op0: chan_div_es, op1: 4, op2: CBPIR_CHAN_PACK, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: 5, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    let f4_blk_start = builtin.truncate[u32](pool.blocks.len())
    let f4_b0 = pool.push_extra(6)?
    let f4_b1 = pool.push_extra(2)?
    let f4_b2 = pool.push_extra(3)?
    pool.blocks.push(CbpirBlock {
        insts_start: f4_b0, insts_len: 1, tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY,
    })
    pool.blocks.push(CbpirBlock {
        insts_start: f4_b1, insts_len: 1, tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: 0,
    })
    pool.blocks.push(CbpirBlock {
        insts_start: f4_b2, insts_len: 1, tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: 0,
    })
    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn_chan_div, link_sym: s_fn_chan_div, export_sym: CBPIR_NONE, ret_type: t_i64,
        params_start: p4_start, params_len: 2, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: 0, pod_index: 4, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 4, blocks_start: f4_blk_start, blocks_len: 3,
        insts_start: f4_inst_start, insts_len: 7,
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0,
        decl_span_id: CBPIR_NONE, entry_block: 0, reserved: 0,
    })

    // ------------------------------------------------------------------
    // Function 5: r37_box_free_diverging(cond: bool, x: i64) -> i64
    //   CBPIR_BOX_FREE whose operand is a both-branch-returning IF_EXPR.
    // ------------------------------------------------------------------
    let p5_start = builtin.truncate[u32](pool.fields.len())
    pool.fields.push(CbpirField { name_sym: s_cond, type_id: t_bool, align: 1, flags: 0 })
    pool.fields.push(CbpirField { name_sym: s_x, type_id: t_i64, align: 8, flags: 0 })
    let free_div_es = pool.push_extra(CBPIR_XTAG_VALUE)?
    let _ = pool.push_extra(4)?

    let f5_inst_start = builtin.truncate[u32](pool.insts.len())
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_VAR, flags: 0, result_id: 0, type_id: t_bool,
        op0: s_cond, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_VAR, flags: 0, result_id: 1, type_id: t_i64,
        op0: s_x, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_IF_EXPR, flags: 0, result_id: 4, type_id: t_i64,
        op0: 0, op1: 1, op2: 2, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_BOX_OP, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: free_div_es, op1: 2, op2: CBPIR_BOX_FREE, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    pool.insts.push(CbpirInst {
        opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void,
        op0: 1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE,
    })
    let f5_blk_start = builtin.truncate[u32](pool.blocks.len())
    let f5_b0 = pool.push_extra(5)?
    let _ = pool.push_extra(6)?
    let f5_b1 = pool.push_extra(2)?
    let f5_b2 = pool.push_extra(3)?
    pool.blocks.push(CbpirBlock {
        insts_start: f5_b0, insts_len: 2, tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY,
    })
    pool.blocks.push(CbpirBlock {
        insts_start: f5_b1, insts_len: 1, tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: 0,
    })
    pool.blocks.push(CbpirBlock {
        insts_start: f5_b2, insts_len: 1, tail_inst: CBPIR_NONE,
        cleanups_start: 0, cleanups_len: 0, flags: 0,
    })
    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn_free_div, link_sym: s_fn_free_div, export_sym: CBPIR_NONE, ret_type: t_i64,
        params_start: p5_start, params_len: 2, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: 0, pod_index: 5, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 5, blocks_start: f5_blk_start, blocks_len: 3,
        insts_start: f5_inst_start, insts_len: 7,
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0,
        decl_span_id: CBPIR_NONE, entry_block: 0, reserved: 0,
    })

    let blob = pool.serialize(0, CBPIR_NONE, CBPIR_NONE, false)?
    defer blob.drop()

    let rep = cbpir_verify(blob)?
    rep.destroy()

    let res_o0 = lil_lower_pir_blob_to_ll(blob, LilLowerOptions {
        target: LilTarget { kind: 1, triple: "", data_layout: "" },
        entry: false, line_tables: false, optimized: false, split_dwarf_name: "",
    })
    if res_o0.diagnostic != "" {
        return Err("O0 lowering/verifier failed: " + res_o0.diagnostic)
    }

    let res_o2 = lil_lower_pir_blob_to_ll(blob, LilLowerOptions {
        target: LilTarget { kind: 1, triple: "", data_layout: "" },
        entry: false, line_tables: false, optimized: true, split_dwarf_name: "",
    })
    if res_o2.diagnostic != "" {
        return Err("O2 lowering/verifier failed: " + res_o2.diagnostic)
    }

    return Ok(res_o0.ll + "\\n=== O2_IR ===\\n" + res_o2.ll)
}

fn main() -> i64 {
    let ll = build_and_lower() catch err {
        println(err)
        return 1
    }
    println(ll)
    return 0
}
"""


def _make_coro_defer_source(defer_count: int) -> str:
    defers = "\n".join(f"    defer {{ acc += 1 }}" for _ in range(defer_count))
    return f"""\
package r37_coro_defer_{defer_count}

extern "C" fn keel_coro_yield()

fn run_coro(mut acc: i64) {{
{defers}
    unsafe {{ keel_coro_yield() }}
}}

fn main() -> i64 {{
    let mut acc: i64 = 0
    run_coro(mut acc)
    assert_eq(acc, {defer_count})
    return 0
}}
"""


class CoroSafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-r37-coro-safety-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def _run_build(
        self,
        source: str,
        flags: tuple[str, ...],
        name: str = "prog",
        extra_env: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        case_dir = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=self.root))
        src = case_dir / "main.kova"
        src.write_text(source, encoding="utf-8")
        exe_name = f"{name}.exe" if os.name == "nt" else name
        exe = case_dir / exe_name
        cache = tempfile.mkdtemp(prefix="cache-", dir=case_dir)
        env = dict(
            os.environ,
            KEEL_SOURCE_ROOT=str(ROOT),
            KOVA_GLOBAL_CACHE_DIR=cache,
            KEEL_GLOBAL_CACHE_DIR=cache,
            KOVA_LOCAL_CACHE_DIR=cache,
            KEEL_LOCAL_CACHE_DIR=cache,
            KEEL_FRONTEND_CACHE="0",
            KEEL_CGU_CACHE="0",
            KEEL_CGU_COUNT="1",
        )
        if extra_env:
            env.update(extra_env)
        result = subprocess.run(
            [str(KOVA), "build", *flags, str(src), "-o", str(exe), f"--global-cache-dir={cache}"],
            capture_output=True,
            text=True,
            env=env,
            timeout=240,
        )
        return result, exe

    def _build_ok(
        self,
        source: str,
        flags: tuple[str, ...],
        name: str = "prog",
        extra_env: dict[str, str] | None = None,
    ) -> Path:
        result, exe = self._run_build(source, flags, name=name, extra_env=extra_env)
        self.assertEqual(
            result.returncode,
            0,
            f"flags={flags}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        return exe

    def _run_exe(self, exe: Path) -> str:
        run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}")
        return run.stdout.replace("\r\n", "\n")

    def _assert_malloc_null_trap_ir(self, fn_ir: str, fn_label: str) -> None:
        malloc_match = re.search(
            r"(?m)^\s*(%[^\s=]+)\s*=\s*(?:tail\s+)?call\b[^\n]*\bptr\s+@malloc\(",
            fn_ir,
        )
        self.assertIsNotNone(malloc_match, f"Expected @malloc call in {fn_label}:\n{fn_ir}")
        ptr_reg = malloc_match.group(1)

        icmp_match = re.search(
            rf"(?m)^\s*(%[^\s=]+)\s*=\s*icmp\s+(eq|ne)\s+ptr\s+{re.escape(ptr_reg)},\s*null\b",
            fn_ir,
        )
        self.assertIsNotNone(
            icmp_match,
            f"Expected null check on {ptr_reg} in {fn_label}:\n{fn_ir}",
        )
        cond_reg, pred = icmp_match.group(1), icmp_match.group(2)

        br_match = re.search(
            rf"(?m)^\s*br\s+i1\s+{re.escape(cond_reg)},\s*label\s+%([^,\s]+),\s*label\s+%([^,\s]+)",
            fn_ir,
        )
        self.assertIsNotNone(
            br_match,
            f"Expected conditional branch on {cond_reg} in {fn_label}:\n{fn_ir}",
        )
        if pred == "eq":
            trap_label, ok_label = br_match.group(1), br_match.group(2)
        else:
            ok_label, trap_label = br_match.group(1), br_match.group(2)

        # Ensure ptrtoint / store do not happen before the null branch.
        before_br = fn_ir[: br_match.start()]
        self.assertNotIn(
            f"ptrtoint ptr {ptr_reg}",
            before_br,
            f"Null pointer must not be converted to integer before trap check in {fn_label}:\n{fn_ir}",
        )
        self.assertNotRegex(
            before_br,
            rf"\bstore\b[^\n]*\bptr\s+{re.escape(ptr_reg)}\b",
            f"Store to malloc result must not occur before null check in {fn_label}:\n{fn_ir}",
        )

        # Trap block: triggers OOM trap via keel_trap_with_kind and unreachable; no load/store/ptrtoint.
        trap_body = extract_block_ir(fn_ir, trap_label)
        self.assertRegex(
            trap_body,
            r"(?:tail\s+)?call\s+void\s+@keel_trap_with_kind\(\s*i32\s+(?:noundef\s+)?0,",
            f"Expected keel_trap_with_kind OOM call in trap block of {fn_label}:\n{trap_body}",
        )
        self.assertIn("unreachable", trap_body, f"Expected unreachable in trap block of {fn_label}:\n{trap_body}")
        self.assertNotRegex(trap_body, r"\bstore\b", f"Trap block must not store in {fn_label}:\n{trap_body}")
        self.assertNotRegex(trap_body, r"\bload\b", f"Trap block must not load in {fn_label}:\n{trap_body}")
        self.assertNotIn("ptrtoint", trap_body, f"Trap block must not ptrtoint in {fn_label}:\n{trap_body}")

        # Non-null continuation block: stores value and converts pointer to integer handle.
        ok_body = extract_block_ir(fn_ir, ok_label)
        self.assertRegex(
            ok_body,
            rf"\bstore\b[^\n]*\bptr\s+{re.escape(ptr_reg)}\b",
            f"Expected store to {ptr_reg} in non-null branch of {fn_label}:\n{ok_body}",
        )
        self.assertRegex(
            ok_body,
            rf"\bptrtoint\s+ptr\s+{re.escape(ptr_reg)}\s+to\s+i64\b",
            f"Expected ptrtoint of {ptr_reg} in non-null branch of {fn_label}:\n{ok_body}",
        )

    def test_coro_cleanup_plan_capacity_and_all_kinds(self):
        exe = self._build_ok(
            CORO_PLAN_DRIVER,
            ("--backend=llvm", "--verify-llvm", "--opt=0", "--self-link"),
            name="coro_plan_driver",
        )
        out = self._run_exe(exe)
        self.assertIn("CORO_PLAN_OK", out)

    def test_coro_64_vs_65_defers_e2e_compile(self):
        flags = ("--backend=llvm", "--verify-llvm", "--opt=0", "--coro-mode=stackless")
        exe64 = self._build_ok(_make_coro_defer_source(64), flags, name="coro_64_defers")
        self._run_exe(exe64)

        res65, _ = self._run_build(_make_coro_defer_source(65), flags, name="coro_65_defers")
        self.assertNotEqual(
            res65.returncode,
            0,
            f"Expected compile error for 65 coroutine cleanup sites\nstdout:\n{res65.stdout}\nstderr:\n{res65.stderr}",
        )
        combined = res65.stdout + "\n" + res65.stderr
        self.assertIn(
            "exceeds maximum of 64 cleanup sites",
            combined,
            f"Expected stable cleanup-limit diagnostic, got:\n{combined}",
        )

    def test_box_alloc_and_boxed_chan_pack_oom_trap_ir_and_verifier(self):
        exe = self._build_ok(
            ALLOC_OOM_CBPIR_DRIVER,
            ("--backend=llvm", "--verify-llvm", "--opt=0", "--self-link"),
            name="alloc_oom_driver",
        )
        out = self._run_exe(exe)
        parts = out.split("\n=== O2_IR ===\n")
        self.assertEqual(len(parts), 2, f"Expected O0 and O2 IR separated by === O2_IR ===, got:\n{out[:500]}")
        ir_o0, ir_o2 = parts[0], parts[1]

        for opt_label, ir in (("O0", ir_o0), ("O2", ir_o2)):
            with self.subTest(opt=opt_label):
                fn_box = extract_function_ir(ir, "r37_box_alloc_i64")
                self._assert_malloc_null_trap_ir(fn_box, f"r37_box_alloc_i64 ({opt_label})")

                fn_chan_boxed = extract_function_ir(ir, "r37_chan_pack_boxed")
                self._assert_malloc_null_trap_ir(fn_chan_boxed, f"r37_chan_pack_boxed ({opt_label})")

                fn_chan_unboxed = extract_function_ir(ir, "r37_chan_pack_unboxed")
                self.assertNotIn("@malloc", fn_chan_unboxed, fn_chan_unboxed)
                self.assertNotIn("@keel_trap_with_kind", fn_chan_unboxed, fn_chan_unboxed)

                fn_box_div = extract_function_ir(ir, "r37_box_alloc_diverging")
                self.assertNotIn("@malloc", fn_box_div, fn_box_div)
                self.assertNotIn("@keel_trap_with_kind", fn_box_div, fn_box_div)

                fn_chan_div = extract_function_ir(ir, "r37_chan_pack_diverging")
                self.assertNotIn("@malloc", fn_chan_div, fn_chan_div)
                self.assertNotIn("@keel_trap_with_kind", fn_chan_div, fn_chan_div)

                fn_free_div = extract_function_ir(ir, "r37_box_free_diverging")
                self.assertNotIn("@free", fn_free_div, fn_free_div)


if __name__ == "__main__":
    unittest.main()
