"""Deadline observation cannot transfer a structured loan out of its scope."""

import pytest


SCOPE = """import std.task.{TaskMgr, CleanupDrain, scope, with_cancel_shield}
import std.time.{Deadline, Duration}
import std.sync.{Completion}

fn main() -> i64 {
    let workers = TaskMgr.isolated(2, 2)
    defer workers.destroy()
    let ready = Completion.create()
    defer ready.destroy()
    let release = Completion.create()
    defer release.destroy()
    let values: [2]i64 = [20, 22]
    let view = values[..]
    let outcome = scope[i64](workers, Deadline.none(), |group| {
        assert(group.spawn(move || {
            defer { println("child cleanup") }
            with_cancel_shield[void](Duration.from_ms(5000), || {
                ready.complete()
                assert(release.wait().is_ok())
                println(f"last read {view[0] + view[1]}")
            })
        }).is_ok())
        assert(ready.wait().is_ok())
        group.cancel()
        group.cancel()
        assert(workers.drain_until(Deadline.after(Duration.zero())) == Ok(CleanupDrain.Pending))
        assert(!group.poll())
        println("still pending")
        release.complete()
        return 1
    })
    assert(outcome.is_err())
    println("scope returned")
    assert(workers.drain_until(Deadline.none()) == Ok(CleanupDrain.Drained))
    return 42
}
"""


@pytest.mark.parametrize("opt", [0, 2])
def test_pending_does_not_release_a_loan(kova, opt):
    source = kova.source("pending.kova", SCOPE)
    result = kova.run("run", source, f"--opt={opt}", "--verify-llvm", status=42)
    assert result.stdout.splitlines() == [b"still pending", b"last read 42",
                                         b"child cleanup", b"scope returned"]


def test_ordinary_manager_cannot_take_a_loan(kova):
    source = kova.source("escape.kova", SCOPE.replace("group.spawn", "workers.spawn"))
    assert any(d["code"] == "E0712" for d in kova.diagnostics(source))
    assert b"E0712" in kova.run("build", source, status=1).stderr


def test_failure_report_and_drain_results_are_must_use(kova):
    source = kova.source("discard.kova", """import std.task.{TaskMgr}
import std.time.{Deadline}
fn main() {
    let manager = TaskMgr.local(1)
    manager.report_cleanup_failure(47)
    manager.drain_until(Deadline.none())
    manager.destroy_checked()
}
""")
    assert [d["line"] for d in kova.diagnostics(source) if d["code"] == "E0711"] == [5, 6, 7]


@pytest.mark.parametrize("opt", [0, 2])
def test_cleanup_report_can_run_in_stackless_task(kova, opt):
    source = kova.source("report.kova", """import std.task.{TaskMgr, DrainErr}
import std.time.{Deadline}

extern "C" fn keel_coro_yield()
extern "C" fn keel_sl_stats_spawned() -> i64

fn signal(manager: TaskMgr) {
    unsafe { keel_coro_yield() }
    assert(manager.report_cleanup_failure(42).is_ok())
}

fn main() {
    let manager = TaskMgr.isolated(2, 1)
    assert(manager.spawn(move || { signal(manager) }).is_ok())
    assert(manager.drain_until(Deadline.none()) == Err(DrainErr.Failed(42)))
    manager.destroy()
    assert_eq(unsafe { keel_sl_stats_spawned() }, 1)
}
""")
    kova.run("run", source, f"--opt={opt}", "--verify-llvm", "--coro-mode=stackless")


@pytest.mark.parametrize("opt", [0, 2])
def test_stackless_suspending_defer_preserves_errdefer_flag(kova, opt):
    source = kova.source("defer_errdefer_susp.kova", """import std.task.{TaskMgr}
import std.time.{Deadline}

extern "C" fn keel_coro_yield()

fn defer_errdefer_case(fail: bool, mut log: [4]i64, mut n: i64) -> Result[i64, i64] {
    errdefer {
        log[n] = 99
        n += 1
    }
    defer {
        unsafe { keel_coro_yield() }
        log[n] = 10
        n += 1
    }
    unsafe { keel_coro_yield() }
    if fail {
        return Err(7)
    }
    return Ok(42)
}

fn run_cases() {
    let mut log_ok: [4]i64 = [0, 0, 0, 0]
    let mut n_ok: i64 = 0
    assert_eq(defer_errdefer_case(false, mut log_ok, mut n_ok), Ok(42))
    assert_eq(n_ok, 1)
    assert_eq(log_ok[0], 10)

    let mut log_err: [4]i64 = [0, 0, 0, 0]
    let mut n_err: i64 = 0
    assert_eq(defer_errdefer_case(true, mut log_err, mut n_err), Err(7))
    assert_eq(n_err, 2)
    assert_eq(log_err[0], 10)
    assert_eq(log_err[1], 99)
}

fn main() {
    let mgr = TaskMgr.isolated(2, 0)
    defer mgr.destroy()
    assert(mgr.spawn(move || { run_cases() }).is_ok())
    assert(mgr.join(Deadline.none()))
}
""")
    kova.run("run", source, f"--opt={opt}", "--verify-llvm", "--coro-mode=stackless")


@pytest.mark.parametrize("opt", [0, 2])
def test_stackless_try_suspending_hook_extracts_original_result(kova, opt):
    source = kova.source("try_susp_hook.kova", """import std.task.{TaskMgr}
import std.time.{Deadline}

extern "C" fn keel_coro_yield()

fn may_fail(fail: bool) -> Result[i64, i64] {
    unsafe { keel_coro_yield() }
    if fail { return Err(77) }
    return Ok(10)
}

fn try_with_susp_defer(fail: bool, mut ran: i64) -> Result[i64, i64] {
    errdefer {
        unsafe { keel_coro_yield() }
        ran += 10
    }
    defer {
        unsafe { keel_coro_yield() }
        ran += 1
    }
    let v = may_fail(fail)?
    return Ok(v + 1)
}

fn run_cases() {
    let mut ran_err: i64 = 0
    assert_eq(try_with_susp_defer(true, mut ran_err), Err(77))
    assert_eq(ran_err, 11)

    let mut ran_ok: i64 = 0
    assert_eq(try_with_susp_defer(false, mut ran_ok), Ok(11))
    assert_eq(ran_ok, 1)
}

fn main() {
    let mgr = TaskMgr.isolated(2, 0)
    defer mgr.destroy()
    assert(mgr.spawn(move || { run_cases() }).is_ok())
    assert(mgr.join(Deadline.none()))
}
""")
    kova.run("run", source, f"--opt={opt}", "--verify-llvm", "--coro-mode=stackless")


def test_stackless_raw_ssa_phi_branch_merge_and_critical_edge(kova):
    source = kova.source("raw_ssa_phi.kova", """import stage1.pir.cbpir_format.{
    CBPIR_BLKF_ENTRY, CBPIR_CONST_INT, CBPIR_FN_MAY_SUSPEND, CBPIR_MOD_CORO_SPLIT_DONE,
    CBPIR_MOD_HAS_CORO, CBPIR_NONE, CBPIR_OP_ADD, CBPIR_OP_BRANCH, CBPIR_OP_CONST,
    CBPIR_OP_EQ, CBPIR_OP_JUMP, CBPIR_OP_PHI, CBPIR_OP_RETURN, CBPIR_OP_SUSPEND_YIELD,
    CBPIR_TY_BOOL, CBPIR_TY_I64, CBPIR_TY_VOID,
    CbpirBlock, CbpirFuncDecl, CbpirInst, CbpirInternPool, CbpirPod, CbpirType,
    cbpir_validate_blob,
}
import stage1.pir.cbpir_verify.{cbpir_verify}
import stage1.pir.pir_coro_split.{pir_coro_split_blob}

fn prim_ty(kind: u8) -> CbpirType {
    return CbpirType {
        kind: kind, flags: 0, tag_bits: 0, align: 0,
        name_sym: CBPIR_NONE, pkg_fp_sym: CBPIR_NONE,
        first: CBPIR_NONE, second: CBPIR_NONE, extra_start: 0, extra_len: 0,
    }
}

fn verify_raw_ssa_phi_split() -> Result[void, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()

    let t_void = pool.intern_type("void", prim_ty(CBPIR_TY_VOID))?
    let t_bool = pool.intern_type("bool", prim_ty(CBPIR_TY_BOOL))?
    let t_i64 = pool.intern_type("i64", prim_ty(CBPIR_TY_I64))?
    let s_fn = pool.intern_sym("raw_ssa_phi_coro")?
    let c0 = pool.intern_const_scalar(0, CBPIR_CONST_INT, t_i64)?
    let c1 = pool.intern_const_scalar(1, CBPIR_CONST_INT, t_i64)?
    let c10 = pool.intern_const_scalar(10, CBPIR_CONST_INT, t_i64)?
    let c20 = pool.intern_const_scalar(20, CBPIR_CONST_INT, t_i64)?

    // Block 0 (entry) branches to Block 1 (then) or directly to Block 2 (merge, critical edge).
    // Block 2 defines two PHIs with swapped incoming values from Block 0 vs Block 1
    // (CBPIR PHI extra_u32 encodes untagged (pred_blk, val_id) pairs),
    // suspends across a yield, then reads both PHIs.
    let phi1_es = pool.push_extra(0)?; let _ = pool.push_extra(3)?
    let _ = pool.push_extra(1)?; let _ = pool.push_extra(4)?

    let phi2_es = pool.push_extra(0)?; let _ = pool.push_extra(4)?
    let _ = pool.push_extra(1)?; let _ = pool.push_extra(3)?

    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 0, type_id: t_i64, op0: c0, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 1, type_id: t_i64, op0: c1, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_EQ, flags: 0, result_id: 2, type_id: t_bool, op0: 0, op1: 1, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 3, type_id: t_i64, op0: c10, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 4, type_id: t_i64, op0: c20, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_BRANCH, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 2, op1: 1, op2: 2, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })

    pool.insts.push(CbpirInst { opcode: CBPIR_OP_SUSPEND_YIELD, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 0, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_JUMP, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 2, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })

    pool.insts.push(CbpirInst { opcode: CBPIR_OP_PHI, flags: 0, result_id: 8, type_id: t_i64, op0: phi1_es, op1: 4, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_PHI, flags: 0, result_id: 9, type_id: t_i64, op0: phi2_es, op1: 4, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_SUSPEND_YIELD, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 0, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_ADD, flags: 0, result_id: 11, type_id: t_i64, op0: 8, op1: 9, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 11, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })

    let b0 = pool.push_extra(0)?; let _ = pool.push_extra(1)?; let _ = pool.push_extra(2)?
    let _ = pool.push_extra(3)?; let _ = pool.push_extra(4)?; let _ = pool.push_extra(5)?
    let b1 = pool.push_extra(6)?; let _ = pool.push_extra(7)?
    let b2 = pool.push_extra(8)?; let _ = pool.push_extra(9)?; let _ = pool.push_extra(10)?
    let _ = pool.push_extra(11)?; let _ = pool.push_extra(12)?

    pool.blocks.push(CbpirBlock { insts_start: b0, insts_len: 6, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY })
    pool.blocks.push(CbpirBlock { insts_start: b1, insts_len: 2, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: 0 })
    pool.blocks.push(CbpirBlock { insts_start: b2, insts_len: 5, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: 0 })

    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn, link_sym: s_fn, export_sym: CBPIR_NONE, ret_type: t_i64,
        params_start: 0, params_len: 0, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: CBPIR_FN_MAY_SUSPEND, pod_index: 0, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 0, blocks_start: 0, blocks_len: 3, insts_start: 0, insts_len: 13,
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0, decl_span_id: CBPIR_NONE,
        entry_block: 0, reserved: 0,
    })

    let pre = pool.serialize(CBPIR_MOD_HAS_CORO, CBPIR_NONE, CBPIR_NONE, true)?
    defer pre.drop()
    let split = pir_coro_split_blob(pre)?
    defer split.drop()
    let hdr = cbpir_validate_blob(split)?
    assert_msg((hdr.module_flags & CBPIR_MOD_CORO_SPLIT_DONE) != 0, "split done flag set")
    let rep = cbpir_verify(split)?
    rep.destroy()
    return Ok(void)
}

fn main() {
    assert(verify_raw_ssa_phi_split().is_ok())
}
""")
    kova.run("run", source)


def test_stackless_try_error_hook_reloads_result_across_suspend(kova):
    source = kova.source("try_hook_reload.kova", """import stage1.pir.cbpir_format.{
    CBPIR_BLKF_ENTRY, CBPIR_CONST_INT, CBPIR_FN_MAY_SUSPEND, CBPIR_MOD_CORO_SPLIT_DONE,
    CBPIR_MOD_HAS_CORO, CBPIR_NONE, CBPIR_OP_CONST, CBPIR_OP_RETURN,
    CBPIR_OP_SUSPEND_YIELD, CBPIR_OP_TRY, CBPIR_OP_WRAP,
    CBPIR_TY_I64, CBPIR_TY_RES, CBPIR_TY_VOID, CBPIR_WRAP_ERR, CBPIR_WRAP_OK,
    CBPIR_XTAG_VALUE,
    CbpirBlock, CbpirFuncDecl, CbpirInst, CbpirInternPool, CbpirPod, CbpirType,
    cbpir_validate_blob,
}
import stage1.pir.cbpir_verify.{cbpir_verify}
import stage1.pir.pir_coro_split.{pir_coro_split_blob}

fn prim_ty(kind: u8) -> CbpirType {
    return CbpirType {
        kind: kind, flags: 0, tag_bits: 0, align: 0,
        name_sym: CBPIR_NONE, pkg_fp_sym: CBPIR_NONE,
        first: CBPIR_NONE, second: CBPIR_NONE, extra_start: 0, extra_len: 0,
    }
}

fn verify_try_hook_reload() -> Result[void, String] {
    let pool = CbpirInternPool.create()?
    defer pool.destroy()

    let t_void = pool.intern_type("void", prim_ty(CBPIR_TY_VOID))?
    let t_i64 = pool.intern_type("i64", prim_ty(CBPIR_TY_I64))?
    let t_res = pool.intern_type("Result[i64,i64]", CbpirType {
        kind: CBPIR_TY_RES, flags: 0, tag_bits: 0, align: 0,
        name_sym: CBPIR_NONE, pkg_fp_sym: CBPIR_NONE,
        first: t_i64, second: t_i64, extra_start: 0, extra_len: 0,
    })?
    let s_fn = pool.intern_sym("try_hook_coro")?
    let c7 = pool.intern_const_scalar(7, CBPIR_CONST_INT, t_i64)?

    // Construct a structured CBPIR_OP_TRY with elen == 4:
    //   [XTAG_VALUE, res_val(1), XTAG_VALUE, hook_yield(2)]
    // On the error path (no_bb), the hook suspends across a yield;
    // pir_coro_lower must reload res_val from the frame before EXTRACT.
    let try_es = pool.push_extra(CBPIR_XTAG_VALUE)?; let _ = pool.push_extra(1)?
    let _ = pool.push_extra(CBPIR_XTAG_VALUE)?; let _ = pool.push_extra(2)?

    pool.insts.push(CbpirInst { opcode: CBPIR_OP_CONST, flags: 0, result_id: 0, type_id: t_i64, op0: c7, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_WRAP, flags: 0, result_id: 1, type_id: t_res, op0: 0, op1: CBPIR_WRAP_ERR, op2: CBPIR_NONE, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_SUSPEND_YIELD, flags: 0, result_id: 2, type_id: t_void, op0: 0, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_TRY, flags: 0, result_id: 3, type_id: t_i64, op0: try_es, op1: 4, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_WRAP, flags: 0, result_id: 4, type_id: t_res, op0: 3, op1: CBPIR_WRAP_OK, op2: CBPIR_NONE, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })
    pool.insts.push(CbpirInst { opcode: CBPIR_OP_RETURN, flags: 0, result_id: CBPIR_NONE, type_id: t_void, op0: 4, op1: 0, op2: 0, span_id: CBPIR_NONE, scope_id: CBPIR_NONE })

    // Structured entry block references the top-level TRY and RETURN (0, 1, 2, 4 are lowered via lower_val).
    let b0 = pool.push_extra(3)?; let _ = pool.push_extra(5)?
    pool.blocks.push(CbpirBlock { insts_start: b0, insts_len: 2, tail_inst: CBPIR_NONE, cleanups_start: 0, cleanups_len: 0, flags: CBPIR_BLKF_ENTRY })

    pool.funcs.push(CbpirFuncDecl {
        name_sym: s_fn, link_sym: s_fn, export_sym: CBPIR_NONE, ret_type: t_res,
        params_start: 0, params_len: 0, decl_span: CBPIR_NONE, tls_dtor_fn: CBPIR_NONE,
        flags: CBPIR_FN_MAY_SUSPEND, pod_index: 0, effect_mask: 0,
    })
    pool.pods.push(CbpirPod {
        fn_id: 0, blocks_start: 0, blocks_len: 1, insts_start: 0, insts_len: 6,
        spans_start: 0, spans_len: 0, scopes_start: 0, scopes_len: 0, decl_span_id: CBPIR_NONE,
        entry_block: 0, reserved: 0,
    })

    let pre = pool.serialize(CBPIR_MOD_HAS_CORO, CBPIR_NONE, CBPIR_NONE, false)?
    defer pre.drop()
    let split = pir_coro_split_blob(pre)?
    defer split.drop()
    let hdr = cbpir_validate_blob(split)?
    assert_msg((hdr.module_flags & CBPIR_MOD_CORO_SPLIT_DONE) != 0, "split done flag set")
    let rep = cbpir_verify(split)?
    rep.destroy()
    return Ok(void)
}

fn main() {
    assert(verify_try_hook_reload().is_ok())
}
""")
    kova.run("run", source)
