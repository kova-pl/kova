#!/usr/bin/env python3
"""Wave 9B Track U7 verification suite (`CTJIT-6..12`, post-Astra R1 hardening):
- Boundary audits & Stage-1 bootstrap zero exec_mem / sandbox isolation
- P0 #1: Real CLI `--ct-jit=auto|on|off|diff` propagation into `CtEvalEngine`
- P0 #2: Differential mismatch fail-closed (`EngineFault`, zero value leak) + `depth_peak` check
- P0 #3: Materialized emitted token bytes, hygiene scopes & diagnostic records on cold, IPC, and cache hit
- P1 #4: `ct_resolve_engine_policy` enforcement (`bootstrap_offline`, `allow_native=false` never call native)
- P1 #5: Live world Read-Set validation & `@derive` invalidation asserting updated value `10041`
- P1 #6: `arena_peak_bytes` cache compatibility (smaller arena misses & returns `ResourceLimit`)
- P1 #7: x86-64 `AddI32Checked`/`SubI32Checked`/`MulI32Checked` + cross-arch `compile_image_for_target`
- P1 #8: x86-64 `CTOP_HOST_EMIT_TOKENS` slot-9 packing byte verification (`shl rsi, cl` + `or rsi, rdx`)
- P1 #9: Real production `ct_worker_main.kova` + `ct_broker.kova` IPC, SIGKILL crash & auto-respawn
- P1 #10: LSP `didChange` revision bump + `CtLspSession` auto-retire & out-of-order pin release
- 1,200 live ARM64 W^X differential fuzz cases (0 mismatches across all 13 trace fields)
- Full U4 regression suite (7/7 PASS)
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_KOVA = Path("/tmp/bld-053-int/kova")
KOVA_BIN = Path(os.environ.get("KOVA_BIN", str(DEFAULT_KOVA)))
BACKEND_RSP = os.environ.get("KOVA_BACKEND_RSP", "/tmp/bld-053-int/keel_backend_libs.rsp")


def _stage_u7_workspace(td: Path, entry_src: Path | None = None, main_code: str | None = None) -> Path:
    (td / "x").mkdir(exist_ok=True)
    (td / "src").mkdir(exist_ok=True)
    x_isa = td / "x" / "isa"
    if not x_isa.exists():
        x_isa.symlink_to(ROOT / "packages" / "kova_isa" / "x" / "isa")
    sb = td / "kova_sandbox"
    if not sb.exists():
        sb.symlink_to(ROOT / "packages" / "kova_sandbox")
    (td / "mod.kova").write_text(
        'pub const mod_info = Mod {\n'
        '    name: "u7_test",\n'
        '    version: "0.1.0",\n'
        '    kova: "0.5.2",\n'
        '    paths: ["x", "kova_sandbox", "src", "mod.kova"],\n'
        '    capabilities: [],\n'
        '}\n',
        encoding="utf-8",
    )
    target_main = td / "src" / "main.kova"
    if main_code is not None:
        target_main.write_text(main_code, encoding="utf-8")
    elif entry_src is not None:
        target_main.write_text(entry_src.read_text(encoding="utf-8"), encoding="utf-8")
    return target_main


def _build_u7_bin(td: Path, out_name: str, *, build_timeout: int = 180) -> Path:
    if not KOVA_BIN.is_file():
        raise unittest.SkipTest(f"Kova compiler not found at {KOVA_BIN}")
    out_bin = td / out_name
    env = os.environ.copy()
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KOVA_BACKEND_RSP"] = BACKEND_RSP
    build = subprocess.run(
        [str(KOVA_BIN), "build", "src/main.kova", "-o", str(out_bin)],
        cwd=str(td),
        env=env,
        text=True,
        capture_output=True,
        timeout=build_timeout,
    )
    if build.returncode != 0:
        raise AssertionError(
            f"U7 build failed ({build.returncode}) for {out_name}\nSTDOUT:\n{build.stdout}\nSTDERR:\n{build.stderr}"
        )
    return out_bin


def _build_and_run_u7_project(
    main_code: str,
    *,
    run_timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="kova-u7-") as td_s:
        td = Path(td_s)
        _stage_u7_workspace(td, main_code=main_code)
        out_bin = _build_u7_bin(td, "test_bin")
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env["KOVA_BACKEND_RSP"] = BACKEND_RSP
        run = subprocess.run(
            [str(out_bin)],
            cwd=str(td),
            env=env,
            text=True,
            capture_output=True,
            timeout=run_timeout,
        )
        if run.returncode != 0:
            raise AssertionError(
                f"U7 binary failed ({run.returncode})\nSTDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}"
            )
        return run


MAIN_E2E_ALL_KOVA = r"""
package main

import x.isa.{ExecArena, ExecSlab, RelocLinker, LinkPolicy, Target}
import kova_sandbox.{SandboxPolicy, SandboxChannel, sandbox_probe_host}
import stage1.comptime.contract.{
    CtInvocation, CtInvocationKind, CtFuelSchedule, CtTargetSemantics,
    CtTerminalStatus, ct_terminal_status_code,
}
import stage1.comptime.capabilities.{
    CT_QUERY_FIELD_LIST, ct_capabilities_for_kind,
}
import stage1.comptime.semantic_policy.{CtHostEnvironment}
import stage1.comptime.read_set.{CtReadSetRecorder}
import stage1.comptime.execution.{CtExecutionService}
import stage1.ct_jit.host_abi.{
    ct_abi_verify_sizes,
    CT_STATUS_SUCCESS,
    CT_STATUS_SEMANTIC_TRAP,
    CT_STATUS_FUEL_EXHAUSTED,
    CT_STATUS_DEPTH_EXCEEDED,
    CT_STATUS_RESOURCE_LIMIT,
    CT_STATUS_CANCELLED,
    CT_STATUS_UNSUPPORTED,
    CT_STATUS_ENGINE_FAULT,
    CT_STATUS_SANDBOX_VIOLATION,
    CT_VAL_I64,
}
import stage1.ct_jit.host_services.{CtHostState}
import stage1.ct_jit.protocol.{CtWireInvokeRequest}
import stage1.ct_jit.ct_ir.{
    CtIrProgram, CtIrFunc, CtIrInst, CtHostQuerySnapshot, CtEvalTrace,
    CTOP_ADD_CHECKED, CTOP_SUB_CHECKED, CTOP_MUL_CHECKED,
    CTOP_ADD_WRAP, CTOP_SUB_WRAP, CTOP_MUL_WRAP,
    CTOP_ADD_I32_CHECKED, CTOP_SUB_I32_CHECKED, CTOP_MUL_I32_CHECKED,
    CTOP_DIV_SIGNED, CTOP_REM_SIGNED, CTOP_DIV_UNSIGNED, CTOP_REM_UNSIGNED,
    CTOP_BIT_AND, CTOP_BIT_OR, CTOP_BIT_XOR,
    CTOP_SHL, CTOP_SHR_U, CTOP_SHR_S, CTOP_NEG, CTOP_BIT_NOT,
    CT_TRAP_ARENA_OOB,
    ct_ir_interpret,
}
import stage1.ct_jit.worker.ct_lower_aarch64.{ct_lower_aarch64}
import stage1.ct_jit.worker.ct_lower_x86_64.{ct_lower_x86_64}
import stage1.ct_jit.worker.ct_worker.{CtWorkerRuntime, CtWorkerSupervisor, CT_IPC_EVAL_REQUEST, CT_IPC_EVAL_RESULT}
import stage1.ct_jit.ct_engine.{CtEvalEngine, CtJitCliMode, ct_compare_traces}
import stage1.ct_jit.worker.ct_lsp_session.{CtLspSession}
import stage1.dev_cache.shm_zero_copy_comptime.{ComptimeWorldEntry}
import stage1.storage.vec.{DomainVec}
import std.collections.{Vec}

fn make_inv(id: u64, rev: u64, kind: CtInvocationKind, logic_dg: i64, args_dg: i64, fuel: u64, depth: u32, arena: i64) -> CtInvocation {
    return CtInvocation {
        invocation_id: id,
        revision_id: rev,
        kind: kind,
        fn_logic_digest: logic_dg,
        canonical_args_digest: args_dg,
        target: CtTargetSemantics.host_64_le("arm64-apple-darwin", 42),
        fuel_budget: fuel,
        depth_budget: depth,
        arena_budget_bytes: arena,
        capabilities_mask: ct_capabilities_for_kind(kind),
        bypass_cache: false,
        allow_native: true,
    }
}

fn make_host_env() -> CtHostEnvironment {
    return CtHostEnvironment {
        compile_feature_enabled: true,
        is_wasm_host: false,
        sanitize_mem: false,
        is_stage1_bootstrap: false,
        confinement_available: true,
        confinement_denied_by_host: false,
        native_backend_available: true,
    }
}

fn run_native_live(
    prog: CtIrProgram,
    args: Vec[i64],
    mut hs: CtHostState,
    snaps: Vec[CtHostQuerySnapshot],
    sched: CtFuelSchedule,
    kind_id: u32,
) -> Result[CtEvalTrace, String] {
    let mut rt = CtWorkerRuntime.new_unconfined_for_test(1048576)?
    return rt.compile_and_execute(prog, args, hs, snaps, sched, kind_id, 0xCAFEBABE)
}

fn run_native_buggy_mismatch(
    prog: CtIrProgram,
    args: Vec[i64],
    mut hs: CtHostState,
    snaps: Vec[CtHostQuerySnapshot],
    sched: CtFuelSchedule,
    _kind_id: u32,
) -> Result[CtEvalTrace, String] {
    let mut t = ct_ir_interpret(prog, args, hs, snaps, sched)
    t.value_bits = 999999999 // Deliberately divergent native answer!
    return Ok(t)
}

fn run_native_depth_mismatch(
    prog: CtIrProgram,
    args: Vec[i64],
    mut hs: CtHostState,
    snaps: Vec[CtHostQuerySnapshot],
    sched: CtFuelSchedule,
    _kind_id: u32,
) -> Result[CtEvalTrace, String] {
    let mut t = ct_ir_interpret(prog, args, hs, snaps, sched)
    t.depth_peak = t.depth_peak + 7
    return Ok(t)
}

fn build_fib_prog() -> CtIrProgram {
    let mut f = CtIrFunc.new(1, 1, 8)
    f.push(CtIrInst.load_arg(0, 0))
    f.push(CtIrInst.const_i64(1, 1))
    f.push(CtIrInst.cmp(2, 3, 0, 1))
    f.push(CtIrInst.branch_if(2, 10))
    f.push(CtIrInst.bin(CTOP_SUB_CHECKED, 3, 0, 1))
    f.push(CtIrInst.call1(4, 1, 3))
    f.push(CtIrInst.const_i64(5, 2))
    f.push(CtIrInst.bin(CTOP_SUB_CHECKED, 6, 0, 5))
    f.push(CtIrInst.call1(7, 1, 6))
    f.push(CtIrInst.bin(CTOP_ADD_CHECKED, 4, 4, 7))
    f.push(CtIrInst.ret(4, CT_VAL_I64))
    f.push(CtIrInst.label(10))
    f.push(CtIrInst.ret(0, CT_VAL_I64))
    let mut p = CtIrProgram.new(1)
    p.add_func(move f)
    return p
}

fn build_loop_sum_prog() -> CtIrProgram {
    let mut f = CtIrFunc.new(1, 1, 6)
    f.push(CtIrInst.load_arg(0, 0))
    f.push(CtIrInst.const_i64(1, 0))
    f.push(CtIrInst.const_i64(2, 0))
    f.push(CtIrInst.const_i64(3, 1))
    f.push(CtIrInst.label(1))
    f.push(CtIrInst.cmp(4, 2, 2, 0))
    f.push(CtIrInst.branch_if(4, 2))
    f.push(CtIrInst.ret(1, CT_VAL_I64))
    f.push(CtIrInst.label(2))
    f.push(CtIrInst.bin(CTOP_ADD_CHECKED, 1, 1, 2))
    f.push(CtIrInst.bin(CTOP_ADD_CHECKED, 2, 2, 3))
    f.push(CtIrInst.jump(1))
    let mut p = CtIrProgram.new(1)
    p.add_func(move f)
    return p
}

fn build_check_prog(assert_detail: u32) -> CtIrProgram {
    let mut f = CtIrFunc.new(1, 1, 4)
    f.push(CtIrInst.load_arg(0, 0))
    f.push(CtIrInst.const_i64(1, 0))
    f.push(CtIrInst.cmp(2, 4, 0, 1))
    f.push(CtIrInst.assert_true(2, assert_detail))
    f.push(CtIrInst.const_i64(3, 2))
    f.push(CtIrInst.bin(CTOP_MUL_CHECKED, 0, 0, 3))
    f.push(CtIrInst.ret(0, CT_VAL_I64))
    let mut p = CtIrProgram.new(1)
    p.add_func(move f)
    return p
}

fn build_macro_prog() -> CtIrProgram {
    let mut f = CtIrFunc.new(1, 0, 8)
    f.push(CtIrInst.const_i64(0, 10))
    f.push(CtIrInst.host_read_ast_node(1, 0))
    f.push(CtIrInst.const_i64(2, 99))
    f.push(CtIrInst.host_read_attr(3, 2))
    f.push(CtIrInst.const_i64(4, 32))
    f.push(CtIrInst.arena_alloc(5, 4, 8))
    f.push(CtIrInst.bin(CTOP_ADD_WRAP, 6, 1, 3))
    f.push(CtIrInst.arena_store_i64(5, 6))
    f.push(CtIrInst.arena_load_i64(7, 5))
    f.push(CtIrInst.host_emit_diagnostic(5, 8))
    f.push(CtIrInst.host_emit_tokens(5, 5, 777))
    f.push(CtIrInst.ret(7, CT_VAL_I64))
    let mut p = CtIrProgram.new(1)
    p.add_func(move f)
    return p
}

fn build_derive_prog() -> CtIrProgram {
    let mut f = CtIrFunc.new(1, 0, 8)
    f.push(CtIrInst.const_i64(0, 42))
    f.push(CtIrInst.host_read_query(1, CT_QUERY_FIELD_LIST, 0))
    f.push(CtIrInst.host_read_target_layout(2, 0))
    f.push(CtIrInst.const_i64(3, 64))
    f.push(CtIrInst.arena_alloc(4, 3, 8))
    f.push(CtIrInst.bin(CTOP_ADD_WRAP, 5, 1, 2))
    f.push(CtIrInst.arena_store_i64(4, 5))
    f.push(CtIrInst.host_emit_tokens(4, 8, 9001))
    f.push(CtIrInst.host_emit_diagnostic(4, 16))
    f.push(CtIrInst.ret(5, CT_VAL_I64))
    let mut p = CtIrProgram.new(1)
    p.add_func(move f)
    return p
}

fn xorshift64(mut state: Vec[u64]) -> u64 {
    let mut x = state[0]
    x = x ^ (x << 13)
    x = x ^ (x >> 7)
    x = x ^ (x << 17)
    state.set(0, x)
    return x
}

fn main() -> i32 {
    assert(ct_abi_verify_sizes())
    let sched = CtFuelSchedule.v1()
    let mut rt = CtWorkerRuntime.new_unconfined_for_test(4194304) catch |e| { println("RT FAIL: " + e); return 1 }
    let mut engine = CtEvalEngine.new(CtJitCliMode.Diff, make_host_env(), true)
    defer engine.drop()
    let mut world = DomainVec[ComptimeWorldEntry].new()
    defer world.drop()
    let empty_snaps = Vec[CtHostQuerySnapshot].new()
    let no_args = Vec[i64].new()

    // --- P0 #2: Diff mode MUST fail closed on value_bits OR depth_peak mismatch! ---
    let mut fib_args = Vec[i64].new(); fib_args.push(5)
    let (mm_res, mm_diff) = engine.eval_ir(
        make_inv(900, 1, CtInvocationKind.ComptimeFn, 9001, 5, 10000, 64, 4096),
        build_fib_prog(), fib_args, empty_snaps, world, Some(run_native_buggy_mismatch),
    )
    assert_eq(ct_terminal_status_code(mm_res.status), CT_STATUS_ENGINE_FAULT)
    assert_eq(mm_res.value_digest, 0) // MUST NOT return divergent 999999999!
    assert(!mm_diff.unwrap().matched)

    let (dp_res, dp_diff) = engine.eval_ir(
        make_inv(901, 1, CtInvocationKind.ComptimeFn, 9002, 5, 10000, 64, 4096),
        build_fib_prog(), fib_args, empty_snaps, world, Some(run_native_depth_mismatch),
    )
    assert_eq(ct_terminal_status_code(dp_res.status), CT_STATUS_ENGINE_FAULT)
    assert_eq(dp_diff.unwrap().mismatch_field, "depth_peak")

    // --- P1 #4: Policy enforcement: bootstrap_offline & allow_native=false NEVER call native ---
    let mut boot_eng = CtEvalEngine.new(CtJitCliMode.Auto, CtHostEnvironment.bootstrap_offline(), false)
    defer boot_eng.drop()
    let (br_res, _) = boot_eng.eval_ir(
        make_inv(910, 1, CtInvocationKind.ComptimeFn, 9101, 5, 10000, 64, 4096),
        build_fib_prog(), fib_args, empty_snaps, world, Some(run_native_buggy_mismatch),
    )
    // Because policy blocked native callback, interpreter ran and returned real fib(5)==5!
    assert_eq(ct_terminal_status_code(br_res.status), CT_STATUS_SUCCESS)
    assert_eq(br_res.value_digest, 5)
    assert_eq(boot_eng.counters.fallback_count, 1)

    let mut disallow_inv = make_inv(911, 1, CtInvocationKind.ComptimeFn, 9102, 5, 10000, 64, 4096)
    disallow_inv.allow_native = false
    let mut auto_eng_pol = CtEvalEngine.new(CtJitCliMode.Auto, make_host_env(), false)
    defer auto_eng_pol.drop()
    let (dr_pol, _) = auto_eng_pol.eval_ir(
        disallow_inv, build_fib_prog(), fib_args, empty_snaps, world, Some(run_native_buggy_mismatch),
    )
    assert_eq(ct_terminal_status_code(dr_pol.status), CT_STATUS_SUCCESS)
    assert_eq(dr_pol.value_digest, 5) // Never touched buggy native!

    let mut req_eng_pol = CtEvalEngine.new(CtJitCliMode.On, make_host_env(), false)
    defer req_eng_pol.drop()
    let (rr_pol, _) = req_eng_pol.eval_ir(
        disallow_inv, build_fib_prog(), fib_args, empty_snaps, world, Some(run_native_buggy_mismatch),
    )
    assert_eq(ct_terminal_status_code(rr_pol.status), CT_STATUS_UNSUPPORTED)

    // --- 1. ALL 4 SURFACES in --ct-jit=diff mode (live ARM64 W^X vs interpreter) ---
    let mut diff_eng = CtEvalEngine.new(CtJitCliMode.Diff, make_host_env(), true)
    defer diff_eng.drop()
    let mut fib10 = Vec[i64].new(); fib10.push(10)
    let (fib_res, fib_diff) = diff_eng.eval_ir(
        make_inv(1, 1, CtInvocationKind.ComptimeFn, 1001, 10, 10000, 64, 4096),
        build_fib_prog(), fib10, empty_snaps, world, Some(run_native_live),
    )
    assert_eq(ct_terminal_status_code(fib_res.status), CT_STATUS_SUCCESS)
    assert_eq(fib_res.value_digest, 55)
    assert(fib_diff.unwrap().matched)

    let mut sum_args = Vec[i64].new(); sum_args.push(100)
    let (sum_res, sum_diff) = diff_eng.eval_ir(
        make_inv(2, 1, CtInvocationKind.ConstEval, 1002, 100, 10000, 64, 4096),
        build_loop_sum_prog(), sum_args, empty_snaps, world, Some(run_native_live),
    )
    assert_eq(sum_res.value_digest, 4950)
    assert(sum_diff.unwrap().matched)

    let mut ok_args = Vec[i64].new(); ok_args.push(7)
    let (chk_ok, chk_ok_d) = diff_eng.eval_ir(
        make_inv(3, 1, CtInvocationKind.Check, 2001, 7, 1000, 16, 4096),
        build_check_prog(77), ok_args, empty_snaps, world, Some(run_native_live),
    )
    assert_eq(ct_terminal_status_code(chk_ok.status), CT_STATUS_SUCCESS)
    assert_eq(chk_ok.value_digest, 14)
    assert(chk_ok_d.unwrap().matched)

    let mut bad_args = Vec[i64].new(); bad_args.push(-3)
    let (chk_bad, chk_bad_d) = diff_eng.eval_ir(
        make_inv(4, 1, CtInvocationKind.Check, 2001, -3, 1000, 16, 4096),
        build_check_prog(77), bad_args, empty_snaps, world, Some(run_native_live),
    )
    assert_eq(ct_terminal_status_code(chk_bad.status), CT_STATUS_SEMANTIC_TRAP)
    assert_eq(chk_bad.primary_span_len, 77)
    assert(chk_bad_d.unwrap().matched)

    // Surface 3: @macro — verify materialized token payload, hygiene scope & diag_records!
    let mut m_snaps = Vec[CtHostQuerySnapshot].new()
    m_snaps.push(CtHostQuerySnapshot { kind: 2, sub_kind: 0, target_id: 10, is_present: true, digest: 500 })
    let mut m_world = DomainVec[ComptimeWorldEntry].new()
    defer m_world.drop()
    m_world.push(ComptimeWorldEntry { dep_kind: 7, target_id: 10, current_value_digest: 500, sub_kind: 0, is_present: true })
    let (m_res, m_diff) = diff_eng.eval_ir(
        make_inv(5, 1, CtInvocationKind.Macro, 3001, 0, 1000, 16, 4096),
        build_macro_prog(), no_args, m_snaps, m_world, Some(run_native_live),
    )
    assert_eq(ct_terminal_status_code(m_res.status), CT_STATUS_SUCCESS)
    assert_eq(m_res.value_digest, 500)
    assert_eq(m_res.diag_count, 1)
    assert_eq(m_res.emitted_token_count, 5)
    assert_eq(m_res.emitted_hygiene_scopes, "777")
    assert(m_res.emitted_token_payload != "")
    assert(m_res.diag_records != "")
    assert(m_diff.unwrap().matched)

    // Terra R2 [P1 #3]: Empty live world MUST NOT bypass Read-Set validation!
    let empty_world = DomainVec[ComptimeWorldEntry].new()
    defer empty_world.drop()
    let (m_empty_res, _) = diff_eng.eval_ir(
        make_inv(50, 1, CtInvocationKind.Macro, 3001, 0, 1000, 16, 4096),
        build_macro_prog(), no_args, m_snaps, empty_world, Some(run_native_live),
    )
    assert(m_empty_res.revision_stale)
    assert_eq(ct_terminal_status_code(m_empty_res.status), CT_STATUS_CANCELLED)

    // --- P0 #3 + P1 #5 + P1 #6: @derive cache HIT with exact materialized payloads,
    //     world mutation invalidation -> NEW value 10041, stale snapshot rejection,
    //     and arena_peak_bytes budget incompatibility! ---
    let mut d_snaps = Vec[CtHostQuerySnapshot].new()
    d_snaps.push(CtHostQuerySnapshot { kind: 4, sub_kind: CT_QUERY_FIELD_LIST, target_id: 42, is_present: true, digest: 1234 })
    let mut d_world = DomainVec[ComptimeWorldEntry].new()
    defer d_world.drop()
    d_world.push(ComptimeWorldEntry { dep_kind: 5, target_id: 42, current_value_digest: 1234, sub_kind: builtin.to[i64](CT_QUERY_FIELD_LIST), is_present: true })
    d_world.push(ComptimeWorldEntry { dep_kind: 3, target_id: 42, current_value_digest: 42, sub_kind: 0, is_present: true })
    let mut auto_engine = CtEvalEngine.new(CtJitCliMode.Auto, make_host_env(), true)
    defer auto_engine.drop()

    let (dr1, _) = auto_engine.eval_ir(
        make_inv(6, 1, CtInvocationKind.Derive, 4001, 0, 1000, 16, 4096),
        build_derive_prog(), no_args, d_snaps, d_world, Some(run_native_live),
    )
    assert(!dr1.cache_hit)
    assert_eq(dr1.value_digest, 1276) // 1234 + 42
    assert_eq(dr1.emitted_token_count, 8)
    assert_eq(dr1.emitted_hygiene_scopes, "9001")
    assert_eq(dr1.arena_peak_bytes, 64)

    // Cache HIT preserves EXACT materialized token payload, hygiene scope & diagnostics!
    let (dr2, _) = auto_engine.eval_ir(
        make_inv(7, 1, CtInvocationKind.Derive, 4001, 0, 1000, 16, 4096),
        build_derive_prog(), no_args, d_snaps, d_world, Some(run_native_live),
    )
    assert(dr2.cache_hit)
    assert_eq(dr2.value_digest, 1276)
    assert_eq(dr2.emitted_token_payload, dr1.emitted_token_payload)
    assert_eq(dr2.emitted_hygiene_scopes, "9001")
    assert_eq(dr2.diag_records, dr1.diag_records)
    assert_eq(dr2.arena_peak_bytes, 64)

    // P1 #6: Repeat with smaller arena_budget=32 (< arena_peak_bytes=64) -> MUST MISS & OOM!
    let (dr_small, _) = auto_engine.eval_ir(
        make_inv(70, 1, CtInvocationKind.Derive, 4001, 0, 1000, 16, 32),
        build_derive_prog(), no_args, d_snaps, d_world, Some(run_native_live),
    )
    assert(!dr_small.cache_hit)
    assert_eq(ct_terminal_status_code(dr_small.status), CT_STATUS_RESOURCE_LIMIT)

    // Terra R2 [P1 #4]: Succeed & cache with arena_budget=131072 allocating 70000B (> 65536 default),
    // then repeat with default arena_budget=0 -> MUST MISS cache & return ResourceLimit!
    let mut big_f = CtIrFunc.new(1, 0, 4)
    big_f.push(CtIrInst.const_i64(0, 70000))
    big_f.push(CtIrInst.arena_alloc(1, 0, 8))
    big_f.push(CtIrInst.ret(1, CT_VAL_I64))
    let mut big_p = CtIrProgram.new(1); big_p.add_func(move big_f)
    let (big_ok, _) = auto_engine.eval_ir(
        make_inv(71, 1, CtInvocationKind.ConstEval, 4501, 0, 1000, 16, 131072),
        big_p, no_args, empty_snaps, empty_world, Some(run_native_live),
    )
    assert(!big_ok.cache_hit)
    assert_eq(ct_terminal_status_code(big_ok.status), CT_STATUS_SUCCESS)
    assert(big_ok.arena_peak_bytes >= 70000)

    let (big_def, _) = auto_engine.eval_ir(
        make_inv(72, 1, CtInvocationKind.ConstEval, 4501, 0, 1000, 16, 0),
        big_p, no_args, empty_snaps, empty_world, Some(run_native_live),
    )
    assert(!big_def.cache_hit)
    assert_eq(ct_terminal_status_code(big_def.status), CT_STATUS_RESOURCE_LIMIT)

    // P1 #5: Mutate world digest 1234 -> 9999.
    // First, stale snapshot (1234) vs updated world (9999) MUST be rejected as stale!
    d_world.set(0, ComptimeWorldEntry { dep_kind: 5, target_id: 42, current_value_digest: 9999, sub_kind: builtin.to[i64](CT_QUERY_FIELD_LIST), is_present: true })
    let (dr_stale, _) = auto_engine.eval_ir(
        make_inv(80, 1, CtInvocationKind.Derive, 4001, 0, 1000, 16, 4096),
        build_derive_prog(), no_args, d_snaps, d_world, Some(run_native_live),
    )
    assert(!dr_stale.cache_hit)
    assert(dr_stale.revision_stale)
    assert_eq(ct_terminal_status_code(dr_stale.status), CT_STATUS_CANCELLED)

    // Now supply updated world-backed snapshot (9999) -> MUST recompute 9999 + 42 == 10041!
    let mut d_snaps_v2 = Vec[CtHostQuerySnapshot].new()
    d_snaps_v2.push(CtHostQuerySnapshot { kind: 4, sub_kind: CT_QUERY_FIELD_LIST, target_id: 42, is_present: true, digest: 9999 })
    let (dr3, _) = auto_engine.eval_ir(
        make_inv(81, 1, CtInvocationKind.Derive, 4001, 0, 1000, 16, 4096),
        build_derive_prog(), no_args, d_snaps_v2, d_world, Some(run_native_live),
    )
    assert(!dr3.cache_hit)
    assert_eq(ct_terminal_status_code(dr3.status), CT_STATUS_SUCCESS)
    assert_eq(dr3.value_digest, 10041)

    // --- P1 #7 + P1 #8: x86-64 checked i32 ops, cross-arch ExecImage, slot-9 packing ---
    let mut i32_f = CtIrFunc.new(1, 2, 6)
    i32_f.push(CtIrInst.load_arg(0, 0))
    i32_f.push(CtIrInst.load_arg(1, 1))
    i32_f.push(CtIrInst.bin(CTOP_ADD_I32_CHECKED, 2, 0, 1))
    i32_f.push(CtIrInst.bin(CTOP_SUB_I32_CHECKED, 3, 2, 1))
    i32_f.push(CtIrInst.bin(CTOP_MUL_I32_CHECKED, 4, 3, 2))
    i32_f.push(CtIrInst.ret(4, CT_VAL_I64))
    let mut i32_p = CtIrProgram.new(1); i32_p.add_func(move i32_f)
    let x64_i32_img = CtWorkerRuntime.compile_image_for_target(i32_p, sched, Target.X86_64Linux, 0x132) catch |e| {
        println("X64 I32 ERR: " + e); return 2
    }
    let mut pol_cross = LinkPolicy.fail_closed_default()
    pol_cross.require_host_target = false
    x64_i32_img.validate(pol_cross) catch { return 3 }
    let a64_i32_img = CtWorkerRuntime.compile_image_for_target(i32_p, sched, Target.AArch64Darwin, 0x133) catch { return 4 }
    a64_i32_img.validate(pol_cross) catch { return 5 }

    // Verify x86-64 CTOP_HOST_EMIT_TOKENS packs RSI=(off<<32)|count (`48 d3 e6`, `48 09 d6`)!
    let x64_mac = ct_lower_x86_64(build_macro_prog(), sched) catch |e| { println("X64 MAC ERR: " + e); return 6 }
    let mut has_shl_rsi = false
    let mut has_or_rsi_rdx = false
    let mut xi: i64 = 0
    while xi + 2 < x64_mac.code.len() {
        if x64_mac.code[xi] == 0x48 && x64_mac.code[xi + 1] == 0xD3 && x64_mac.code[xi + 2] == 0xE6 {
            has_shl_rsi = true
        }
        if x64_mac.code[xi] == 0x48 && x64_mac.code[xi + 1] == 0x09 && x64_mac.code[xi + 2] == 0xD6 {
            has_or_rsi_rdx = true
        }
        xi += 1
    }
    assert(has_shl_rsi && has_or_rsi_rdx)

    // Verify x86-64 fib prologue/epilogue/relocs/traps
    let x64_fib = ct_lower_x86_64(build_fib_prog(), sched) catch { return 7 }
    assert_eq(x64_fib.code[0], 0x55)
    assert_eq(x64_fib.code[1], 0x48)
    assert_eq(x64_fib.code[2], 0x89)
    assert_eq(x64_fib.code[3], 0xE5)
    assert_eq(x64_fib.code[x64_fib.code.len() - 1], 0xC3)
    assert_eq(x64_fib.call_relocs.len(), 2)

    // --- 3. FAULT INJECTION + IPC MATERIALIZATION MATRIX ---
    let const_caps = ct_capabilities_for_kind(CtInvocationKind.ConstEval)
    let macro_caps = ct_capabilities_for_kind(CtInvocationKind.Macro)

    let mut inf_f = CtIrFunc.new(1, 0, 2)
    inf_f.push(CtIrInst.label(0)); inf_f.push(CtIrInst.jump(0))
    let mut inf_p = CtIrProgram.new(1); inf_p.add_func(move inf_f)
    let mut hs_f1 = CtHostState.new(100, const_caps, 50, 8, 1024, 4, 42)
    let t_f1 = rt.compile_and_execute(inf_p, no_args, hs_f1, empty_snaps, sched, 2, 0xF1) catch { return 10 }
    assert_eq(t_f1.status, CT_STATUS_FUEL_EXHAUSTED)
    hs_f1.drop()

    let mut rec_f = CtIrFunc.new(1, 0, 2)
    rec_f.push(CtIrInst.call1(0, 1, 0)); rec_f.push(CtIrInst.ret(0, CT_VAL_I64))
    let mut rec_p = CtIrProgram.new(1); rec_p.add_func(move rec_f)
    let mut hs_f2 = CtHostState.new(101, const_caps, 10000, 12, 1024, 4, 42)
    let mut hs_f2i = CtHostState.new(101, const_caps, 10000, 12, 1024, 4, 42)
    let t_f2 = rt.compile_and_execute(rec_p, no_args, hs_f2, empty_snaps, sched, 2, 0xF2) catch { return 11 }
    let t_f2i = ct_ir_interpret(rec_p, no_args, hs_f2i, empty_snaps, sched)
    assert_eq(t_f2.status, CT_STATUS_DEPTH_EXCEEDED)
    assert(ct_compare_traces(t_f2i, t_f2).matched)
    hs_f2.drop(); hs_f2i.drop()

    let mut hs_f5 = CtHostState.new(104, const_caps, 1000, 8, 1024, 4, 42)
    let t_f5 = rt.compile_and_execute(build_macro_prog(), no_args, hs_f5, m_snaps, sched, 2, 0xF5) catch { return 14 }
    assert_eq(t_f5.status, CT_STATUS_SANDBOX_VIOLATION)
    hs_f5.drop()

    let mut bq_f = CtIrFunc.new(1, 0, 2)
    bq_f.push(CtIrInst.const_i64(0, 1)); bq_f.push(CtIrInst.host_read_query(1, 9999, 0)); bq_f.push(CtIrInst.ret(1, CT_VAL_I64))
    let mut bq_p = CtIrProgram.new(1); bq_p.add_func(move bq_f)
    let mut hs_f6 = CtHostState.new(105, macro_caps, 1000, 8, 1024, 4, 42)
    let t_f6 = rt.compile_and_execute(bq_p, no_args, hs_f6, empty_snaps, sched, 4, 0xF6) catch { return 15 }
    assert_eq(t_f6.status, CT_STATUS_UNSUPPORTED)
    hs_f6.drop()

    // Verify IPC round-trip preserves exact materialized diag_records, token payload & hygiene!
    let mut ch = SandboxChannel.new(1048576) catch { return 16 }
    let req = CtWireInvokeRequest {
        invocation_id: 777, revision_id: 5, invocation_kind: 4, depth_budget: 32,
        capabilities_mask: macro_caps, fuel_budget: 5000, arena_budget_bytes: 65536,
        fn_logic_digest: 0xAA, args_digest: 0xBB,
    }
    CtWorkerRuntime.encode_eval_frame(ch, req, build_macro_prog(), no_args) catch { return 17 }
    let pop1 = (ch.try_pop_frame() catch { return 18 }).unwrap()
    let (_dr, dec_args, dec_prog) = CtWorkerRuntime.decode_eval_payload(pop1.payload) catch { return 19 }
    let mut hs_ipc = CtHostState.new(777, macro_caps, 5000, 32, 65536, 8, 42)
    let t_ipc = rt.compile_and_execute(dec_prog, dec_args, hs_ipc, m_snaps, sched, 4, 0xF7) catch { return 20 }
    CtWorkerRuntime.encode_result_frame(ch, 777, t_ipc) catch { return 21 }
    let pop2 = (ch.try_pop_frame() catch { return 22 }).unwrap()
    let (rid, rtr) = CtWorkerRuntime.decode_result_payload(pop2.payload) catch { return 23 }
    assert_eq(rid, 777)
    assert(ct_compare_traces(t_ipc, rtr).matched)
    assert_eq(rtr.emitted_hygiene_scopes, "777")
    assert(rtr.emitted_token_payload != "")
    assert(rtr.diag_records != "")
    assert_eq(rtr.arena_peak_bytes, 32)
    hs_ipc.drop()
    ch.drop()

    // --- 4. 1,200 LIVE ARM64 DIFFERENTIAL FUZZ CASES (ALL 13 TRACE FIELDS!) ---
    let mut rng = Vec[u64].new(); rng.push(0x9E3779B97F4A7C15)
    let edge_vals: [i64; 10] = [0, 1, -1, 2, -2, 7, 63, 64, 2147483647, -2147483648]
    let edge_i64: [i64; 4] = [9223372036854775807, -9223372036854775807 - 1, 1000000000000, -1000000000000]
    let bin_ops: [u32; 19] = [
        CTOP_ADD_CHECKED, CTOP_SUB_CHECKED, CTOP_MUL_CHECKED,
        CTOP_ADD_WRAP, CTOP_SUB_WRAP, CTOP_MUL_WRAP,
        CTOP_ADD_I32_CHECKED, CTOP_SUB_I32_CHECKED, CTOP_MUL_I32_CHECKED,
        CTOP_DIV_SIGNED, CTOP_REM_SIGNED, CTOP_DIV_UNSIGNED, CTOP_REM_UNSIGNED,
        CTOP_BIT_AND, CTOP_BIT_OR, CTOP_BIT_XOR,
        CTOP_SHL, CTOP_SHR_U, CTOP_SHR_S,
    ]
    let mut case_idx: i64 = 0
    while case_idx < 1200 {
        let pick = xorshift64(rng)
        let a_v: i64 = if (pick & 3) == 0 { edge_i64[builtin.lossy_to[i64]((pick >> 2) & 3)] }
            else if (pick & 1) == 0 { edge_vals[builtin.lossy_to[i64]((pick >> 4) % 10)] }
            else { builtin.bitcast[i64](xorshift64(rng)) }
        let p2 = xorshift64(rng)
        let b_v: i64 = if (p2 & 3) == 0 { edge_i64[builtin.lossy_to[i64]((p2 >> 2) & 3)] }
            else if (p2 & 1) == 0 { edge_vals[builtin.lossy_to[i64]((p2 >> 4) % 10)] }
            else { builtin.bitcast[i64](xorshift64(rng)) }
        let op1 = bin_ops[builtin.lossy_to[i64](xorshift64(rng) % 19)]
        let op2 = bin_ops[builtin.lossy_to[i64](xorshift64(rng) % 19)]
        let cmp_c = builtin.lossy_to[u32](xorshift64(rng) % 10)
        let fuel_b: u64 = if (case_idx % 17) == 0 { 1 + (xorshift64(rng) % 8) } else { 500 }
        let mut f = CtIrFunc.new(1, 2, 10)
        f.push(CtIrInst.load_arg(0, 0)); f.push(CtIrInst.load_arg(1, 1))
        f.push(CtIrInst.bin(op1, 2, 0, 1))
        f.push(CtIrInst.cmp(3, cmp_c, 0, 1))
        f.push(CtIrInst.branch_if(3, 1))
        f.push(CtIrInst.un(CTOP_NEG, 4, 2)); f.push(CtIrInst.jump(2))
        f.push(CtIrInst.label(1)); f.push(CtIrInst.un(CTOP_BIT_NOT, 4, 2))
        f.push(CtIrInst.label(2)); f.push(CtIrInst.bin(op2, 5, 4, 1))
        f.push(CtIrInst.ret(5, CT_VAL_I64))
        let mut p = CtIrProgram.new(1); p.add_func(move f)
        let mut cargs = Vec[i64].new(); cargs.push(a_v); cargs.push(b_v)
        let mut hsi = CtHostState.new(builtin.lossy_to[u64](case_idx), const_caps, fuel_b, 16, 1024, 4, 42)
        let mut hsn = CtHostState.new(builtin.lossy_to[u64](case_idx), const_caps, fuel_b, 16, 1024, 4, 42)
        let ti = ct_ir_interpret(p, cargs, hsi, empty_snaps, sched)
        let tn = rt.compile_and_execute(p, cargs, hsn, empty_snaps, sched, 2, builtin.lossy_to[u64](case_idx)) catch { return 30 }
        let d = ct_compare_traces(ti, tn)
        if !d.matched { println("FUZZ MISMATCH: " + d.mismatch_field); return 31 }
        hsi.drop(); hsn.drop()
        case_idx += 1
    }

    // --- P1 #10: Overlapping LSP revisions + automatic retire on on_document_edit()
    //             + out-of-order pin release! ---
    let mut lsp = CtLspSession.new(2097152, 67108864) catch { return 40 }
    let mut lsp_rt = CtWorkerRuntime.new_unconfined_for_test(1048576) catch { return 41 }
    let _ = lsp.on_document_edit() // rev 2
    let img2 = CtWorkerRuntime.compile_image_for_target(build_loop_sum_prog(), sched, x.isa.host_target(), 2) catch { return 42 }
    let l2 = RelocLinker.default().link_and_publish(lsp.slab, img2, lsp_rt.allowlist) catch { return 43 }
    let h2 = lsp.publish_revision_lease(2, move l2)
    assert(lsp.acquire_pin(h2)) // now 2 pins on rev 2!

    // Advance to rev 3 -> AUTOMATICALLY retires h2 (stays Deferred because 2 pins held!).
    let ret_r3 = lsp.on_document_edit()
    assert_eq(ret_r3, 1)
    assert(lsp.resolve_live_revision(h2).is_none())

    let img3 = CtWorkerRuntime.compile_image_for_target(build_loop_sum_prog(), sched, x.isa.host_target(), 3) catch { return 44 }
    let l3 = RelocLinker.default().link_and_publish(lsp.slab, img3, lsp_rt.allowlist) catch { return 45 }
    let h3 = lsp.publish_revision_lease(3, move l3)
    // Advance to rev 4 -> AUTOMATICALLY retires h3!
    let ret_r4 = lsp.on_document_edit()
    assert_eq(ret_r4, 1)
    let img4 = CtWorkerRuntime.compile_image_for_target(build_loop_sum_prog(), sched, x.isa.host_target(), 4) catch { return 46 }
    let l4 = RelocLinker.default().link_and_publish(lsp.slab, img4, lsp_rt.allowlist) catch { return 47 }
    let h4 = lsp.publish_revision_lease(4, move l4)
    // Advance to rev 5 -> AUTOMATICALLY retires h4!
    let ret_r5 = lsp.on_document_edit()
    assert_eq(ret_r5, 1)

    // Out-of-order pin release: release h3 first, then h4, then h2 (2 pins)!
    assert(lsp.release_pin(h3))      // drained rev 3!
    assert(!lsp.has_zero_leaks())
    assert(lsp.release_pin(h4))      // drained rev 4!
    assert(!lsp.release_pin(h2))     // 1 pin still held on rev 2!
    assert(!lsp.has_zero_leaks())
    assert(lsp.release_pin(h2))      // last pin released -> drained rev 2!
    assert(lsp.has_zero_leaks())
    assert_eq(lsp.deferred_retires, 3)
    lsp.drop()

    assert_eq(diff_eng.counters.diff_mismatches, 0)
    println("U7_ALL_ASTRA_R1_FIXES_AND_1200_DIFF_OK")
    return 0
}
"""


class TestU7CtJitE2EAndDifferential(unittest.TestCase):
    def test_boundary_audits_and_bootstrap_isolation(self) -> None:
        checked = list((ROOT / "compiler" / "comptime").glob("*.kova"))
        for name in (
            "bootstrap_stub.kova",
            "host_abi.kova",
            "arena.kova",
            "host_services.kova",
            "protocol.kova",
            "ct_ir.kova",
            "ct_engine.kova",
        ):
            checked.append(ROOT / "compiler" / "ct_jit" / name)
        for name in ("ct_lower_aarch64.kova", "ct_lower_x86_64.kova"):
            checked.append(ROOT / "compiler" / "ct_jit" / "worker" / name)
        for name in ("driver_cli.kova", "driver_main.kova", "driver_lsp.kova"):
            checked.append(ROOT / "compiler" / name)

        for path in checked:
            text = path.read_text(encoding="utf-8")
            code = "\n".join(
                ln for ln in text.splitlines() if not ln.lstrip().startswith("//")
            )
            for banned in ("import exec_mem", "ExecSlab", "RelocLinker", "kova_sandbox", "mmap(", "mprotect("):
                self.assertNotIn(banned, code, f"{banned!r} leaked into {path}")

        for script in ("audit_stage1_boundaries.py", "audit_std_core_boundaries.py", "audit_isa_boundaries.py"):
            proc = subprocess.run(
                ["python3", "-B", str(ROOT / "scripts" / script)],
                cwd=str(ROOT),
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"{script} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )

    def test_cli_ct_jit_mode_flows_into_engine(self) -> None:
        stage1_kova = Path("/tmp/bld-053-u7/stage1-bin/kova")
        top_kova = Path("/tmp/bld-053-u7/kova")
        u7_kova = Path(os.environ.get(
            "KOVA_CLI_BIN",
            str(stage1_kova if stage1_kova.is_file() else top_kova),
        ))
        if not u7_kova.is_file():
            self.skipTest(f"Rebuilt Stage-1 compiler not found at {u7_kova}")
        with tempfile.TemporaryDirectory(prefix="kova-u7-cli-") as td_s:
            td = Path(td_s)
            src = td / "main.kova"
            # Real user program with non-trivial const fn globals incl. sequential `let` bindings (zero driver fixtures!).
            src.write_text(
                "package main\n"
                "const fn compute(a: i64, b: i64) -> i64 { return (a + b) * 3 }\n"
                "const fn compute2(x: i64) -> i64 { return if x > 10 { x * 7 - 5 } else { 0 } }\n"
                "const fn with_let(a: i64, b: i64) -> i64 {\n"
                "    let sum = a + b\n"
                "    let scaled = sum * 3\n"
                "    return scaled - 1\n"
                "}\n"
                "const ANS: i64 = compute(17, 25)\n"
                "const ANS2: i64 = compute2(13)\n"
                "const ANS3: i64 = with_let(10, 5)\n"
                "fn main() -> i32 {\n"
                "    println(f\"ANS={ANS} ANS2={ANS2} ANS3={ANS3}\")\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["KOVA_SOURCE_ROOT"] = str(ROOT)
            env["KOVA_STD_DIR"] = str(ROOT / "std")
            env["KOVA_BACKEND_RSP"] = "/tmp/bld-053-u7/keel_backend_libs.rsp"

            # 1. Unset worker bin: off/auto succeed; on/diff fail closed.
            env.pop("KOVA_CT_WORKER_BIN", None)
            for mode in ("off", "auto"):
                proc = subprocess.run(
                    [str(u7_kova), "check", f"--ct-jit={mode}", str(src)],
                    cwd=td_s, env=env, text=True, capture_output=True, timeout=60,
                )
                self.assertEqual(proc.returncode, 0, f"--ct-jit={mode} failed: {proc.stderr}")
            for mode in ("on", "diff"):
                proc = subprocess.run(
                    [str(u7_kova), "check", f"--ct-jit={mode}", str(src)],
                    cwd=td_s, env=env, text=True, capture_output=True, timeout=60,
                )
                self.assertNotEqual(proc.returncode, 0, f"--ct-jit={mode} must fail closed without worker bin!")
                self.assertIn("CT-JIT:", proc.stderr)

            # 2. Terra R3/R4: Nonexistent path, /usr/bin/true, AND spoofed probe outputs MUST ALL fail!
            spoof_cases = [
                ("unconfined", "KOVA_CT_WORKER_V1 arch=aarch64 unconfined=1 wx=1"),
                ("nowx", "KOVA_CT_WORKER_V1 arch=aarch64 confined=1 nowx=1"),
                ("extra_key", "KOVA_CT_WORKER_V1 arch=aarch64 confined=1 wx=1 extra=1"),
                ("dup_key", "KOVA_CT_WORKER_V1 arch=aarch64 confined=1 confined=1 wx=1"),
                ("multiline", "KOVA_CT_WORKER_V1 arch=aarch64 confined=1 wx=1\\nKOVA_CT_WORKER_V1"),
                ("double_space", "KOVA_CT_WORKER_V1  arch=aarch64 confined=1 wx=1"),
                ("confined_0", "KOVA_CT_WORKER_V1 arch=aarch64 confined=0 wx=1"),
                ("wx_0", "KOVA_CT_WORKER_V1 arch=aarch64 confined=1 wx=0"),
                ("no_arch", "KOVA_CT_WORKER_V1 confined=1 wx=1"),
            ]
            bad_workers = ["/nonexistent/kova-ct-worker", "/usr/bin/true"]
            for sname, sline in spoof_cases:
                sp = td / f"spoof_{sname}.sh"
                sp.write_text(f"#!/bin/sh\nprintf '{sline}\\n'\nexit 0\n", encoding="utf-8")
                sp.chmod(0o755)
                bad_workers.append(str(sp))
            for bad_worker in bad_workers:
                env_bad = env.copy()
                env_bad["KOVA_CT_WORKER_BIN"] = bad_worker
                proc_auto = subprocess.run(
                    [str(u7_kova), "check", "--ct-jit=auto", str(src)],
                    cwd=td_s, env=env_bad, text=True, capture_output=True, timeout=60,
                )
                self.assertEqual(proc_auto.returncode, 0, f"auto should fall back for {bad_worker}: {proc_auto.stderr}")
                for mode in ("on", "diff"):
                    proc = subprocess.run(
                        [str(u7_kova), "check", f"--ct-jit={mode}", str(src)],
                        cwd=td_s, env=env_bad, text=True, capture_output=True, timeout=60,
                    )
                    self.assertNotEqual(proc.returncode, 0, f"--ct-jit={mode} must reject {bad_worker}!")
                    self.assertIn("CT-JIT:", proc.stderr)

            # 3. Terra R4 [P1 #1]: Real compiled ct_worker_main evaluates user const fn globals!
            w_dir = td / "w"
            w_dir.mkdir()
            _stage_u7_workspace(w_dir, entry_src=ROOT / "compiler" / "ct_jit" / "worker" / "ct_worker_main.kova")
            worker_bin = _build_u7_bin(w_dir, "ct_worker_main")
            log_file = td / "worker_calls.log"
            wrapper = td / "worker_wrapper.sh"
            wrapper.write_text(
                f"#!/bin/sh\necho \"$1\" >> \"{log_file}\"\nexec \"{worker_bin}\" \"$@\"\n",
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            env_real = env.copy()
            env_real["KOVA_CT_WORKER_BIN"] = str(wrapper)

            # off: NEVER touches worker wrapper (0 invocations!) and computes ANS=126 ANS2=86 ANS3=44.
            if log_file.exists():
                log_file.unlink()
            exe_off = td / "prog_off"
            proc_off = subprocess.run(
                [str(u7_kova), "build", "--ct-jit=off", str(src), "-o", str(exe_off)],
                cwd=td_s, env=env_real, text=True, capture_output=True, timeout=90,
            )
            self.assertEqual(proc_off.returncode, 0, proc_off.stderr)
            self.assertFalse(log_file.exists(), "off mode MUST NOT invoke worker binary!")
            run_off = subprocess.run([str(exe_off)], text=True, capture_output=True, timeout=10)
            self.assertEqual(run_off.stdout.strip(), "ANS=126 ANS2=86 ANS3=44")

            # on: probes AND dispatches real worker evals for all 3 user const globals!
            exe_on = td / "prog_on"
            proc_on = subprocess.run(
                [str(u7_kova), "build", "--ct-jit=on", str(src), "-o", str(exe_on)],
                cwd=td_s, env=env_real, text=True, capture_output=True, timeout=90,
            )
            self.assertEqual(proc_on.returncode, 0, proc_on.stderr)
            calls_on = log_file.read_text(encoding="utf-8").splitlines()
            self.assertGreaterEqual(len(calls_on), 4, f"expected --probe + 3 real const evals, got {calls_on}")
            run_on = subprocess.run([str(exe_on)], text=True, capture_output=True, timeout=10)
            self.assertEqual(run_on.stdout.strip(), "ANS=126 ANS2=86 ANS3=44")

            # diff: probes AND dispatches real worker evals with differential verification!
            log_file.unlink()
            exe_diff = td / "prog_diff"
            proc_diff = subprocess.run(
                [str(u7_kova), "build", "--ct-jit=diff", str(src), "-o", str(exe_diff)],
                cwd=td_s, env=env_real, text=True, capture_output=True, timeout=90,
            )
            self.assertEqual(proc_diff.returncode, 0, proc_diff.stderr)
            calls_diff = log_file.read_text(encoding="utf-8").splitlines()
            self.assertGreaterEqual(len(calls_diff), 4, f"expected --probe + 3 real diff evals, got {calls_diff}")
            run_diff = subprocess.run([str(exe_diff)], text=True, capture_output=True, timeout=10)
            self.assertEqual(run_diff.stdout.strip(), "ANS=126 ANS2=86 ANS3=44")

            # Terra R5 [P1 #1]: Unsupported foldable const fn (with `while`) MUST fail closed
            # under --ct-jit=on and --ct-jit=diff (never silently bypass worker!), while off passes.
            src_unsup = td / "unsup.kova"
            src_unsup.write_text(
                "package main\n"
                "const fn sum_loop(n: i64) -> i64 {\n"
                "    let mut i: i64 = 0\n"
                "    let mut acc: i64 = 0\n"
                "    while i < n { acc += i; i += 1 }\n"
                "    return acc\n"
                "}\n"
                "const L: i64 = sum_loop(5)\n"
                "fn main() -> i32 { println(f\"{L}\"); return 0 }\n",
                encoding="utf-8",
            )
            proc_unsup_off = subprocess.run(
                [str(u7_kova), "check", "--ct-jit=off", str(src_unsup)],
                cwd=td_s, env=env_real, text=True, capture_output=True, timeout=60,
            )
            self.assertEqual(proc_unsup_off.returncode, 0, proc_unsup_off.stderr)
            for mode in ("on", "diff"):
                proc_unsup = subprocess.run(
                    [str(u7_kova), "check", f"--ct-jit={mode}", str(src_unsup)],
                    cwd=td_s, env=env_real, text=True, capture_output=True, timeout=60,
                )
                self.assertNotEqual(proc_unsup.returncode, 0, f"unsupported const fn must fail closed on --ct-jit={mode}!")
                self.assertIn("CT-JIT:", proc_unsup.stderr)

            # Terra R6 [P1 #1]: Non-CT-IR scalar const (`u8`) MUST fail closed with E0202 on on/diff, pass on off!
            src_u8 = td / "u8_const.kova"
            src_u8.write_text(
                "package main\n"
                "const fn byte_val() -> u8 { return 7 }\n"
                "const X: u8 = byte_val()\n"
                "fn main() -> i32 { println(f\"{X}\"); return 0 }\n",
                encoding="utf-8",
            )
            proc_u8_off = subprocess.run(
                [str(u7_kova), "check", "--ct-jit=off", str(src_u8)],
                cwd=td_s, env=env_real, text=True, capture_output=True, timeout=60,
            )
            self.assertEqual(proc_u8_off.returncode, 0, proc_u8_off.stderr)
            for mode in ("on", "diff"):
                proc_u8 = subprocess.run(
                    [str(u7_kova), "check", f"--ct-jit={mode}", str(src_u8)],
                    cwd=td_s, env=env_real, text=True, capture_output=True, timeout=60,
                )
                self.assertNotEqual(proc_u8.returncode, 0, f"u8 const must fail closed on --ct-jit={mode}!")
                self.assertIn("E0202", proc_u8.stderr)
                self.assertIn("CT-JIT:", proc_u8.stderr)

            # Terra R6 [P1 #2]: Nested `return` inside a `let` initializer MUST fail closed on on/diff, pass on off!
            src_nested_ret = td / "nested_ret.kova"
            src_nested_ret.write_text(
                "package main\n"
                "const fn early_in_let(cond: bool) -> i64 {\n"
                "    let x = if cond { return 7 } else { 1 }\n"
                "    return x + 1\n"
                "}\n"
                "const R: i64 = early_in_let(true)\n"
                "fn main() -> i32 { println(f\"{R}\"); return 0 }\n",
                encoding="utf-8",
            )
            proc_nr_off = subprocess.run(
                [str(u7_kova), "check", "--ct-jit=off", str(src_nested_ret)],
                cwd=td_s, env=env_real, text=True, capture_output=True, timeout=60,
            )
            self.assertEqual(proc_nr_off.returncode, 0, proc_nr_off.stderr)
            for mode in ("on", "diff"):
                proc_nr = subprocess.run(
                    [str(u7_kova), "check", f"--ct-jit={mode}", str(src_nested_ret)],
                    cwd=td_s, env=env_real, text=True, capture_output=True, timeout=60,
                )
                self.assertNotEqual(proc_nr.returncode, 0, f"nested return in let must fail closed on --ct-jit={mode}!")
                self.assertIn("E0202", proc_nr.stderr)
                self.assertIn("nested return", proc_nr.stderr)

            # 4. Tampered worker (valid canonical 104B CTJ2 EVAL_RESULT returning 999):
            #    - diff MUST FAIL CLOSED with differential mismatch!
            #    - on ACTUALLY consumes worker output (ANS=999 ANS2=999 ANS3=999)!
            tampered = td / "tampered_worker.py"
            tampered.write_text(
                "#!/usr/bin/env python3\n"
                "import struct, sys\n"
                "if len(sys.argv) >= 2 and sys.argv[1] == '--probe':\n"
                "    print('KOVA_CT_WORKER_V1 arch=aarch64 confined=1 wx=1')\n"
                "    sys.exit(0)\n"
                "inp, out = sys.stdin.buffer, sys.stdout.buffer\n"
                "def read_exact(n):\n"
                "    b = b''\n"
                "    while len(b) < n:\n"
                "        c = inp.read(n - len(b))\n"
                "        if not c: sys.exit(0)\n"
                "        b += c\n"
                "    return b\n"
                "def send(kind, payload):\n"
                "    out.write(b'KSBX' + struct.pack('<II', kind, len(payload)) + payload)\n"
                "    out.flush()\n"
                "while True:\n"
                "    hdr = read_exact(12)\n"
                "    magic, kind, plen = struct.unpack('<4sII', hdr)\n"
                "    if plen: read_exact(plen)\n"
                "    if kind == 10: send(11, b'')\n"
                "    elif kind == 12:\n"
                "        # Exact canonical 104B CTJ2 CtWireInvokeResponse + 24B trailer\n"
                "        rp = b'CTJ2' + struct.pack('<IIIQIIIIQQIIQQ',\n"
                "            2, 2, 64, 1, 0, 0, 2, 0, 999, 0, 0, 0, 0, 0)\n"
                "        rp += struct.pack('<IQIII', 0, 0, 0, 0, 0)\n"
                "        send(15, rp)\n"
                "    elif kind == 18:\n"
                "        send(19, b''); sys.exit(0)\n",
                encoding="utf-8",
            )
            tampered.chmod(0o755)
            env_tamp = env.copy()
            env_tamp["KOVA_CT_WORKER_BIN"] = str(tampered)
            proc_tamp_diff = subprocess.run(
                [str(u7_kova), "check", "--ct-jit=diff", str(src)],
                cwd=td_s, env=env_tamp, text=True, capture_output=True, timeout=60,
            )
            self.assertNotEqual(proc_tamp_diff.returncode, 0, "diff MUST fail closed on tampered worker!")
            self.assertIn("differential mismatch", proc_tamp_diff.stderr)

            exe_tamp = td / "prog_tamp_on"
            proc_tamp_on = subprocess.run(
                [str(u7_kova), "build", "--ct-jit=on", str(src), "-o", str(exe_tamp)],
                cwd=td_s, env=env_tamp, text=True, capture_output=True, timeout=90,
            )
            self.assertEqual(proc_tamp_on.returncode, 0, proc_tamp_on.stderr)
            run_tamp_on = subprocess.run([str(exe_tamp)], text=True, capture_output=True, timeout=10)
            self.assertEqual(
                run_tamp_on.stdout.strip(), "ANS=999 ANS2=999 ANS3=999",
                f"--ct-jit=on must consume worker result, got {run_tamp_on.stdout!r}",
            )

            # 4b. Terra R5 [P1 #2]: Malformed EVAL_RESULT payloads with status=0 and valid tag/val
            #     MUST fail closed on --ct-jit=on and kill/reap the worker!
            bad_payload_cases = [
                ("legacy_ctj1_magic", "b'CTJ1' + struct.pack('<IIIQIIIIQQIIQQ', 1, 2, 64, 1, 0, 0, 2, 0, 126, 0, 0, 0, 0, 0) + struct.pack('<IQIII', 0, 0, 0, 0, 0)"),
                ("bad_magic", "b'XXXX' + struct.pack('<IIIQIIIIQQIIQQ', 2, 2, 64, 1, 0, 0, 2, 0, 126, 0, 0, 0, 0, 0) + struct.pack('<IQIII', 0, 0, 0, 0, 0)"),
                ("bad_version", "b'CTJ2' + struct.pack('<IIIQIIIIQQIIQQ', 1, 2, 64, 1, 0, 0, 2, 0, 126, 0, 0, 0, 0, 0) + struct.pack('<IQIII', 0, 0, 0, 0, 0)"),
                ("bad_msg_kind", "b'CTJ2' + struct.pack('<IIIQIIIIQQIIQQ', 2, 9, 64, 1, 0, 0, 2, 0, 126, 0, 0, 0, 0, 0) + struct.pack('<IQIII', 0, 0, 0, 0, 0)"),
                ("bad_payload_len", "b'CTJ2' + struct.pack('<IIIQIIIIQQIIQQ', 2, 2, 60, 1, 0, 0, 2, 0, 126, 0, 0, 0, 0, 0) + struct.pack('<IQIII', 0, 0, 0, 0, 0)"),
                ("bad_inv_id", "b'CTJ2' + struct.pack('<IIIQIIIIQQIIQQ', 2, 2, 64, 77, 0, 0, 2, 0, 126, 0, 0, 0, 0, 0) + struct.pack('<IQIII', 0, 0, 0, 0, 0)"),
                ("bad_vflags", "b'CTJ2' + struct.pack('<IIIQIIIIQQIIQQ', 2, 2, 64, 1, 0, 0, 2, 1, 126, 0, 0, 0, 0, 0) + struct.pack('<IQIII', 0, 0, 0, 0, 0)"),
                ("bad_vhi", "b'CTJ2' + struct.pack('<IIIQIIIIQQIIQQ', 2, 2, 64, 1, 0, 0, 2, 0, 126, 1, 0, 0, 0, 0) + struct.pack('<IQIII', 0, 0, 0, 0, 0)"),
                ("trailing_byte", "b'CTJ2' + struct.pack('<IIIQIIIIQQIIQQ', 2, 2, 64, 1, 0, 0, 2, 0, 126, 0, 0, 0, 0, 0) + struct.pack('<IQIII', 0, 0, 0, 0, 0) + b'\\x00'"),
                ("truncated_80b", "b'CTJ2' + struct.pack('<IIIQIIIIQQIIQQ', 2, 2, 64, 1, 0, 0, 2, 0, 126, 0, 0, 0, 0, 0)"),
            ]
            for cname, cexpr in bad_payload_cases:
                mpid_file = td / f"mal_{cname}.pid"
                mal = td / f"mal_{cname}.py"
                mal.write_text(
                    "#!/usr/bin/env python3\n"
                    "import os, struct, sys, time\n"
                    "if len(sys.argv) >= 2 and sys.argv[1] == '--probe':\n"
                    "    print('KOVA_CT_WORKER_V1 arch=aarch64 confined=1 wx=1')\n"
                    "    sys.exit(0)\n"
                    f"open({str(mpid_file)!r}, 'w').write(str(os.getpid()))\n"
                    "inp, out = sys.stdin.buffer, sys.stdout.buffer\n"
                    "def read_exact(n):\n"
                    "    b = b''\n"
                    "    while len(b) < n:\n"
                    "        c = inp.read(n - len(b))\n"
                    "        if not c: sys.exit(0)\n"
                    "        b += c\n"
                    "    return b\n"
                    "def send(kind, payload):\n"
                    "    out.write(b'KSBX' + struct.pack('<II', kind, len(payload)) + payload)\n"
                    "    out.flush()\n"
                    "hdr = read_exact(12); _, kind, plen = struct.unpack('<4sII', hdr)\n"
                    "if plen: read_exact(plen)\n"
                    "send(11, b'')\n"
                    "hdr = read_exact(12); _, kind, plen = struct.unpack('<4sII', hdr)\n"
                    "if plen: read_exact(plen)\n"
                    f"send(15, {cexpr})\n"
                    "time.sleep(30)\n",
                    encoding="utf-8",
                )
                mal.chmod(0o755)
                env_mal = env.copy()
                env_mal["KOVA_CT_WORKER_BIN"] = str(mal)
                proc_mal = subprocess.run(
                    [str(u7_kova), "check", "--ct-jit=on", str(src)],
                    cwd=td_s, env=env_mal, text=True, capture_output=True, timeout=15,
                )
                self.assertNotEqual(proc_mal.returncode, 0, f"malformed result {cname} must fail closed on --ct-jit=on!")
                self.assertIn("CT-JIT:", proc_mal.stderr, f"missing CT-JIT error for {cname}: {proc_mal.stderr}")
                if mpid_file.exists():
                    mpid = int(mpid_file.read_text(encoding="utf-8").strip())
                    try:
                        os.kill(mpid, 0)
                        self.fail(f"malformed worker {cname} PID {mpid} was NOT killed!")
                    except ProcessLookupError:
                        pass

            # 5. Terra R4 [P1 #3]: Stalled worker passing --probe MUST be SIGKILLed in bounded time!
            import time as _time
            for stage in ("hello", "eval"):
                pid_file = td / f"stall_{stage}.pid"
                staller = td / f"stall_{stage}.py"
                staller.write_text(
                    "#!/usr/bin/env python3\n"
                    "import os, struct, sys, time\n"
                    "if len(sys.argv) >= 2 and sys.argv[1] == '--probe':\n"
                    "    print('KOVA_CT_WORKER_V1 arch=aarch64 confined=1 wx=1')\n"
                    "    sys.exit(0)\n"
                    f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
                    f"if {stage!r} == 'hello':\n"
                    "    time.sleep(60)\n"
                    "inp, out = sys.stdin.buffer, sys.stdout.buffer\n"
                    "hdr = inp.read(12)\n"
                    "out.write(b'KSBX' + struct.pack('<II', 11, 0)); out.flush()\n"
                    "time.sleep(60)\n",
                    encoding="utf-8",
                )
                staller.chmod(0o755)
                env_st = env.copy()
                env_st["KOVA_CT_WORKER_BIN"] = str(staller)
                t0 = _time.monotonic()
                proc_st = subprocess.run(
                    [str(u7_kova), "check", "--ct-jit=on", str(src)],
                    cwd=td_s, env=env_st, text=True, capture_output=True, timeout=15,
                )
                elapsed = _time.monotonic() - t0
                self.assertNotEqual(proc_st.returncode, 0, f"stalled({stage}) worker must fail closed!")
                self.assertIn("CT-JIT:", proc_st.stderr)
                self.assertLess(elapsed, 10.0, f"stalled({stage}) worker hung compiler ({elapsed:.2f}s)!")
                if pid_file.exists():
                    spid = int(pid_file.read_text(encoding="utf-8").strip())
                    try:
                        os.kill(spid, 0)
                        self.fail(f"stalled({stage}) worker PID {spid} was NOT killed!")
                    except ProcessLookupError:
                        pass

            # Invalid mode rejected.
            bad = subprocess.run(
                [str(u7_kova), "check", "--ct-jit=bogus", str(src)],
                cwd=td_s, env=env, text=True, capture_output=True, timeout=60,
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("CT-JIT:", bad.stderr)
            self.assertIn("--ct-jit", bad.stderr)

    def test_e2e_4_surfaces_x64_faults_1200_diff_and_lsp_auto_retire(self) -> None:
        run = _build_and_run_u7_project(MAIN_E2E_ALL_KOVA, run_timeout=180)
        self.assertIn("U7_ALL_ASTRA_R1_FIXES_AND_1200_DIFF_OK", run.stdout)

    def test_real_production_worker_and_broker_ipc_crash_respawn(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kova-u7-broker-") as td_s:
            td = Path(td_s)
            worker_src = ROOT / "compiler" / "ct_jit" / "worker" / "ct_worker_main.kova"
            _stage_u7_workspace(td, entry_src=worker_src)
            worker_bin = _build_u7_bin(td, "ct_worker_main")

            # Verify real --probe contract directly (exact single-line format).
            probe = subprocess.run([str(worker_bin), "--probe"], text=True, capture_output=True, timeout=10)
            self.assertEqual(probe.returncode, 0, probe.stderr)
            self.assertRegex(probe.stdout, r"^KOVA_CT_WORKER_V1 arch=\S+ confined=1 wx=1\r?\n$")

            # Verify real confinement enforcement: pre-allocated ExecArena works
            # inside Seatbelt (deny default) while forbidden FS read fails!
            if sys.platform == "darwin":
                confine_code = """
package main
import std.collections.{Vec}
import kova_sandbox.{SandboxPolicy, apply_self_confinement}
import stage1.comptime.contract.{CtFuelSchedule}
import stage1.ct_jit.host_services.{CtHostState}
import stage1.ct_jit.ct_ir.{CtIrProgram, CtIrFunc, CtIrInst, CtHostQuerySnapshot, CTOP_LOAD_ARG, CTOP_ADD_CHECKED}
import stage1.ct_jit.host_abi.{CT_VAL_I64}
import stage1.ct_jit.worker.ct_worker.{CtWorkerRuntime}
import stage1.dev_cache.shm_zero_copy_comptime.{ComptimeWorldEntry}
import stage1.storage.vec.{DomainVec}
extern "C" fn kova_ct_pal_probe_open_ro(path: *const u8, path_len: u64) -> i32
fn main() -> i32 {
    let mut rt = CtWorkerRuntime.new(2097152) catch { return 1 }
    let mut pol = SandboxPolicy.ct_jit_worker()
    pol.memory_limit_mib = 0
    pol.require_os_confinement = true
    let _ = apply_self_confinement(pol) catch { return 2 }
    rt.mark_confinement_installed()
    let probe_path = "/etc/hosts".as_bytes()
    if unsafe {
        kova_ct_pal_probe_open_ro(
            ptr.from_addr[*const u8](builtin.addr(&probe_path[0])),
            builtin.lossy_to[u64](probe_path.len()),
        )
    } != 0 { return 3 }
    let mut f = CtIrFunc.new(1, 2, 3)
    f.push(CtIrInst.load_arg(0, 0)); f.push(CtIrInst.load_arg(1, 1))
    f.push(CtIrInst.bin(CTOP_ADD_CHECKED, 2, 0, 1)); f.push(CtIrInst.ret(2, CT_VAL_I64))
    let mut p = CtIrProgram.new(1); p.add_func(move f)
    let mut a = Vec[i64].new(); a.push(19); a.push(23)
    let mut hs = CtHostState.new(1, 0x443, 1000, 16, 65536, 16, 42)
    let tr = rt.compile_and_execute(p, a, hs, Vec[CtHostQuerySnapshot].new(), CtFuelSchedule.v1(), 2, 1) catch { return 4 }
    if tr.status != 0 || tr.value_bits != 42 { return 5 }
    println("SEATBELT_ENFORCED_AND_EXEC_OK")
    return 0
}
"""
                c_dir = td / "confine_check"
                c_dir.mkdir()
                _stage_u7_workspace(c_dir, main_code=confine_code)
                c_bin = _build_u7_bin(c_dir, "confine_check")
                c_run = subprocess.run([str(c_bin)], text=True, capture_output=True, timeout=15)
                self.assertEqual(c_run.returncode, 0, f"confinement check failed: {c_run.stdout} {c_run.stderr}")
                self.assertIn("SEATBELT_ENFORCED_AND_EXEC_OK", c_run.stdout)

            # Tiny silent/stalling worker stub for poll(2) watchdog timeout certification:
            # replies HELLO_ACK to HELLO, then sleeps silently on EVAL_REQUEST.
            stall_script = td / "stall_worker.py"
            stall_script.write_text(
                "#!/usr/bin/env python3\n"
                "import struct, sys, time\n"
                "hdr = sys.stdin.buffer.read(12)\n"
                "sys.stdout.buffer.write(b'KSBX' + struct.pack('<II', 11, 0))\n"
                "sys.stdout.buffer.flush()\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            stall_script.chmod(0o755)

            # Now compile a driver using the REAL production `ct_broker.kova`!
            broker_driver = f'''
package main
import stage1.comptime.contract.{{CtInvocationKind}}
import stage1.comptime.capabilities.{{ct_capabilities_for_kind}}
import stage1.ct_jit.host_abi.{{CT_VAL_I64, CT_STATUS_SUCCESS, CT_STATUS_FUEL_EXHAUSTED}}
import stage1.ct_jit.protocol.{{CtWireInvokeRequest}}
import stage1.ct_jit.ct_ir.{{CtIrProgram, CtIrFunc, CtIrInst, CTOP_ADD_CHECKED, CTOP_MUL_CHECKED}}
import stage1.ct_jit.worker.ct_broker.{{CtBroker}}
import stage1.dev_cache.shm_zero_copy_comptime.{{ComptimeWorldEntry}}
import stage1.storage.vec.{{DomainVec}}
import std.collections.{{Vec}}

@cfg(target_os: "macos")
extern "C" fn kill(pid: i32, sig: i32) -> i32
@cfg(target_os: "linux")
extern "C" fn kill(pid: i32, sig: i32) -> i32

fn main() -> i32 {{
    let mut broker = CtBroker.new("{worker_bin}", 5000)
    broker.spawn() catch |e| {{ println("SPAWN ERR: " + e); return 1 }}
    let pid1 = broker.pid
    assert(pid1 > 1)

    let caps = ct_capabilities_for_kind(CtInvocationKind.ComptimeFn)
    let mut f = CtIrFunc.new(1, 2, 4)
    f.push(CtIrInst.load_arg(0, 0))
    f.push(CtIrInst.load_arg(1, 1))
    f.push(CtIrInst.bin(CTOP_ADD_CHECKED, 2, 0, 1))
    f.push(CtIrInst.const_i64(3, 10))
    f.push(CtIrInst.bin(CTOP_MUL_CHECKED, 2, 2, 3))
    f.push(CtIrInst.ret(2, CT_VAL_I64))
    let mut prog = CtIrProgram.new(1); prog.add_func(move f)

    let mut args1 = Vec[i64].new(); args1.push(3); args1.push(4)
    let req1 = CtWireInvokeRequest {{
        invocation_id: 1, revision_id: 1, invocation_kind: 2, depth_budget: 16,
        capabilities_mask: caps, fuel_budget: 1000, arena_budget_bytes: 65536,
        fn_logic_digest: 1, args_digest: 2,
    }}
    let r1 = broker.eval(req1, prog, args1) catch |e| {{ println("EVAL1 ERR: " + e); return 2 }}
    assert_eq(r1.status, CT_STATUS_SUCCESS)
    assert_eq(r1.value_bits, 70)

    // Infinite loop -> FuelExhausted while SAME worker PID stays healthy!
    let mut inf_f = CtIrFunc.new(1, 0, 2)
    inf_f.push(CtIrInst.label(0)); inf_f.push(CtIrInst.jump(0))
    let mut inf_p = CtIrProgram.new(1); inf_p.add_func(move inf_f)
    let req_inf = CtWireInvokeRequest {{
        invocation_id: 2, revision_id: 1, invocation_kind: 2, depth_budget: 8,
        capabilities_mask: caps, fuel_budget: 25, arena_budget_bytes: 65536,
        fn_logic_digest: 2, args_digest: 0,
    }}
    let no_args = Vec[i64].new()
    let r_inf = broker.eval(req_inf, inf_p, no_args) catch |e| {{ println("INF ERR: " + e); return 3 }}
    assert_eq(r_inf.status, CT_STATUS_FUEL_EXHAUSTED)
    assert_eq(r_inf.fuel_used, 25)
    assert_eq(broker.pid, pid1)

    broker.retire_revision() catch |e| {{ println("RETIRE ERR: " + e); return 4 }}

    // Simulate hard crash (SIGKILL) -> broker detects EOF and auto-respawns!
    let _ = unsafe {{ kill(builtin.lossy_to[i32](pid1), 9) }}
    let crash_res = broker.eval(req1, prog, args1)
    assert(crash_res.is_err())
    assert(broker.alive)
    assert(broker.pid != pid1)
    assert_eq(broker.supervisor.respawn_count, 1)

    // Subsequent request succeeds cleanly on respawned worker!
    let mut args2 = Vec[i64].new(); args2.push(20); args2.push(22)
    let mut f2 = CtIrFunc.new(1, 2, 4)
    f2.push(CtIrInst.load_arg(0, 0)); f2.push(CtIrInst.load_arg(1, 1))
    f2.push(CtIrInst.bin(CTOP_ADD_CHECKED, 2, 0, 1)); f2.push(CtIrInst.ret(2, CT_VAL_I64))
    let mut p2 = CtIrProgram.new(1); p2.add_func(move f2)
    let r2 = broker.eval(req1, p2, args2) catch |e| {{ println("EVAL2 ERR: " + e); return 5 }}
    assert_eq(r2.status, CT_STATUS_SUCCESS)
    assert_eq(r2.value_bits, 42)
    broker.shutdown()

    // Terra R3 [P1 #3]: Short deadline (5ms) fast eval succeeds without premature poll(0) timeout!
    // Spawn with normal timeout so fork+exec+Seatbelt sandbox_init finishes (~11ms on Darwin).
    let mut fast_broker = CtBroker.new("{worker_bin}", 1000)
    fast_broker.spawn() catch |e| {{ println("FAST SPAWN ERR: " + e); return 7 }}
    fast_broker.watchdog_ms = 5
    let r_fast = fast_broker.eval(req1, prog, args1) catch |e| {{ println("FAST EVAL ERR: " + e); return 8 }}
    assert_eq(r_fast.status, CT_STATUS_SUCCESS)
    assert_eq(r_fast.value_bits, 70)
    fast_broker.shutdown()

    // Terra R2 [P1 #2]: Stalled silent worker interrupted cleanly by poll(2) watchdog!
    let mut stall_broker = CtBroker.new("{stall_script}", 800)
    stall_broker.spawn() catch |e| {{ println("STALL SPAWN ERR: " + e); return 6 }}
    let stalled_pid = stall_broker.pid
    let stall_res = stall_broker.eval(req1, prog, args1)
    assert(stall_res.is_err())
    assert_eq(stall_broker.supervisor.timeout_count, 1)
    assert(stall_broker.supervisor.respawn_count >= 1)
    assert(stall_broker.pid != stalled_pid)
    stall_broker.kill_and_reap()

    println("U7_REAL_BROKER_AND_WORKER_OK")
    return 0
}}
'''
            driver_dir = td / "driver"
            driver_dir.mkdir()
            _stage_u7_workspace(driver_dir, main_code=broker_driver)
            driver_bin = _build_u7_bin(driver_dir, "broker_driver")
            env = os.environ.copy()
            env["KOVA_SOURCE_ROOT"] = str(ROOT)
            env["KOVA_STD_DIR"] = str(ROOT / "std")
            env["KOVA_BACKEND_RSP"] = BACKEND_RSP
            run = subprocess.run(
                [str(driver_bin)],
                cwd=str(driver_dir),
                env=env,
                text=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(
                run.returncode, 0,
                f"broker driver failed:\nSTDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}",
            )
            self.assertIn("U7_REAL_BROKER_AND_WORKER_OK", run.stdout)

    def test_u4_regression_suite_passes(self) -> None:
        env = os.environ.copy()
        env["KOVA_BIN"] = str(KOVA_BIN)
        env["KOVA_BACKEND_RSP"] = BACKEND_RSP
        proc = subprocess.run(
            ["python3", "-B", "-m", "unittest", "tests/ct_jit/test_u4_shared_primitives_and_ctjit_core.py"],
            cwd=str(ROOT),
            env=env,
            text=True,
            capture_output=True,
            timeout=240,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"U4 regression failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
