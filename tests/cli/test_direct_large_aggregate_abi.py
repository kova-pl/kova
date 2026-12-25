"""Tests for stackless entry (`CBPIR_FN_SL_ENTRY`) large-aggregate ABI parity."""

import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


ABI_PLAN_TEST = r"""package direct_large_agg_abi_tests

import stage1.direct_aarch64.arm64_abi.{fn_uses_large_agg_abi, is_large_kova_agg}
import stage1.direct_common.direct_cbpir.{
    CbpirCursor, DIRECT_VTHREAD_ENTRY_NAME, direct_fn_uses_large_agg_abi,
    direct_is_large_kova_agg,
}
import stage1.direct_common.direct_types.{DirectAbi}
import stage1.direct_x86_64.x64_abi.{
    X64ArgLoc, X64CallPlan, X64PassMode, X64RetLoc, x64_assign_call_plan, x64_assign_func_plan,
}
import stage1.direct_x86_64.x64_isa.{
    X64Reg, reg_r8, reg_r9, reg_rax, reg_rcx, reg_rdi, reg_rdx, reg_rsi,
}
import stage1.pir.cbpir_format.{
    CBPIR_FN_COMPACT_RESULT, CBPIR_FN_EXTERN, CBPIR_FN_NO_SUSPEND, CBPIR_FN_SL_ENTRY, CBPIR_NONE,
    CBPIR_TY_I32, CBPIR_TY_I64, CBPIR_TY_PTR, CBPIR_TY_STRUCT, CbpirField, CbpirFuncDecl,
    CbpirInternPool, CbpirType,
}
import stage1.storage.vec.{DomainVec}

fn prim_type(kind: u8) -> CbpirType {
    return CbpirType {
        kind: kind,
        flags: 0,
        tag_bits: 0,
        align: 0,
        name_sym: CBPIR_NONE,
        pkg_fp_sym: CBPIR_NONE,
        first: CBPIR_NONE,
        second: CBPIR_NONE,
        extra_start: 0,
        extra_len: 0,
    }
}

fn make_i64_struct(pool: CbpirInternPool, name: String, t_i64: u32, count: i64) -> Result[u32, String] {
    let fstart = builtin.truncate[u32](pool.fields.len())
    for i in 0..count {
        pool.fields.push(CbpirField {
            name_sym: pool.intern_sym("f")?,
            type_id: t_i64,
            align: 8,
            flags: 0,
        })
    }
    let tid = builtin.truncate[u32](pool.types.len())
    pool.types.push(CbpirType {
        kind: CBPIR_TY_STRUCT,
        flags: 0,
        tag_bits: 0,
        align: 8,
        name_sym: pool.intern_sym(name)?,
        pkg_fp_sym: CBPIR_NONE,
        first: CBPIR_NONE,
        second: CBPIR_NONE,
        extra_start: fstart,
        extra_len: builtin.truncate[u32](count),
    })
    return Ok(tid)
}

fn add_func(pool: CbpirInternPool, name: String, ret_tid: u32,
            param_tids: DomainVec[u32], flags: u32) -> Result[u32, String] {
    let pstart = builtin.truncate[u32](pool.fields.len())
    for i in 0..param_tids.len() {
        pool.fields.push(CbpirField {
            name_sym: pool.intern_sym("p")?,
            type_id: param_tids.index_get(i),
            align: 8,
            flags: 0,
        })
    }
    let sym = pool.intern_sym(name)?
    let fid = builtin.truncate[u32](pool.funcs.len())
    pool.funcs.push(CbpirFuncDecl {
        name_sym: sym,
        link_sym: sym,
        export_sym: CBPIR_NONE,
        ret_type: ret_tid,
        params_start: pstart,
        params_len: builtin.truncate[u32](param_tids.len()),
        decl_span: CBPIR_NONE,
        tls_dtor_fn: CBPIR_NONE,
        flags: flags,
        pod_index: CBPIR_NONE,
        effect_mask: 0,
    })
    return Ok(fid)
}

fn assert_indirect_reg(loc: X64ArgLoc, expected: X64Reg) {
    match loc {
        X64ArgLoc.IndirectReg(r) => { assert_eq(r.raw, expected.raw) },
        _ => { assert(false) },
    }
}

fn assert_gpr_arg(loc: X64ArgLoc, expected: X64Reg) {
    match loc {
        X64ArgLoc.Gpr(r) => { assert_eq(r.raw, expected.raw) },
        _ => { assert(false) },
    }
}

fn assert_gpr_pair_arg(loc: X64ArgLoc, lo: X64Reg, hi: X64Reg) {
    match loc {
        X64ArgLoc.GprPair(r0, r1) => {
            assert_eq(r0.raw, lo.raw)
            assert_eq(r1.raw, hi.raw)
        },
        _ => { assert(false) },
    }
}

fn assert_stack_byval(loc: X64ArgLoc, expected_size: i64) {
    match loc {
        X64ArgLoc.StackByVal(_, size, _) => { assert_eq(size, expected_size) },
        _ => { assert(false) },
    }
}

fn assert_sret_reg(loc: X64RetLoc, expected: X64Reg) {
    match loc {
        X64RetLoc.Sret(r) => { assert_eq(r.raw, expected.raw) },
        _ => { assert(false) },
    }
}

fn assert_plans_match(a: X64CallPlan, b: X64CallPlan) {
    assert_eq(a.has_sret, b.has_sret)
    assert_eq(a.outgoing_stack_bytes, b.outgoing_stack_bytes)
    assert_eq(a.param_locs.len(), b.param_locs.len())
    match a.ret_loc {
        X64RetLoc.Sret(ra) => {
            match b.ret_loc {
                X64RetLoc.Sret(rb) => { assert_eq(ra.raw, rb.raw) },
                _ => { assert(false) },
            }
        },
        X64RetLoc.Gpr(ra) => {
            match b.ret_loc {
                X64RetLoc.Gpr(rb) => { assert_eq(ra.raw, rb.raw) },
                _ => { assert(false) },
            }
        },
        X64RetLoc.GprPair(ra0, ra1) => {
            match b.ret_loc {
                X64RetLoc.GprPair(rb0, rb1) => {
                    assert_eq(ra0.raw, rb0.raw)
                    assert_eq(ra1.raw, rb1.raw)
                },
                _ => { assert(false) },
            }
        },
        _ => {},
    }
    for i in 0..a.param_locs.len() {
        let pa = a.param_locs.index_get(i)
        let pb = b.param_locs.index_get(i)
        match pa {
            X64ArgLoc.Gpr(ra) => { assert_gpr_arg(pb, ra) },
            X64ArgLoc.IndirectReg(ra) => { assert_indirect_reg(pb, ra) },
            X64ArgLoc.GprPair(ra0, ra1) => { assert_gpr_pair_arg(pb, ra0, ra1) },
            X64ArgLoc.StackByVal(_, sz, _) => { assert_stack_byval(pb, sz) },
            _ => {},
        }
    }
}

@test("stackless entries use large-aggregate ABI across direct x86_64 and AArch64")
fn test_stackless_entry_large_agg_abi_parity() -> Result[void, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()

    let t_i32 = builtin.truncate[u32](pool.types.len())
    pool.types.push(prim_type(CBPIR_TY_I32))
    let t_i64 = builtin.truncate[u32](pool.types.len())
    pool.types.push(prim_type(CBPIR_TY_I64))
    let t_ptr = builtin.truncate[u32](pool.types.len())
    pool.types.push(prim_type(CBPIR_TY_PTR))

    let t_big = make_i64_struct(pool, "BigAgg", t_i64, 9)?      // 72B (> 64B)
    let t_exact64 = make_i64_struct(pool, "Exact64", t_i64, 8)? // 64B (== 64B)
    let t_small = make_i64_struct(pool, "SmallAgg", t_i64, 2)?  // 16B (<= 64B)

    // $sl_init(ctx: *void, big: BigAgg, out: *void) -> *void
    let p_sl_init = DomainVec[u32].new()
    defer p_sl_init.drop()
    p_sl_init.push(t_ptr)
    p_sl_init.push(t_big)
    p_sl_init.push(t_ptr)
    let f_sl_init = add_func(pool, "worker$sl_init", t_ptr, p_sl_init, CBPIR_FN_SL_ENTRY | CBPIR_FN_NO_SUSPEND)?
    let f_sl_init_imp = add_func(
        pool, "imported$sl_init", t_ptr, p_sl_init,
        CBPIR_FN_EXTERN | CBPIR_FN_SL_ENTRY | CBPIR_FN_NO_SUSPEND,
    )?

    // $sl_resume(ctx: *void, frame: *void, big: BigAgg) -> BigAgg
    let p_sl_resume = DomainVec[u32].new()
    defer p_sl_resume.drop()
    p_sl_resume.push(t_ptr)
    p_sl_resume.push(t_ptr)
    p_sl_resume.push(t_big)
    let f_sl_resume = add_func(pool, "worker$sl_resume", t_big, p_sl_resume, CBPIR_FN_SL_ENTRY | CBPIR_FN_NO_SUSPEND)?

    // $sl_sync_thunk(env: *void, ctx: *void, big: BigAgg, out: *void) -> BigAgg
    let p_sl_thunk = DomainVec[u32].new()
    defer p_sl_thunk.drop()
    p_sl_thunk.push(t_ptr)
    p_sl_thunk.push(t_ptr)
    p_sl_thunk.push(t_big)
    p_sl_thunk.push(t_ptr)
    let f_sl_thunk = add_func(pool, "worker$sl_sync_thunk", t_big, p_sl_thunk, CBPIR_FN_SL_ENTRY | CBPIR_FN_NO_SUSPEND)?

    // Small & 64B boundary on stackless entry
    let p_small = DomainVec[u32].new()
    defer p_small.drop()
    p_small.push(t_small)
    let f_sl_small = add_func(pool, "small$sl_init", t_small, p_small, CBPIR_FN_SL_ENTRY | CBPIR_FN_NO_SUSPEND)?

    let p_exact64 = DomainVec[u32].new()
    defer p_exact64.drop()
    p_exact64.push(t_exact64)
    let f_sl_exact64 = add_func(pool, "exact64$sl_sync_thunk", t_i32, p_exact64, CBPIR_FN_SL_ENTRY | CBPIR_FN_NO_SUSPEND)?

    // Preserved exclusions: extern, compact result, main, vthread entry
    let p_big_only = DomainVec[u32].new()
    defer p_big_only.drop()
    p_big_only.push(t_big)
    let f_extern = add_func(pool, "c_extern_big", t_big, p_big_only, CBPIR_FN_EXTERN)?
    let f_compact = add_func(pool, "compact_res_fn", t_big, p_big_only, CBPIR_FN_COMPACT_RESULT)?
    let f_compact_sl = add_func(pool, "compact$sl_init", t_big, p_big_only, CBPIR_FN_SL_ENTRY | CBPIR_FN_COMPACT_RESULT)?
    let f_main = add_func(pool, "main", t_i32, p_big_only, 0)?
    let f_vthread = add_func(pool, DIRECT_VTHREAD_ENTRY_NAME, t_i32, p_big_only, 0)?

    let blob = pool.serialize(0, CBPIR_NONE, CBPIR_NONE, false)?
    defer blob.drop()
    let addr = unsafe { builtin.lossy_to[i64](builtin.addr(blob.as_mut_ptr())) }
    let cur = CbpirCursor.open_raw(addr, blob.len()) catch err { return Err(err.message()) }

    // 1. Threshold check: >64B only across SysV, Win64, and AArch64.
    assert(direct_is_large_kova_agg(cur, t_big, DirectAbi.SysVAmd64) catch err { return Err(err.message()) })
    assert(direct_is_large_kova_agg(cur, t_big, DirectAbi.Win64) catch err { return Err(err.message()) })
    assert(is_large_kova_agg(cur, t_big) catch err { return Err(err.message()) })
    assert(!(direct_is_large_kova_agg(cur, t_exact64, DirectAbi.SysVAmd64) catch err { return Err(err.message()) }))
    assert(!(is_large_kova_agg(cur, t_exact64) catch err { return Err(err.message()) }))
    assert(!(direct_is_large_kova_agg(cur, t_small, DirectAbi.SysVAmd64) catch err { return Err(err.message()) }))
    assert(!(is_large_kova_agg(cur, t_small) catch err { return Err(err.message()) }))

    // 2. Eligibility predicate parity between direct_common and AArch64.
    let fd_init = cur.func_row(builtin.to[i64](f_sl_init)) catch err { return Err(err.message()) }
    let fd_init_imp = cur.func_row(builtin.to[i64](f_sl_init_imp)) catch err { return Err(err.message()) }
    let fd_resume = cur.func_row(builtin.to[i64](f_sl_resume)) catch err { return Err(err.message()) }
    let fd_thunk = cur.func_row(builtin.to[i64](f_sl_thunk)) catch err { return Err(err.message()) }
    let fd_small = cur.func_row(builtin.to[i64](f_sl_small)) catch err { return Err(err.message()) }
    let fd_exact64 = cur.func_row(builtin.to[i64](f_sl_exact64)) catch err { return Err(err.message()) }
    let fd_extern = cur.func_row(builtin.to[i64](f_extern)) catch err { return Err(err.message()) }
    let fd_compact = cur.func_row(builtin.to[i64](f_compact)) catch err { return Err(err.message()) }
    let fd_compact_sl = cur.func_row(builtin.to[i64](f_compact_sl)) catch err { return Err(err.message()) }
    let fd_main = cur.func_row(builtin.to[i64](f_main)) catch err { return Err(err.message()) }
    let fd_vthread = cur.func_row(builtin.to[i64](f_vthread)) catch err { return Err(err.message()) }

    assert(direct_fn_uses_large_agg_abi(cur, fd_init) catch err { return Err(err.message()) })
    assert(fn_uses_large_agg_abi(cur, fd_init) catch err { return Err(err.message()) })
    assert(direct_fn_uses_large_agg_abi(cur, fd_init_imp) catch err { return Err(err.message()) })
    assert(fn_uses_large_agg_abi(cur, fd_init_imp) catch err { return Err(err.message()) })
    assert(direct_fn_uses_large_agg_abi(cur, fd_resume) catch err { return Err(err.message()) })
    assert(fn_uses_large_agg_abi(cur, fd_resume) catch err { return Err(err.message()) })
    assert(direct_fn_uses_large_agg_abi(cur, fd_thunk) catch err { return Err(err.message()) })
    assert(fn_uses_large_agg_abi(cur, fd_thunk) catch err { return Err(err.message()) })

    assert(!(direct_fn_uses_large_agg_abi(cur, fd_extern) catch err { return Err(err.message()) }))
    assert(!(fn_uses_large_agg_abi(cur, fd_extern) catch err { return Err(err.message()) }))
    assert(!(direct_fn_uses_large_agg_abi(cur, fd_compact) catch err { return Err(err.message()) }))
    assert(!(fn_uses_large_agg_abi(cur, fd_compact) catch err { return Err(err.message()) }))
    assert(!(direct_fn_uses_large_agg_abi(cur, fd_compact_sl) catch err { return Err(err.message()) }))
    assert(!(fn_uses_large_agg_abi(cur, fd_compact_sl) catch err { return Err(err.message()) }))
    assert(!(direct_fn_uses_large_agg_abi(cur, fd_main) catch err { return Err(err.message()) }))
    assert(!(direct_fn_uses_large_agg_abi(cur, fd_vthread) catch err { return Err(err.message()) }))

    // 3. $sl_init (local + imported): BigAgg param passed as IndirectReg, matching indirect fnptr call.
    let plan_init_sysv = x64_assign_func_plan(cur, DirectAbi.SysVAmd64, fd_init) catch err { return Err(err.message()) }
    defer plan_init_sysv.destroy()
    let plan_init_imp_sysv = x64_assign_func_plan(cur, DirectAbi.SysVAmd64, fd_init_imp) catch err { return Err(err.message()) }
    defer plan_init_imp_sysv.destroy()
    let plan_init_indirect_sysv = x64_assign_call_plan(cur, DirectAbi.SysVAmd64, p_sl_init, t_ptr, true) catch err { return Err(err.message()) }
    defer plan_init_indirect_sysv.destroy()
    assert(!plan_init_sysv.has_sret)
    assert_gpr_arg(plan_init_sysv.param_locs.index_get(0), reg_rdi())
    assert_indirect_reg(plan_init_sysv.param_locs.index_get(1), reg_rsi())
    assert_gpr_arg(plan_init_sysv.param_locs.index_get(2), reg_rdx())
    assert_plans_match(plan_init_sysv, plan_init_imp_sysv)
    assert_plans_match(plan_init_sysv, plan_init_indirect_sysv)

    let plan_init_win = x64_assign_func_plan(cur, DirectAbi.Win64, fd_init) catch err { return Err(err.message()) }
    defer plan_init_win.destroy()
    let plan_init_indirect_win = x64_assign_call_plan(cur, DirectAbi.Win64, p_sl_init, t_ptr, true) catch err { return Err(err.message()) }
    defer plan_init_indirect_win.destroy()
    assert_gpr_arg(plan_init_win.param_locs.index_get(0), reg_rcx())
    assert_indirect_reg(plan_init_win.param_locs.index_get(1), reg_rdx())
    assert_gpr_arg(plan_init_win.param_locs.index_get(2), reg_r8())
    assert_plans_match(plan_init_win, plan_init_indirect_win)

    // 4. $sl_resume: BigAgg return uses sret (RDI/RCX) and BigAgg param uses IndirectReg, matching indirect fnptr call.
    let plan_res_sysv = x64_assign_func_plan(cur, DirectAbi.SysVAmd64, fd_resume) catch err { return Err(err.message()) }
    defer plan_res_sysv.destroy()
    let plan_res_indirect_sysv = x64_assign_call_plan(cur, DirectAbi.SysVAmd64, p_sl_resume, t_big, true) catch err { return Err(err.message()) }
    defer plan_res_indirect_sysv.destroy()
    assert(plan_res_sysv.has_sret)
    assert_sret_reg(plan_res_sysv.ret_loc, reg_rdi())
    assert_gpr_arg(plan_res_sysv.param_locs.index_get(0), reg_rsi())
    assert_gpr_arg(plan_res_sysv.param_locs.index_get(1), reg_rdx())
    assert_indirect_reg(plan_res_sysv.param_locs.index_get(2), reg_rcx())
    assert_plans_match(plan_res_sysv, plan_res_indirect_sysv)

    let plan_res_win = x64_assign_func_plan(cur, DirectAbi.Win64, fd_resume) catch err { return Err(err.message()) }
    defer plan_res_win.destroy()
    let plan_res_indirect_win = x64_assign_call_plan(cur, DirectAbi.Win64, p_sl_resume, t_big, true) catch err { return Err(err.message()) }
    defer plan_res_indirect_win.destroy()
    assert(plan_res_win.has_sret)
    assert_sret_reg(plan_res_win.ret_loc, reg_rcx())
    assert_gpr_arg(plan_res_win.param_locs.index_get(0), reg_rdx())
    assert_gpr_arg(plan_res_win.param_locs.index_get(1), reg_r8())
    assert_indirect_reg(plan_res_win.param_locs.index_get(2), reg_r9())
    assert_plans_match(plan_res_win, plan_res_indirect_win)

    // 5. $sl_sync_thunk: BigAgg return (sret) + BigAgg param (IndirectReg), matching indirect fnptr call.
    let plan_thunk_sysv = x64_assign_func_plan(cur, DirectAbi.SysVAmd64, fd_thunk) catch err { return Err(err.message()) }
    defer plan_thunk_sysv.destroy()
    let plan_thunk_indirect_sysv = x64_assign_call_plan(cur, DirectAbi.SysVAmd64, p_sl_thunk, t_big, true) catch err { return Err(err.message()) }
    defer plan_thunk_indirect_sysv.destroy()
    assert(plan_thunk_sysv.has_sret)
    assert_sret_reg(plan_thunk_sysv.ret_loc, reg_rdi())
    assert_gpr_arg(plan_thunk_sysv.param_locs.index_get(0), reg_rsi())
    assert_gpr_arg(plan_thunk_sysv.param_locs.index_get(1), reg_rdx())
    assert_indirect_reg(plan_thunk_sysv.param_locs.index_get(2), reg_rcx())
    assert_gpr_arg(plan_thunk_sysv.param_locs.index_get(3), reg_r8())
    assert_plans_match(plan_thunk_sysv, plan_thunk_indirect_sysv)

    // 6. Small aggregate (16B) and 64B boundary remain unchanged.
    let plan_small_sysv = x64_assign_func_plan(cur, DirectAbi.SysVAmd64, fd_small) catch err { return Err(err.message()) }
    defer plan_small_sysv.destroy()
    assert(!plan_small_sysv.has_sret)
    assert_gpr_pair_arg(plan_small_sysv.param_locs.index_get(0), reg_rdi(), reg_rsi())
    match plan_small_sysv.ret_loc {
        X64RetLoc.GprPair(r0, r1) => {
            assert_eq(r0.raw, reg_rax().raw)
            assert_eq(r1.raw, reg_rdx().raw)
        },
        _ => { assert(false) },
    }

    let plan_exact64_sysv = x64_assign_func_plan(cur, DirectAbi.SysVAmd64, fd_exact64) catch err { return Err(err.message()) }
    defer plan_exact64_sysv.destroy()
    assert_stack_byval(plan_exact64_sysv.param_locs.index_get(0), 64)

    // 7. Pure extern C function keeps SysV StackByVal (not Kova IndirectReg).
    let plan_ext_sysv = x64_assign_func_plan(cur, DirectAbi.SysVAmd64, fd_extern) catch err { return Err(err.message()) }
    defer plan_ext_sysv.destroy()
    assert(plan_ext_sysv.has_sret)
    assert_stack_byval(plan_ext_sysv.param_locs.index_get(0), 72)

    return Ok(void)
}
"""


E2E_STACKLESS_TEST = r"""package stackless_large_agg_e2e_tests

import std.sync.{Channel}

fn suspend_point() {
    let ch = Channel[i64].new(1)
    let _ = ch.send(1)
    ch.destroy()
}

struct BigAgg {
    a: i64,
    b: i64,
    c: i64,
    d: i64,
    e: i64,
    f: i64,
    g: i64,
    h: i64,
    i: i64,
}

struct SmallAgg {
    x: i64,
    y: i64,
}

fn make_big(base: i64) -> BigAgg {
    return BigAgg {
        a: base + 1,
        b: base + 2,
        c: base + 3,
        d: base + 4,
        e: base + 5,
        f: base + 6,
        g: base + 7,
        h: base + 8,
        i: base + 9,
    }
}

fn sum_big(v: BigAgg) -> i64 {
    return v.a + v.b + v.c + v.d + v.e + v.f + v.g + v.h + v.i
}

// Suspending function taking and returning a >64B aggregate ($sl_init + $sl_resume).
fn suspend_transform_big(input: BigAgg, do_yield: bool) -> BigAgg {
    if do_yield { suspend_point() }
    return BigAgg {
        a: input.a * 2,
        b: input.b * 2,
        c: input.c * 2,
        d: input.d * 2,
        e: input.e * 2,
        f: input.f * 2,
        g: input.g * 2,
        h: input.h * 2,
        i: input.i * 2,
    }
}

// @no_suspend function coerced to a suspend-capable fn pointer ($sl_sync_thunk).
@no_suspend
fn sync_transform_big(input: BigAgg, do_yield: bool) -> BigAgg {
    let _ = do_yield
    return BigAgg {
        a: input.a + 10,
        b: input.b + 10,
        c: input.c + 10,
        d: input.d + 10,
        e: input.e + 10,
        f: input.f + 10,
        g: input.g + 10,
        h: input.h + 10,
        i: input.i + 10,
    }
}

fn suspend_small(s: SmallAgg, do_yield: bool) -> SmallAgg {
    if do_yield { suspend_point() }
    return SmallAgg { x: s.x + 3, y: s.y + 4 }
}

@no_suspend
fn compact_ok(v: i64) -> Result[i64, i64] {
    if v < 0 { return Err(-v) }
    return Ok(v + 5)
}

fn call_big_fn(f: fn(BigAgg, bool) -> BigAgg, v: BigAgg, do_yield: bool) -> BigAgg {
    return f(v, do_yield)
}

@test("stackless $sl_init, $sl_resume, and $sl_sync_thunk preserve >64B aggregate ABI")
fn test_stackless_large_agg_direct_and_indirect() -> Result[void, String] {
    let base = make_big(10) // sum = 9*10 + 45 = 135

    // Direct call into suspending function ($sl_init / $sl_resume), both non-suspending and suspending paths.
    let direct_out = suspend_transform_big(base, false)
    assert_eq(sum_big(direct_out), 270)
    assert_eq(direct_out.a, 22)
    assert_eq(direct_out.i, 38)
    let direct_yield_out = suspend_transform_big(base, true)
    assert_eq(sum_big(direct_yield_out), 270)
    assert_eq(direct_yield_out.a, 22)
    assert_eq(direct_yield_out.i, 38)

    // Indirect function-pointer call into suspending function ($sl_init / $sl_resume).
    let f_susp: fn(BigAgg, bool) -> BigAgg = |x, y| suspend_transform_big(x, y)
    let indirect_susp_out = call_big_fn(f_susp, base, false)
    assert_eq(sum_big(indirect_susp_out), 270)
    assert_eq(indirect_susp_out.a, 22)
    assert_eq(indirect_susp_out.i, 38)
    let indirect_susp_yield_out = call_big_fn(f_susp, base, true)
    assert_eq(sum_big(indirect_susp_yield_out), 270)
    assert_eq(indirect_susp_yield_out.a, 22)
    assert_eq(indirect_susp_yield_out.i, 38)

    // Indirect function-pointer call into @no_suspend coerced to fn(BigAgg) -> BigAgg ($sl_sync_thunk).
    let f_sync: fn(BigAgg, bool) -> BigAgg = sync_transform_big
    let indirect_sync_out = call_big_fn(f_sync, base, false)
    assert_eq(sum_big(indirect_sync_out), 225)
    assert_eq(indirect_sync_out.a, 21)
    assert_eq(indirect_sync_out.i, 29)

    // Small aggregate and compact Result remain unchanged.
    let sm = suspend_small(SmallAgg { x: 10, y: 20 }, false)
    assert_eq(sm.x, 13)
    assert_eq(sm.y, 24)
    let sm_yield = suspend_small(SmallAgg { x: 10, y: 20 }, true)
    assert_eq(sm_yield.x, 13)
    assert_eq(sm_yield.y, 24)
    let ok_val = compact_ok(7) catch { return Err("expected Ok") }
    assert_eq(ok_val, 12)
    let err_val = match compact_ok(-9) {
        Ok(_) => -1,
        Err(e) => e,
    }
    assert_eq(err_val, 9)

    return Ok(void)
}
"""


def resolve_kova_bin() -> Path:
    suffix = ".exe" if os.name == "nt" else ""
    default = ROOT / "build" / f"kova{suffix}"
    return Path(os.environ.get("KOVA_BIN", default)).resolve(strict=True)


class DirectLargeAggregateAbiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compiler = resolve_kova_bin()
        cls.tmp = tempfile.TemporaryDirectory(prefix="kova-direct-large-agg-")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.directory = Path(cls.tmp.name).resolve()
        cls.env = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"))

    def run_kova_test(
        self,
        filename: str,
        source: str,
        extra_args: tuple[str, ...] = (),
        extra_env: dict[str, str] | None = None,
    ) -> str:
        path = self.directory / filename
        path.write_text(source)
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        cmd = [str(self.compiler), "test", "--coro-mode=stackless", *extra_args, str(path)]
        result = subprocess.run(
            cmd,
            cwd=self.directory,
            env=env,
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
        )
        if result.returncode != 0:
            raise AssertionError(
                f"kova test {filename} ({' '.join(cmd)}) exited {result.returncode}\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
        return result.stdout + result.stderr

    def test_direct_x86_64_and_aarch64_stackless_entry_abi_plans(self):
        output = self.run_kova_test("test_abi_plans.kova", ABI_PLAN_TEST)
        self.assertIn("[PASS] test_stackless_entry_large_agg_abi_parity", output)

    def test_end_to_end_stackless_large_aggregate_and_indirect_fnptr(self):
        output = self.run_kova_test("test_stackless_e2e.kova", E2E_STACKLESS_TEST)
        self.assertIn("[PASS] test_stackless_large_agg_direct_and_indirect", output)
        if sys.platform == "darwin" and platform.machine().lower() in ("arm64", "aarch64"):
            direct_output = self.run_kova_test(
                "test_stackless_e2e_direct.kova",
                E2E_STACKLESS_TEST,
                extra_args=("--backend=direct-strict",),
                extra_env={"KOVA_DIRECT_TRACE": "1", "KOVA_NO_CACHE": "1"},
            )
            self.assertIn("[PASS] test_stackless_large_agg_direct_and_indirect", direct_output)
            self.assertIn("backend=direct-aarch64", direct_output)


if __name__ == "__main__":
    unittest.main()
