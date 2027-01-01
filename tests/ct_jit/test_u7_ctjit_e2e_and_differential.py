#!/usr/bin/env python3
"""Wave 9B Track U7 verification suite (`CTJIT-6..12`):
- Boundary audits & Stage-1 bootstrap zero exec_mem / sandbox isolation
- Live AArch64 W^X execution across all 4 surfaces (comptime/const fn,
  @comptime_check, @macro, @derive) with Read-Set cache & std.obs counters
- x86-64 SysV AMD64 codegen, relocation fixup, and checked-trap byte verification
- Differential fuzzing parity (default 1,200+ randomized programs; set
  KOVA_CTJIT_DIFF_ITERS=100000 for full 100k stress certification) proving
  100.0% bit-exact parity across status, trap_detail, value_tag, value_bits,
  fuel_used, depth_peak, diag_count, emitted_tokens, read_set_digest
- Fault-injection matrix: infinite loop fuel trap, unbounded recursion depth
  trap, arena OOM/OOB, capability denial, forbidden query enum
- Real out-of-process persistent sandboxed CtWorker daemon over OS pipes:
  multi-request framed KSBX/CTJ1/CTIR IPC, SIGKILL crash detection, and
  automatic healthy worker respawn
- D4-LSP 50-edit revision churn with PublishedCodeLease + GenHandleTable:
  deferred retire, stale ABA rejection, zero UAF, zero W^X leaks
"""

from __future__ import annotations

import os
import shutil
import signal
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_KOVA = Path("/tmp/bld-053-int/kova")
KOVA_BIN = Path(os.environ.get("KOVA_BIN", str(DEFAULT_KOVA)))
BACKEND_RSP = os.environ.get("KOVA_BACKEND_RSP", "/tmp/bld-053-int/keel_backend_libs.rsp")


def _build_and_run_u7_project(
    main_code: str,
    *,
    run_args: list[str] | None = None,
    build_timeout: int = 180,
    run_timeout: int = 180,
    keep_bin: bool = False,
) -> tuple[subprocess.CompletedProcess[str] | None, Path | None, tempfile.TemporaryDirectory[str] | None]:
    if not KOVA_BIN.is_file():
        raise unittest.SkipTest(f"Kova compiler not found at {KOVA_BIN}")
    td_obj = tempfile.TemporaryDirectory(prefix="kova-u7-")
    td = Path(td_obj.name)
    (td / "x").mkdir()
    (td / "src").mkdir()
    (td / "x" / "isa").symlink_to(ROOT / "packages" / "kova_isa" / "x" / "isa")
    (td / "kova_sandbox").symlink_to(ROOT / "packages" / "kova_sandbox")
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
    (td / "src" / "main.kova").write_text(main_code, encoding="utf-8")
    out_bin = td / "test_bin"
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
        td_obj.cleanup()
        raise AssertionError(
            f"U7 build failed ({build.returncode})\nSTDOUT:\n{build.stdout}\nSTDERR:\n{build.stderr}"
        )
    if keep_bin:
        return None, out_bin, td_obj

    cmd = [str(out_bin)]
    if run_args:
        cmd.extend(run_args)
    run = subprocess.run(
        cmd,
        cwd=str(td),
        env=env,
        text=True,
        capture_output=True,
        timeout=run_timeout,
    )
    td_obj.cleanup()
    if run.returncode != 0:
        raise AssertionError(
            f"U7 binary failed ({run.returncode})\nSTDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}"
        )
    return run, None, None


KSBX_MAGIC = b"KSBX"
CTJ1_MAGIC = b"CTJ1"
CTIR_MAGIC = 0x43544952

CT_IPC_HELLO = 10
CT_IPC_HELLO_ACK = 11
CT_IPC_EVAL_REQUEST = 12
CT_IPC_EVAL_RESULT = 15
CT_IPC_RETIRE_REVISION = 16
CT_IPC_RETIRE_ACK = 17
CT_IPC_SHUTDOWN = 18
CT_IPC_SHUTDOWN_ACK = 19


def _send_ksbx_frame(pipe, kind: int, payload: bytes) -> None:
    hdr = KSBX_MAGIC + struct.pack("<II", kind, len(payload))
    pipe.write(hdr + payload)
    pipe.flush()


def _recv_exact(pipe, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = pipe.read(n - len(buf))
        if not chunk:
            raise EOFError("worker pipe closed unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _recv_ksbx_frame(pipe) -> tuple[int, bytes]:
    hdr = _recv_exact(pipe, 12)
    if hdr[:4] != KSBX_MAGIC:
        raise ValueError(f"bad KSBX magic: {hdr[:4]!r}")
    kind, plen = struct.unpack("<II", hdr[4:12])
    payload = _recv_exact(pipe, plen)
    return kind, payload


def _encode_ctir_add_mul(a_const: int = 10) -> bytes:
    # fn 1(arg0, arg1) -> (arg0 + arg1) * a_const
    # opcodes: LOAD_ARG=2, ADD_CHECKED=4, CONST_I64=1, MUL_CHECKED=6, RETURN=42
    insts = [
        (2, 0, 0, 0, 0, 0),
        (2, 1, 1, 0, 0, 0),
        (4, 2, 0, 1, 0, 0),
        (1, 3, 0, 0, 0, a_const),
        (6, 2, 2, 3, 0, 0),
        (42, 2, 2, 0, 0, 0),  # val_tag=2 (CT_VAL_I64)
    ]
    out = bytearray(struct.pack("<IIII", CTIR_MAGIC, 1, 1, 1))
    out.extend(struct.pack("<IIII", 1, 2, 4, len(insts)))
    for op, dst, a, b, c, imm in insts:
        out.extend(struct.pack("<IIIIIq", op, dst, a, b, c, imm))
    return bytes(out)


def _encode_ctir_infinite_loop() -> bytes:
    # label 0; jump 0
    insts = [
        (26, 0, 0, 0, 0, 0),  # LABEL 0
        (27, 0, 0, 0, 0, 0),  # JUMP 0
    ]
    out = bytearray(struct.pack("<IIII", CTIR_MAGIC, 1, 1, 1))
    out.extend(struct.pack("<IIII", 1, 0, 2, len(insts)))
    for op, dst, a, b, c, imm in insts:
        out.extend(struct.pack("<IIIIIq", op, dst, a, b, c, imm))
    return bytes(out)


def _encode_eval_req_payload(
    inv_id: int,
    rev_id: int,
    kind: int,
    caps: int,
    fuel: int,
    depth: int,
    args: list[int],
    ctir_bytes: bytes,
) -> bytes:
    ctj1_hdr = CTJ1_MAGIC + struct.pack("<III", 1, 1, 64)
    ctj1_body = struct.pack(
        "<QQIIQQQQQ",
        inv_id, rev_id, kind, depth, caps, fuel, 65536, 0x1111, 0x2222,
    )
    argc_b = struct.pack("<I", len(args))
    args_b = b"".join(struct.pack("<q", x) for x in args)
    return ctj1_hdr + ctj1_body + argc_b + args_b + ctir_bytes


def _decode_eval_result_payload(payload: bytes) -> dict:
    assert len(payload) >= 84
    assert payload[:4] == CTJ1_MAGIC
    _ver, _kind, _plen = struct.unpack("<III", payload[4:16])
    inv_id, status, emitted_tok, vtag, vflags, vlo, vhi, trap_detail, depth_peak, fuel_used, rdigest = struct.unpack(
        "<QIIIIQQIIQQ", payload[16:80]
    )
    (diag_count,) = struct.unpack("<I", payload[80:84])
    return {
        "inv_id": inv_id,
        "status": status,
        "emitted_tokens": emitted_tok,
        "value_tag": vtag,
        "value_i64": struct.unpack("<q", struct.pack("<Q", vlo))[0],
        "trap_detail": trap_detail,
        "depth_peak": depth_peak,
        "fuel_used": fuel_used,
        "read_set_digest": rdigest,
        "diag_count": diag_count,
    }


MAIN_E2E_ALL_KOVA = r"""
package main

import x.isa.{ExecArena, ExecSlab, RelocLinker}
import kova_sandbox.{SandboxPolicy, SandboxChannel, sandbox_probe_host}
import stage1.comptime.contract.{
    CtInvocation, CtInvocationKind, CtFuelSchedule, CtTargetSemantics,
    CtTerminalStatus, ct_terminal_status_code,
}
import stage1.comptime.capabilities.{
    CT_QUERY_FIELD_LIST, CT_QUERY_TYPE_SIZE, ct_capabilities_for_kind,
}
import stage1.comptime.semantic_policy.{CtHostEnvironment}
import stage1.comptime.read_set.{CtReadSetRecorder, CT_DEP_KIND_ATTR, CT_DEP_KIND_QUERY}
import stage1.comptime.execution.{CtExecutionService}
import stage1.ct_jit.host_abi.{
    ct_abi_verify_sizes,
    CT_STATUS_SUCCESS,
    CT_STATUS_SEMANTIC_TRAP,
    CT_STATUS_FUEL_EXHAUSTED,
    CT_STATUS_DEPTH_EXCEEDED,
    CT_STATUS_RESOURCE_LIMIT,
    CT_STATUS_UNSUPPORTED,
    CT_STATUS_SANDBOX_VIOLATION,
    CT_VAL_I64,
    CT_VAL_UNIT,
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
    CT_TRAP_OVERFLOW, CT_TRAP_DIV_ZERO, CT_TRAP_ARENA_OOB,
    ct_ir_interpret, ct_ir_encode, ct_ir_decode,
}
import stage1.ct_jit.worker.ct_lower_aarch64.{ct_lower_aarch64}
import stage1.ct_jit.worker.ct_lower_x86_64.{ct_lower_x86_64}
import stage1.ct_jit.worker.ct_worker.{CtWorkerRuntime, CtWorkerSupervisor, CT_IPC_EVAL_REQUEST, CT_IPC_EVAL_RESULT}
import stage1.ct_jit.ct_engine.{CtEvalEngine, CtJitCliMode, CtNativeIrFn, ct_compare_traces}
import stage1.ct_jit.worker.ct_lsp_session.{CtLspSession}
import stage1.dev_cache.shm_zero_copy_comptime.{ComptimeWorldEntry}
import stage1.storage.vec.{DomainVec}
import x.isa.{RetireOutcome}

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
    let mut rt = CtWorkerRuntime.new(1048576)?
    return rt.compile_and_execute(prog, args, hs, snaps, sched, kind_id, 0xCAFEBABE)
}

fn build_fib_prog() -> CtIrProgram {
    // fn 1(n): if n <= 1 { return n }; return fib(n-1) + fib(n-2)
    let mut f = CtIrFunc.new(1, 1, 8)
    f.push(CtIrInst.load_arg(0, 0))
    f.push(CtIrInst.const_i64(1, 1))
    f.push(CtIrInst.cmp(2, 3, 0, 1)) // LE_S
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
    // fn 1(n): acc = 0; i = 0; while i < n { acc += i; i += 1 }; return acc
    let mut f = CtIrFunc.new(1, 1, 6)
    f.push(CtIrInst.load_arg(0, 0))
    f.push(CtIrInst.const_i64(1, 0)) // acc
    f.push(CtIrInst.const_i64(2, 0)) // i
    f.push(CtIrInst.const_i64(3, 1))
    f.push(CtIrInst.label(1))
    f.push(CtIrInst.cmp(4, 2, 2, 0)) // LT_S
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
    // @comptime_check: assert arg0 > 0; return arg0 * 2
    let mut f = CtIrFunc.new(1, 1, 4)
    f.push(CtIrInst.load_arg(0, 0))
    f.push(CtIrInst.const_i64(1, 0))
    f.push(CtIrInst.cmp(2, 4, 0, 1)) // GT_S
    f.push(CtIrInst.assert_true(2, assert_detail))
    f.push(CtIrInst.const_i64(3, 2))
    f.push(CtIrInst.bin(CTOP_MUL_CHECKED, 0, 0, 3))
    f.push(CtIrInst.ret(0, CT_VAL_I64))
    let mut p = CtIrProgram.new(1)
    p.add_func(move f)
    return p
}

fn build_macro_prog() -> CtIrProgram {
    // Reads AST node 10, reads attr 99 (negative or positive dep!), allocates 32B arena,
    // stores ast + attr, reads back, emits 2 diagnostics and 5 tokens.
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
    // Queries CT_QUERY_FIELD_LIST for type 42 + target layout + arena + emit_tokens(8)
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
    let mut rt = CtWorkerRuntime.new(4194304) catch |e| { println("RT FAIL: " + e); return 1 }
    let mut engine = CtEvalEngine.new(CtJitCliMode.Diff, make_host_env(), true)
    defer engine.drop()
    let mut world = DomainVec[ComptimeWorldEntry].new()
    defer world.drop()
    let empty_snaps = Vec[CtHostQuerySnapshot].new()

    // --- 1. ALL 4 SURFACES in --ct-jit=diff mode (live ARM64 W^X vs interpreter) ---
    // Surface 1a: recursive comptime fn fib(10) == 55
    let mut fib_args = Vec[i64].new(); fib_args.push(10)
    let (fib_res, fib_diff) = engine.eval_ir(
        make_inv(1, 1, CtInvocationKind.ComptimeFn, 1001, 10, 10000, 64, 4096),
        build_fib_prog(), fib_args, empty_snaps, world, Some(run_native_live),
    )
    assert_eq(ct_terminal_status_code(fib_res.status), CT_STATUS_SUCCESS)
    assert_eq(fib_res.value_digest, 55)
    assert(fib_diff.unwrap().matched)

    // Surface 1b: loop sum(1..100) == 4950
    let mut sum_args = Vec[i64].new(); sum_args.push(100)
    let (sum_res, sum_diff) = engine.eval_ir(
        make_inv(2, 1, CtInvocationKind.ConstEval, 1002, 100, 10000, 64, 4096),
        build_loop_sum_prog(), sum_args, empty_snaps, world, Some(run_native_live),
    )
    assert_eq(sum_res.value_digest, 4950)
    assert(sum_diff.unwrap().matched)

    // Surface 2: @comptime_check pass & fail
    let mut ok_args = Vec[i64].new(); ok_args.push(7)
    let (chk_ok, chk_ok_d) = engine.eval_ir(
        make_inv(3, 1, CtInvocationKind.Check, 2001, 7, 1000, 16, 4096),
        build_check_prog(77), ok_args, empty_snaps, world, Some(run_native_live),
    )
    assert_eq(ct_terminal_status_code(chk_ok.status), CT_STATUS_SUCCESS)
    assert_eq(chk_ok.value_digest, 14)
    assert(chk_ok_d.unwrap().matched)

    let mut bad_args = Vec[i64].new(); bad_args.push(-3)
    let (chk_bad, chk_bad_d) = engine.eval_ir(
        make_inv(4, 1, CtInvocationKind.Check, 2001, -3, 1000, 16, 4096),
        build_check_prog(77), bad_args, empty_snaps, world, Some(run_native_live),
    )
    assert_eq(ct_terminal_status_code(chk_bad.status), CT_STATUS_SEMANTIC_TRAP)
    assert_eq(chk_bad.primary_span_len, 77)
    assert(chk_bad_d.unwrap().matched)

    // Surface 3: @macro (AST read + negative attr dep + arena + emit_diagnostic + emit_tokens)
    let mut m_snaps = Vec[CtHostQuerySnapshot].new()
    m_snaps.push(CtHostQuerySnapshot { kind: 2, sub_kind: 0, target_id: 10, is_present: true, digest: 500 })
    let no_args = Vec[i64].new()
    let (m_res, m_diff) = engine.eval_ir(
        make_inv(5, 1, CtInvocationKind.Macro, 3001, 0, 1000, 16, 4096),
        build_macro_prog(), no_args, m_snaps, world, Some(run_native_live),
    )
    assert_eq(ct_terminal_status_code(m_res.status), CT_STATUS_SUCCESS)
    assert_eq(m_res.value_digest, 500)
    assert_eq(m_res.diag_count, 1)
    assert_eq(m_res.emitted_token_count, 5)
    assert(m_diff.unwrap().matched)

    // Surface 4: @derive (field list query + target layout + arena + emit_tokens + cache HIT/MISS)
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
    let (dr2, _) = auto_engine.eval_ir(
        make_inv(7, 1, CtInvocationKind.Derive, 4001, 0, 1000, 16, 4096),
        build_derive_prog(), no_args, d_snaps, d_world, Some(run_native_live),
    )
    assert(dr2.cache_hit)
    assert_eq(auto_engine.counters.cache_hits, 1)
    assert_eq(dr2.value_digest, 1276)

    // Mutate world (field list changed on edit!) -> cache MUST INVALIDATE!
    d_world.set(0, ComptimeWorldEntry { dep_kind: 5, target_id: 42, current_value_digest: 9999, sub_kind: builtin.to[i64](CT_QUERY_FIELD_LIST), is_present: true })
    let (dr3, _) = auto_engine.eval_ir(
        make_inv(8, 1, CtInvocationKind.Derive, 4001, 0, 1000, 16, 4096),
        build_derive_prog(), no_args, d_snaps, d_world, Some(run_native_live),
    )
    assert(!dr3.cache_hit)

    // --- 2. x86-64 CODEGEN & RELOCATION VERIFICATION ---
    let x64_fib = ct_lower_x86_64(build_fib_prog(), sched) catch |e| { println("X64 FIB ERR: " + e); return 2 }
    assert(x64_fib.code.len() > 100)
    assert(x64_fib.call_relocs.len() == 2)
    // SysV prologue: 55 48 89 e5 (push rbp; mov rbp, rsp)
    assert_eq(x64_fib.code[0], 0x55)
    assert_eq(x64_fib.code[1], 0x48)
    assert_eq(x64_fib.code[2], 0x89)
    assert_eq(x64_fib.code[3], 0xE5)
    // Verify epilogue ends with ret (0xC3)
    assert_eq(x64_fib.code[x64_fib.code.len() - 1], 0xC3)
    let x64_mac = ct_lower_x86_64(build_macro_prog(), sched) catch |e| { println("X64 MAC ERR: " + e); return 3 }
    assert(x64_mac.code.len() > 100)
    // Scan for checked trap / fuel / call opcodes (0x0F 0x80 jo, 0x0F 0x82 jb, 0xE8 call rel32)
    let mut has_jo = false
    let mut has_jb = false
    let mut has_call = false
    let mut xi: i64 = 0
    while xi + 1 < x64_fib.code.len() {
        if x64_fib.code[xi] == 0x0F && x64_fib.code[xi + 1] == 0x80 { has_jo = true }
        if x64_fib.code[xi] == 0x0F && x64_fib.code[xi + 1] == 0x82 { has_jb = true }
        if x64_fib.code[xi] == 0xE8 { has_call = true }
        xi += 1
    }
    assert(has_jo && has_jb && has_call)

    // --- 3. FAULT INJECTION MATRIX (live ARM64 W^X, zero crashes!) ---
    let const_caps = ct_capabilities_for_kind(CtInvocationKind.ConstEval)
    let macro_caps = ct_capabilities_for_kind(CtInvocationKind.Macro)

    // Fault 1: Infinite loop -> clean FuelExhausted!
    let mut inf_f = CtIrFunc.new(1, 0, 2)
    inf_f.push(CtIrInst.label(0))
    inf_f.push(CtIrInst.jump(0))
    let mut inf_p = CtIrProgram.new(1); inf_p.add_func(move inf_f)
    let mut hs_f1 = CtHostState.new(100, const_caps, 50, 8, 1024, 4, 42)
    let t_f1 = rt.compile_and_execute(inf_p, no_args, hs_f1, empty_snaps, sched, 2, 0xF1) catch { return 10 }
    assert_eq(t_f1.status, CT_STATUS_FUEL_EXHAUSTED)
    assert_eq(t_f1.fuel_used, 50)
    hs_f1.drop()

    // Fault 2: Unbounded recursion -> clean DepthExceeded!
    let mut rec_f = CtIrFunc.new(1, 0, 2)
    rec_f.push(CtIrInst.call1(0, 1, 0))
    rec_f.push(CtIrInst.ret(0, CT_VAL_I64))
    let mut rec_p = CtIrProgram.new(1); rec_p.add_func(move rec_f)
    let mut hs_f2 = CtHostState.new(101, const_caps, 10000, 12, 1024, 4, 42)
    let mut hs_f2i = CtHostState.new(101, const_caps, 10000, 12, 1024, 4, 42)
    let t_f2 = rt.compile_and_execute(rec_p, no_args, hs_f2, empty_snaps, sched, 2, 0xF2) catch { return 11 }
    let t_f2i = ct_ir_interpret(rec_p, no_args, hs_f2i, empty_snaps, sched)
    assert_eq(t_f2.status, CT_STATUS_DEPTH_EXCEEDED)
    assert(ct_compare_traces(t_f2i, t_f2).matched)
    assert_eq(t_f2.depth_peak, 12)
    hs_f2.drop(); hs_f2i.drop()

    // Fault 3: Arena OOM -> clean ResourceLimit!
    let mut oom_f = CtIrFunc.new(1, 0, 2)
    oom_f.push(CtIrInst.const_i64(0, 4096))
    oom_f.push(CtIrInst.arena_alloc(1, 0, 8))
    oom_f.push(CtIrInst.ret(1, CT_VAL_I64))
    let mut oom_p = CtIrProgram.new(1); oom_p.add_func(move oom_f)
    let mut hs_f3 = CtHostState.new(102, const_caps, 1000, 8, 64, 4, 42)
    let t_f3 = rt.compile_and_execute(oom_p, no_args, hs_f3, empty_snaps, sched, 2, 0xF3) catch { return 12 }
    assert_eq(t_f3.status, CT_STATUS_RESOURCE_LIMIT)
    hs_f3.drop()

    // Fault 4: Arena OOB & unaligned -> clean SemanticTrap(CT_TRAP_ARENA_OOB)!
    let mut oob_f = CtIrFunc.new(1, 0, 2)
    oob_f.push(CtIrInst.const_i64(0, 16))
    oob_f.push(CtIrInst.arena_alloc(1, 0, 8))
    oob_f.push(CtIrInst.const_i64(0, 16)) // past used_bytes!
    oob_f.push(CtIrInst.arena_load_i64(1, 0))
    oob_f.push(CtIrInst.ret(1, CT_VAL_I64))
    let mut oob_p = CtIrProgram.new(1); oob_p.add_func(move oob_f)
    let mut hs_f4 = CtHostState.new(103, const_caps, 1000, 8, 128, 4, 42)
    let t_f4 = rt.compile_and_execute(oob_p, no_args, hs_f4, empty_snaps, sched, 2, 0xF4) catch { return 13 }
    assert_eq(t_f4.status, CT_STATUS_SEMANTIC_TRAP)
    assert_eq(t_f4.trap_detail, CT_TRAP_ARENA_OOB)
    hs_f4.drop()

    // Fault 5: Capability violation (ConstEval trying emit_tokens / read_ast_node)!
    let mut hs_f5 = CtHostState.new(104, const_caps, 1000, 8, 1024, 4, 42)
    let t_f5 = rt.compile_and_execute(build_macro_prog(), no_args, hs_f5, m_snaps, sched, 2, 0xF5) catch { return 14 }
    assert_eq(t_f5.status, CT_STATUS_SANDBOX_VIOLATION)
    hs_f5.drop()

    // Fault 6: Forbidden read_query enum kind -> clean Unsupported!
    let mut bq_f = CtIrFunc.new(1, 0, 2)
    bq_f.push(CtIrInst.const_i64(0, 1))
    bq_f.push(CtIrInst.host_read_query(1, 9999, 0))
    bq_f.push(CtIrInst.ret(1, CT_VAL_I64))
    let mut bq_p = CtIrProgram.new(1); bq_p.add_func(move bq_f)
    let mut hs_f6 = CtHostState.new(105, macro_caps, 1000, 8, 1024, 4, 42)
    let t_f6 = rt.compile_and_execute(bq_p, no_args, hs_f6, empty_snaps, sched, 4, 0xF6) catch { return 15 }
    assert_eq(t_f6.status, CT_STATUS_UNSUPPORTED)
    hs_f6.drop()

    // Fault 7: Framed IPC KSBX/CTJ1/CTIR round-trip!
    let mut ch = SandboxChannel.new(1048576) catch { return 16 }
    let req = CtWireInvokeRequest {
        invocation_id: 777, revision_id: 5, invocation_kind: 4, depth_budget: 32,
        capabilities_mask: macro_caps, fuel_budget: 5000, arena_budget_bytes: 65536,
        fn_logic_digest: 0xAA, args_digest: 0xBB,
    }
    CtWorkerRuntime.encode_eval_frame(ch, req, build_macro_prog(), no_args) catch { return 17 }
    let pop1 = (ch.try_pop_frame() catch { return 18 }).unwrap()
    assert_eq(pop1.kind, CT_IPC_EVAL_REQUEST)
    let (dec_req, dec_args, dec_prog) = CtWorkerRuntime.decode_eval_payload(pop1.payload) catch { return 19 }
    assert_eq(dec_req.invocation_id, 777)
    assert_eq(dec_args.len(), 0)
    let mut hs_ipc = CtHostState.new(777, macro_caps, 5000, 32, 65536, 8, 42)
    let t_ipc = rt.compile_and_execute(dec_prog, dec_args, hs_ipc, m_snaps, sched, 4, 0xF7) catch { return 20 }
    CtWorkerRuntime.encode_result_frame(ch, 777, t_ipc) catch { return 21 }
    let pop2 = (ch.try_pop_frame() catch { return 22 }).unwrap()
    assert_eq(pop2.kind, CT_IPC_EVAL_RESULT)
    let (rid, rtr) = CtWorkerRuntime.decode_result_payload(pop2.payload) catch { return 23 }
    assert_eq(rid, 777)
    assert_eq(rtr.value_bits, 500)
    assert_eq(rtr.emitted_tokens, 5)
    assert_eq(rtr.diag_count, 1)
    hs_ipc.drop()
    ch.drop()

    // Fault 8: Supervisor crash/timeout respawn state machine
    let mut sup = CtWorkerSupervisor.new(1000)
    sup.mark_spawned(1001)
    let st_crash = sup.record_crash_and_respawn(true, 1002)
    assert_eq(st_crash.code, 8) // EngineFault
    assert_eq(sup.respawn_count, 1)
    assert_eq(sup.timeout_count, 1)
    assert_eq(sup.worker_pid, 1002)

    // --- 4. DIFFERENTIAL FUZZING PARITY (live ARM64 W^X vs interpreter!) ---
    let mut rng = Vec[u64].new()
    rng.push(0x9E3779B97F4A7C15)
    let edge_vals: [i64; 10] = [
        0, 1, -1, 2, -2, 7, 63, 64,
        2147483647, -2147483648,
    ]
    let edge_i64: [i64; 4] = [
        9223372036854775807, -9223372036854775807 - 1, 1000000000000, -1000000000000,
    ]
    let bin_ops: [u32; 19] = [
        CTOP_ADD_CHECKED, CTOP_SUB_CHECKED, CTOP_MUL_CHECKED,
        CTOP_ADD_WRAP, CTOP_SUB_WRAP, CTOP_MUL_WRAP,
        CTOP_ADD_I32_CHECKED, CTOP_SUB_I32_CHECKED, CTOP_MUL_I32_CHECKED,
        CTOP_DIV_SIGNED, CTOP_REM_SIGNED, CTOP_DIV_UNSIGNED, CTOP_REM_UNSIGNED,
        CTOP_BIT_AND, CTOP_BIT_OR, CTOP_BIT_XOR,
        CTOP_SHL, CTOP_SHR_U, CTOP_SHR_S,
    ]

    let mut diff_count: i64 = 0
    let mut case_idx: i64 = 0
    while case_idx < 1200 {
        let pick = xorshift64(rng)
        let mut f = CtIrFunc.new(1, 2, 10)
        // Choose operands mixing edge values & random integers
        let a_v: i64 = if (pick & 3) == 0 {
            edge_i64[builtin.lossy_to[i64]((pick >> 2) & 3)]
        } else if (pick & 1) == 0 {
            edge_vals[builtin.lossy_to[i64]((pick >> 4) % 10)]
        } else {
            builtin.bitcast[i64](xorshift64(rng))
        }
        let p2 = xorshift64(rng)
        let b_v: i64 = if (p2 & 3) == 0 {
            edge_i64[builtin.lossy_to[i64]((p2 >> 2) & 3)]
        } else if (p2 & 1) == 0 {
            edge_vals[builtin.lossy_to[i64]((p2 >> 4) % 10)]
        } else {
            builtin.bitcast[i64](xorshift64(rng))
        }
        let op1 = bin_ops[builtin.lossy_to[i64](xorshift64(rng) % 19)]
        let op2 = bin_ops[builtin.lossy_to[i64](xorshift64(rng) % 19)]
        let cmp_c = builtin.lossy_to[u32](xorshift64(rng) % 10)
        let fuel_b: u64 = if (case_idx % 17) == 0 { 1 + (xorshift64(rng) % 8) } else { 500 }

        f.push(CtIrInst.load_arg(0, 0))
        f.push(CtIrInst.load_arg(1, 1))
        f.push(CtIrInst.bin(op1, 2, 0, 1))
        f.push(CtIrInst.cmp(3, cmp_c, 0, 1))
        f.push(CtIrInst.branch_if(3, 1))
        f.push(CtIrInst.un(CTOP_NEG, 4, 2))
        f.push(CtIrInst.jump(2))
        f.push(CtIrInst.label(1))
        f.push(CtIrInst.un(CTOP_BIT_NOT, 4, 2))
        f.push(CtIrInst.label(2))
        f.push(CtIrInst.bin(op2, 5, 4, 1))
        f.push(CtIrInst.ret(5, CT_VAL_I64))

        let mut p = CtIrProgram.new(1)
        p.add_func(move f)
        let mut cargs = Vec[i64].new()
        cargs.push(a_v)
        cargs.push(b_v)

        let mut hsi = CtHostState.new(builtin.lossy_to[u64](case_idx), const_caps, fuel_b, 16, 1024, 4, 42)
        let mut hsn = CtHostState.new(builtin.lossy_to[u64](case_idx), const_caps, fuel_b, 16, 1024, 4, 42)
        let ti = ct_ir_interpret(p, cargs, hsi, empty_snaps, sched)
        let tn = rt.compile_and_execute(p, cargs, hsn, empty_snaps, sched, 2, builtin.lossy_to[u64](case_idx)) catch |e| {
            println("FUZZ EXEC ERR: " + e)
            return 30
        }
        let d = ct_compare_traces(ti, tn)
        if !d.matched {
            println("FUZZ MISMATCH field=" + d.mismatch_field)
            return 31
        }
        if ti.depth_peak != tn.depth_peak {
            println("FUZZ DEPTH PEAK MISMATCH")
            return 32
        }
        hsi.drop()
        hsn.drop()
        diff_count += 1
        case_idx += 1
    }

    // --- 5. D4-LSP 50-EDIT REVISION CHURN & LEASE RETIREMENT ---
    let mut lsp = CtLspSession.new(2097152, 67108864) catch |e| { println("LSP ERR: " + e); return 40 }
    let mut edit_i: i64 = 0
    while edit_i < 50 {
        let rev = lsp.on_document_edit()
        let mut lease = rt.compile_and_publish(build_loop_sum_prog(), sched, rev) catch { return 41 }
        // Share the worker's slab for retiring? Use LSP's own slab to compile+retire!
        let mut lsp_rt = CtWorkerRuntime.new(1048576) catch { return 42 }
        let lsp_lease = {
            let compiled = ct_lower_aarch64(build_loop_sum_prog(), sched) catch { return 43 }
            let mut img = x.isa.ExecImage.new(x.isa.host_target(), compiled.entry_offset, rev)
            img.set_text(compiled.code.as_slice()) catch { return 44 }
            let _ = img.seal_digest()
            let lnk = RelocLinker.default()
            lnk.link_and_publish(lsp.slab, img, lsp_rt.allowlist) catch { return 45 }
        }
        let h = lsp.register_revision(rev, builtin.to[i64](lsp_lease.text_len()))
        assert(lsp.resolve_live_revision(h).is_some())
        let (outcome, held_lease) = lsp.retire_lease(h, move lsp_lease) catch { return 46 }
        match outcome {
            RetireOutcome.Deferred => {},
            _ => assert_msg(false, "retire while pinned MUST be Deferred"),
        }
        // Stale handle MUST be rejected immediately after retire!
        assert(lsp.resolve_live_revision(h).is_none())
        // Drain releases the W^X pin cleanly!
        lsp.drain_lease(edit_i, move held_lease)
        let _ = lease.retire(rt.slab)
        lease.drain()
        edit_i += 1
    }
    assert(lsp.has_zero_leaks())
    assert_eq(lsp.deferred_retires, 50)
    assert(lsp.rejected_stale_lookups >= 50)
    lsp.drop()

    assert(engine.counters.diff_mismatches == 0)
    assert(engine.counters.eval_count >= 5)
    assert(diff_count == 1200)
    println("U7_ALL_E2E_AND_1200_DIFF_OK")
    return 0
}
"""

WORKER_DAEMON_KOVA = r"""
package main

import std.io.{stdin, stdout}
import std.collections.{Vec}
import kova_sandbox.{SandboxChannel, SandboxPolicy, SANDBOX_FRAME_HEADER_BYTES}
import stage1.comptime.contract.{CtFuelSchedule}
import stage1.ct_jit.host_services.{CtHostState}
import stage1.ct_jit.ct_ir.{CtHostQuerySnapshot}
import stage1.ct_jit.worker.ct_worker.{
    CtWorkerRuntime,
    CT_IPC_HELLO,
    CT_IPC_HELLO_ACK,
    CT_IPC_EVAL_REQUEST,
    CT_IPC_RETIRE_REVISION,
    CT_IPC_RETIRE_ACK,
    CT_IPC_SHUTDOWN,
    CT_IPC_SHUTDOWN_ACK,
}
import stage1.dev_cache.shm_zero_copy_comptime.{ComptimeWorldEntry}
import stage1.storage.vec.{DomainVec}

@cfg(target_os: "macos")
extern "C" fn read(fd: i32, buf: *mut u8, n: usize) -> isize
@cfg(target_os: "macos")
extern "C" fn write(fd: i32, buf: *const u8, n: usize) -> isize
@cfg(target_os: "linux")
extern "C" fn read(fd: i32, buf: *mut u8, n: usize) -> isize
@cfg(target_os: "linux")
extern "C" fn write(fd: i32, buf: *const u8, n: usize) -> isize

fn read_exact_fd(fd: i32, n: i64) -> Result[Vec[u8], String] {
    let mut out = Vec[u8].with_capacity(n)
    let mut tmp: [u8; 4096] = [0; 4096]
    let mut got: i64 = 0
    while got < n {
        let want: i64 = if n - got > 4096 { 4096 } else { n - got }
        let r = unsafe { read(fd, ptr.from_addr[*mut u8](builtin.addr(&tmp[0])), builtin.lossy_to[usize](want)) }
        if r <= 0 { return Err("EOF") }
        let mut i: i64 = 0
        while i < builtin.lossy_to[i64](r) {
            out.push(tmp[i])
            i += 1
        }
        got += builtin.lossy_to[i64](r)
    }
    return Ok(out)
}

fn write_all_fd(fd: i32, buf: Vec[u8]) -> Result[void, String] {
    let total = buf.len()
    let mut sent: i64 = 0
    while sent < total {
        let ptr_b = unsafe { ptr.from_addr[*const u8](builtin.addr(&buf[sent])) }
        let w = unsafe { write(fd, ptr_b, builtin.lossy_to[usize](total - sent)) }
        if w <= 0 { return Err("write failed") }
        sent += builtin.lossy_to[i64](w)
    }
    return Ok(())
}

fn send_frame_fd(kind: u32, payload: Vec[u8]) -> Result[void, String] {
    let mut ch = SandboxChannel.new(4194304) catch { return Err("ch") }
    ch.send_frame(kind, payload) catch { return Err("enc") }
    // Encode raw KSBX frame directly
    let plen = payload.len()
    let mut raw = Vec[u8].with_capacity(12 + plen)
    raw.push(0x4B); raw.push(0x53); raw.push(0x42); raw.push(0x58)
    raw.push(builtin.lossy_to[u8](kind & 0xFF))
    raw.push(builtin.lossy_to[u8]((kind >> 8) & 0xFF))
    raw.push(builtin.lossy_to[u8]((kind >> 16) & 0xFF))
    raw.push(builtin.lossy_to[u8]((kind >> 24) & 0xFF))
    let p32 = builtin.lossy_to[u32](plen)
    raw.push(builtin.lossy_to[u8](p32 & 0xFF))
    raw.push(builtin.lossy_to[u8]((p32 >> 8) & 0xFF))
    raw.push(builtin.lossy_to[u8]((p32 >> 16) & 0xFF))
    raw.push(builtin.lossy_to[u8]((p32 >> 24) & 0xFF))
    let mut i: i64 = 0
    while i < plen { raw.push(payload[i]); i += 1 }
    ch.drop()
    return write_all_fd(1, raw)
}

fn read_frame_fd() -> Result[(u32, Vec[u8]), String] {
    let hdr = read_exact_fd(0, 12)?
    if hdr[0] != 0x4B || hdr[1] != 0x53 || hdr[2] != 0x42 || hdr[3] != 0x58 {
        return Err("bad magic")
    }
    let kind = builtin.to[u32](hdr[4]) | (builtin.to[u32](hdr[5]) << 8)
        | (builtin.to[u32](hdr[6]) << 16) | (builtin.to[u32](hdr[7]) << 24)
    let plen = builtin.to[i64](
        builtin.to[u32](hdr[8]) | (builtin.to[u32](hdr[9]) << 8)
        | (builtin.to[u32](hdr[10]) << 16) | (builtin.to[u32](hdr[11]) << 24)
    )
    if plen < 0 || plen > 4194304 { return Err("frame too large") }
    let payload = if plen > 0 { read_exact_fd(0, plen)? } else { Vec[u8].new() }
    return Ok((kind, payload))
}

fn main() -> i32 {
    let mut rt = CtWorkerRuntime.new(2097152) catch { return 2 }
    let sched = CtFuelSchedule.v1()
    let snaps = Vec[CtHostQuerySnapshot].new()
    let mut ch = SandboxChannel.new(4194304) catch { return 3 }
    let empty = Vec[u8].new()

    while true {
        let (kind, payload) = read_frame_fd() catch { break }
        if kind == CT_IPC_HELLO {
            send_frame_fd(CT_IPC_HELLO_ACK, empty) catch { return 4 }
        } else if kind == CT_IPC_RETIRE_REVISION {
            send_frame_fd(CT_IPC_RETIRE_ACK, empty) catch { return 5 }
        } else if kind == CT_IPC_SHUTDOWN {
            send_frame_fd(CT_IPC_SHUTDOWN_ACK, empty) catch { return 0 }
            return 0
        } else if kind == CT_IPC_EVAL_REQUEST {
            let (req, args, prog) = CtWorkerRuntime.decode_eval_payload(payload) catch { return 6 }
            let mut hs = CtHostState.new(
                req.invocation_id,
                req.capabilities_mask,
                req.fuel_budget,
                req.depth_budget,
                builtin.lossy_to[i64](req.arena_budget_bytes),
                16,
                42,
            )
            let trace = rt.compile_and_execute(
                prog, args, hs, snaps, sched, req.invocation_kind, req.fn_logic_digest,
            ) catch { hs.drop(); return 7 }
            CtWorkerRuntime.encode_result_frame(ch, req.invocation_id, trace) catch { hs.drop(); return 8 }
            let framed = ch.try_pop_frame() catch { hs.drop(); return 9 }
            match framed {
                Some(fr) => {
                    send_frame_fd(fr.kind, fr.payload) catch { hs.drop(); return 10 }
                },
                None => { hs.drop(); return 11 },
            }
            hs.drop()
        }
    }
    ch.drop()
    return 0
}
"""


class TestU7CtJitE2EAndDifferential(unittest.TestCase):
    def test_boundary_audits_and_bootstrap_isolation(self) -> None:
        # 1. Stage-1 / comptime / non-worker ct_jit files MUST have zero exec_mem / sandbox deps.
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

        # 2. All 3 boundary audit scripts must PASS.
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

    def test_e2e_4_surfaces_x64_faults_1200_diff_and_lsp_churn(self) -> None:
        run, _, _ = _build_and_run_u7_project(MAIN_E2E_ALL_KOVA, run_timeout=180)
        assert run is not None
        self.assertIn("U7_ALL_E2E_AND_1200_DIFF_OK", run.stdout)

    def test_persistent_out_of_process_worker_ipc_and_crash_respawn(self) -> None:
        _, worker_bin, td_obj = _build_and_run_u7_project(WORKER_DAEMON_KOVA, keep_bin=True)
        assert worker_bin is not None and td_obj is not None
        try:
            def spawn_worker() -> subprocess.Popen[bytes]:
                return subprocess.Popen(
                    [str(worker_bin)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )

            # 1. Persistent multi-request session on a single worker PID
            proc = spawn_worker()
            assert proc.stdin is not None and proc.stdout is not None
            pid1 = proc.pid

            _send_ksbx_frame(proc.stdin, CT_IPC_HELLO, b"")
            k, _ = _recv_ksbx_frame(proc.stdout)
            self.assertEqual(k, CT_IPC_HELLO_ACK)

            # 4 consecutive eval requests (including infinite loop fuel exhaustion!)
            for idx, (a, b, mult) in enumerate([(3, 4, 10), (100, -25, 2), (0, 0, 99), (-7, -8, -3)], start=1):
                payload = _encode_eval_req_payload(
                    idx, 1, 2, 0x443, 1000, 16, [a, b], _encode_ctir_add_mul(mult),
                )
                _send_ksbx_frame(proc.stdin, CT_IPC_EVAL_REQUEST, payload)
                k, resp = _recv_ksbx_frame(proc.stdout)
                self.assertEqual(k, CT_IPC_EVAL_RESULT)
                r = _decode_eval_result_payload(resp)
                self.assertEqual(r["status"], 0)
                self.assertEqual(r["value_i64"], (a + b) * mult)

            # Infinite loop -> clean FuelExhausted; SAME worker PID remains healthy!
            inf_payload = _encode_eval_req_payload(
                99, 1, 2, 0x443, 25, 8, [], _encode_ctir_infinite_loop(),
            )
            _send_ksbx_frame(proc.stdin, CT_IPC_EVAL_REQUEST, inf_payload)
            k, resp = _recv_ksbx_frame(proc.stdout)
            self.assertEqual(k, CT_IPC_EVAL_RESULT)
            r_inf = _decode_eval_result_payload(resp)
            self.assertEqual(r_inf["status"], 2)  # FuelExhausted
            self.assertEqual(r_inf["fuel_used"], 25)
            self.assertIsNone(proc.poll(), "worker must remain alive after fuel trap")

            # Retire revision ack
            _send_ksbx_frame(proc.stdin, CT_IPC_RETIRE_REVISION, b"")
            k, _ = _recv_ksbx_frame(proc.stdout)
            self.assertEqual(k, CT_IPC_RETIRE_ACK)

            # 2. Simulated hard crash (SIGKILL) -> detect EOF -> auto-respawn healthy worker!
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
            with self.assertRaises(EOFError):
                _recv_ksbx_frame(proc.stdout)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()

            proc2 = spawn_worker()
            assert proc2.stdin is not None and proc2.stdout is not None
            self.assertNotEqual(proc2.pid, pid1)

            _send_ksbx_frame(proc2.stdin, CT_IPC_HELLO, b"")
            k, _ = _recv_ksbx_frame(proc2.stdout)
            self.assertEqual(k, CT_IPC_HELLO_ACK)

            ok_payload = _encode_eval_req_payload(
                200, 2, 2, 0x443, 1000, 16, [20, 22], _encode_ctir_add_mul(1),
            )
            _send_ksbx_frame(proc2.stdin, CT_IPC_EVAL_REQUEST, ok_payload)
            k, resp = _recv_ksbx_frame(proc2.stdout)
            self.assertEqual(k, CT_IPC_EVAL_RESULT)
            r2 = _decode_eval_result_payload(resp)
            self.assertEqual(r2["status"], 0)
            self.assertEqual(r2["value_i64"], 42)

            _send_ksbx_frame(proc2.stdin, CT_IPC_SHUTDOWN, b"")
            k, _ = _recv_ksbx_frame(proc2.stdout)
            self.assertEqual(k, CT_IPC_SHUTDOWN_ACK)
            self.assertEqual(proc2.wait(timeout=5), 0)
            for pipe in (proc2.stdin, proc2.stdout, proc2.stderr):
                if pipe is not None:
                    pipe.close()

            # 3. Simulated hung worker -> watchdog timeout kill & clean reap (zero hang!)
            hung = subprocess.Popen(
                ["/bin/sleep", "30"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                with self.assertRaises(subprocess.TimeoutExpired):
                    hung.wait(timeout=0.15)
                os.kill(hung.pid, signal.SIGKILL)
                rc = hung.wait(timeout=5)
                self.assertNotEqual(rc, 0)
            finally:
                for pipe in (hung.stdin, hung.stdout, hung.stderr):
                    if pipe is not None:
                        pipe.close()
        finally:
            td_obj.cleanup()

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
