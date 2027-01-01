#!/usr/bin/env python3
"""Wave 9A Track U4 verification suite:
- std.mem BoundedArena & GenHandle (8B @repr(.c), ABA rejection, zero-scrub)
- std.task should_yield() & yield_now()
- packages/kova_sandbox policy, probe, framing, live macOS Seatbelt & watchdog
- compiler/comptime (CTJIT-1/2/4) contract, policy matrix, negative-dep read-set
- compiler/ct_jit (CTJIT-4/5) Host ABI v1 sizes, capability denial, wire protocol,
  and Stage-1 offline bootstrap zero exec_mem dependency.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_KOVA = Path("/tmp/bld-053-u4/stage1-bin/kova")
KOVA_BIN = Path(os.environ.get("KOVA_BIN", str(DEFAULT_KOVA)))


def _run_kova_file(
    source_path: Path,
    *,
    extra_args: list[str] | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    if not KOVA_BIN.is_file():
        raise unittest.SkipTest(f"Kova compiler not found at {KOVA_BIN}")
    with tempfile.TemporaryDirectory(prefix="kova-u4-test-") as td:
        out_bin = Path(td) / "test_bin"
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env.setdefault("KOVA_BACKEND_RSP", "/tmp/bld-053-int/keel_backend_libs.rsp")
        cmd = [str(KOVA_BIN), "build", str(source_path), "-o", str(out_bin)]
        if extra_args:
            cmd.extend(extra_args)
        build = subprocess.run(
            cmd,
            cwd=str(ROOT),
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        if build.returncode != 0:
            raise AssertionError(
                f"build failed ({build.returncode}): {' '.join(cmd)}\n"
                f"STDOUT:\n{build.stdout}\nSTDERR:\n{build.stderr}"
            )
        run = subprocess.run(
            [str(out_bin)],
            cwd=str(ROOT),
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
        )
        if run.returncode != 0:
            raise AssertionError(
                f"test binary failed ({run.returncode}): {source_path}\n"
                f"STDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}"
            )
        return run


def _run_inline_kova(code: str, *, extra_args: list[str] | None = None) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory(prefix="kova-u4-src-") as td:
        src = Path(td) / "main.kova"
        src.write_text(code, encoding="utf-8")
        return _run_kova_file(src, extra_args=extra_args)


class TestU4SharedPrimitivesAndCtjitCore(unittest.TestCase):
    def test_bootstrap_and_comptime_have_zero_exec_mem_dependency(self) -> None:
        checked = list((ROOT / "compiler" / "comptime").glob("*.kova"))
        checked.append(ROOT / "compiler" / "ct_jit" / "bootstrap_stub.kova")
        checked.append(ROOT / "compiler" / "ct_jit" / "host_abi.kova")
        checked.append(ROOT / "compiler" / "ct_jit" / "arena.kova")
        checked.append(ROOT / "compiler" / "ct_jit" / "host_services.kova")
        checked.append(ROOT / "compiler" / "ct_jit" / "protocol.kova")
        self.assertGreaterEqual(len(checked), 12)
        for path in checked:
            text = path.read_text(encoding="utf-8")
            # Strip comment lines before checking references
            code_lines = [
                line for line in text.splitlines()
                if not line.lstrip().startswith("//")
            ]
            code = "\n".join(code_lines)
            self.assertNotIn("import exec_mem", code, f"exec_mem import in {path}")
            self.assertNotIn("ExecSlab", code, f"ExecSlab reference in {path}")
            self.assertNotIn("mmap(", code, f"mmap reference in {path}")
            self.assertNotIn("mprotect(", code, f"mprotect reference in {path}")

    def test_boundary_audits_pass(self) -> None:
        for script in ("audit_std_core_boundaries.py", "audit_stage1_boundaries.py"):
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

    def test_bounded_arena_and_gen_handle(self) -> None:
        code = r"""
package main

import std.mem.{BoundedArena, BoundedArenaErr, GenHandle, GenHandleTable, gen_handle_validate}
import std.mem.handle_core
import std.ffi.{out_i64}

@unique
struct TrackedRes {
    id: i64,
    drops: *mut i64,
}

impl Drop for TrackedRes {
    fn drop(move self) -> void {
        unsafe { *self.drops = *self.drops + 1 }
    }
}

fn main() -> i32 {
    // 1. BoundedArena quota, alignment, zero-scrub reset, generation, drop
    let mut arena = BoundedArena.try_new(64) catch { return 1 }
    assert_eq(arena.capacity_bytes(), 64)
    assert_eq(arena.used_bytes(), 0)
    let g0 = arena.generation_id()

    let off1 = arena.try_alloc_offset(5, 1) catch { return 2 }
    assert_eq(off1, 0)
    let off2 = arena.try_alloc_offset(8, 8) catch { return 3 }
    assert_eq(off2, 8)
    assert_eq(arena.used_bytes(), 16)
    assert_eq(arena.remaining_bytes(), 48)
    assert(arena.is_allocated_range(0, 16))
    assert(!arena.is_allocated_range(16, 1))
    assert(arena.is_valid_range(0, 64))
    assert(!arena.is_valid_range(60, 10))

    // Write sentinel bytes, reset with zero_scrub=true, verify scrubbed to 0
    unsafe { ptr_store[u8](arena.base_addr() + 0, 0, 0xAB) }
    unsafe { ptr_store[u8](arena.base_addr() + 12, 0, 0xCD) }

    // Quota overflow rejected cleanly
    assert(arena.try_alloc_offset(64, 1).is_err())
    // Invalid alignment rejected cleanly
    assert(arena.try_alloc_offset(4, 3).is_err())

    arena.reset(true)
    assert_eq(arena.used_bytes(), 0)
    assert(arena.generation_id() != g0)
    assert_eq(arena.peak_bytes(), 16)
    let b0 = unsafe { ptr_load[u8](arena.base_addr() + 0, 0) }
    let b12 = unsafe { ptr_load[u8](arena.base_addr() + 12, 0) }
    assert_eq(b0, 0)
    assert_eq(b12, 0)

    arena.drop()
    assert(!arena.is_alive())
    assert(arena.try_alloc_offset(1, 1).is_err())
    // Double drop safe
    arena.drop()

    // 2. GenHandle layout & pack/unpack
    assert_eq(builtin.size_of[GenHandle](), 8)
    let nh = GenHandle.null()
    assert(nh.is_null())
    let h_sample = GenHandle.new(7, 42)
    assert(!h_sample.is_null())
    let packed = h_sample.pack_u64()
    let unpacked = GenHandle.unpack_u64(packed)
    assert(h_sample.eq(unpacked))
    assert(!gen_handle_validate(h_sample, 43, true))
    assert(!gen_handle_validate(h_sample, 42, false))
    assert(gen_handle_validate(h_sample, 42, true))

    // u32::MAX retirement check via handle_core.recycle
    assert_eq(handle_core.recycle(4294967295), 0)

    // 3. GenHandleTable ABA rejection & fallible growth (> 16 items)
    let mut tbl = GenHandleTable[i64].new()
    defer tbl.drop()
    let h1 = tbl.insert(111)
    assert_eq(tbl.get(h1) ?? -1, 111)
    assert_eq(tbl.remove(h1) ?? -1, 111)
    assert(!tbl.is_valid(h1))
    assert(tbl.get(h1).is_none())
    let h2 = tbl.insert(222)
    // Same slot reused with incremented generation!
    assert_eq(h2.slot, h1.slot)
    assert(h2.gen != h1.gen)
    assert(!tbl.is_valid(h1))
    assert_eq(tbl.get(h2) ?? -1, 222)
    let mut idx: i64 = 0
    while idx < 20 {
        let _h = tbl.try_insert(1000 + idx) catch { return 40 }
        idx += 1
    }
    assert(tbl.capacity() >= 32)
    assert_eq(tbl.len(), 21)

    // 4. P0 #3 & Terra R2 P0: GenHandleTable[T] non-owning get_ptr + Drop exactly once
    let mut drop_counter = out_i64()
    let drop_ptr = drop_counter.as_mut_ptr()
    let mut rtbl = GenHandleTable[TrackedRes].new()
    let rh1 = rtbl.try_insert(TrackedRes { id: 1, drops: drop_ptr }) catch { return 50 }
    let rh2 = rtbl.try_insert(TrackedRes { id: 2, drops: drop_ptr }) catch { return 51 }
    let _rh3 = rtbl.try_insert(TrackedRes { id: 3, drops: drop_ptr }) catch { return 52 }
    // Non-owning get_ptr reads without duplicating ownership or invoking Drop!
    match rtbl.get_ptr(rh2) {
        Some(p) => assert_eq(unsafe { (*p).id }, 2),
        None => return 56,
    }
    assert_eq(drop_counter.get(), 0)
    let popped = rtbl.remove(rh1)
    match popped {
        Some(move r) => drop(move r),
        None => return 53,
    }
    assert_eq(drop_counter.get(), 1)
    // Stale handle returns None from get_ptr
    assert(rtbl.get_ptr(rh1).is_none())
    rtbl.clear()
    assert_eq(drop_counter.get(), 3)
    assert_eq(rtbl.len(), 0)
    let _rh4 = rtbl.try_insert(TrackedRes { id: 4, drops: drop_ptr }) catch { return 54 }
    let _rh5 = rtbl.try_insert(TrackedRes { id: 5, drops: drop_ptr }) catch { return 55 }
    rtbl.drop()
    assert_eq(drop_counter.get(), 5)
    // Double drop must NOT double-drop
    rtbl.drop()
    assert_eq(drop_counter.get(), 5)

    println("BOUNDED_ARENA_AND_GEN_HANDLE_OK")
    return 0
}
"""
        run = _run_inline_kova(code)
        self.assertIn("BOUNDED_ARENA_AND_GEN_HANDLE_OK", run.stdout)

    def test_gen_handle_get_rejects_drop_type(self) -> None:
        if not KOVA_BIN.is_file():
            raise unittest.SkipTest(f"Kova compiler not found at {KOVA_BIN}")
        code = r"""
package main
import std.mem.{GenHandleTable}
import std.ffi.{out_i64}
@unique
struct OwnedRes {
    drops: *mut i64,
}
impl Drop for OwnedRes {
    fn drop(move self) -> void {
        unsafe { *self.drops = *self.drops + 1 }
    }
}
fn main() -> i32 {
    let mut c = out_i64()
    let mut t = GenHandleTable[OwnedRes].new()
    let h = t.insert(OwnedRes { drops: c.as_mut_ptr() })
    let _ = t.get(h)
    t.drop()
    return 0
}
"""
        with tempfile.TemporaryDirectory(prefix="kova-u4-neg-") as td:
            src = Path(td) / "neg.kova"
            src.write_text(code, encoding="utf-8")
            env = os.environ.copy()
            env["KOVA_SOURCE_ROOT"] = str(ROOT)
            env["KOVA_STD_DIR"] = str(ROOT / "std")
            env.setdefault("KOVA_BACKEND_RSP", "/tmp/bld-053-int/keel_backend_libs.rsp")
            proc = subprocess.run(
                [str(KOVA_BIN), "check", str(src)],
                cwd=str(ROOT),
                env=env,
                text=True,
                capture_output=True,
                timeout=60,
            )
            self.assertNotEqual(
                proc.returncode,
                0,
                "GenHandleTable.get MUST be rejected for @unique / Drop types!",
            )

    def test_std_task_yield_safepoints(self) -> None:
        if not KOVA_BIN.is_file():
            raise unittest.SkipTest(f"Kova compiler not found at {KOVA_BIN}")
        env = os.environ.copy()
        env["KOVA_SOURCE_ROOT"] = str(ROOT)
        env["KOVA_STD_DIR"] = str(ROOT / "std")
        env.setdefault("KOVA_BACKEND_RSP", "/tmp/bld-053-int/keel_backend_libs.rsp")
        test_file = ROOT / "tests" / "std_units" / "task" / "test_yield_safepoints.kova"
        proc = subprocess.run(
            [str(KOVA_BIN), "test", str(test_file)],
            cwd=str(ROOT),
            env=env,
            text=True,
            capture_output=True,
            timeout=120,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"std.task yield test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )

    def test_kova_sandbox_live(self) -> None:
        test_dir = ROOT / "packages" / "kova_sandbox" / "tests"
        if not KOVA_BIN.is_file():
            raise unittest.SkipTest(f"Kova compiler not found at {KOVA_BIN}")
        with tempfile.TemporaryDirectory(prefix="kova-u4-sb-") as td:
            out_bin = Path(td) / "sb_test"
            env = os.environ.copy()
            env["KOVA_SOURCE_ROOT"] = str(ROOT)
            env["KOVA_STD_DIR"] = str(ROOT / "std")
            env.setdefault("KOVA_BACKEND_RSP", "/tmp/bld-053-int/keel_backend_libs.rsp")
            build = subprocess.run(
                [str(KOVA_BIN), "build", str(test_dir / "src" / "main.kova"), "-o", str(out_bin)],
                cwd=str(test_dir),
                env=env,
                text=True,
                capture_output=True,
                timeout=120,
            )
            self.assertEqual(
                build.returncode,
                0,
                f"kova_sandbox build failed:\nSTDOUT:\n{build.stdout}\nSTDERR:\n{build.stderr}",
            )
            run = subprocess.run(
                [str(out_bin)],
                cwd=str(test_dir),
                env=env,
                text=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(
                run.returncode,
                0,
                f"kova_sandbox test failed:\nSTDOUT:\n{run.stdout}\nSTDERR:\n{run.stderr}",
            )
            self.assertIn("kova_sandbox tests PASS", run.stdout)

    def test_ctjit_abi_capabilities_policy_readset_and_protocol(self) -> None:
        code = r"""
package main

import stage1.comptime.contract.{
    CtInvocation,
    CtInvocationKind,
    CtExecutionResult,
    CtFuelSchedule,
    CtTargetSemantics,
    CtTerminalStatus,
    CtEngineKind,
    ct_terminal_status_code,
    ct_terminal_status_from_code,
}
import stage1.comptime.capabilities.{
    CT_CAP_ARENA_ALLOC,
    CT_CAP_READ_AST_NODE,
    CT_CAP_EMIT_DIAGNOSTIC,
    CT_CAP_EMIT_TOKENS,
    CT_QUERY_TYPE_SIZE,
    ct_capabilities_for_kind,
    ct_cap_allowed,
    ct_query_kind_allowed,
}
import stage1.comptime.semantic_policy.{
    CtJitMode,
    CtHostEnvironment,
    CtEngineDecision,
    ct_parse_jit_mode,
    ct_resolve_engine_policy,
}
import stage1.comptime.read_set.{CtReadSetRecorder, CT_DEP_KIND_ATTR, CT_DEP_KIND_QUERY}
import stage1.comptime.execution.{CtExecutionService}
import stage1.ct_jit.host_abi.{
    CtStatus,
    CtSpan,
    CtHandle,
    CtValue,
    CtTokenBuffer,
    CtDiagSink,
    CtContext,
    CtOutput,
    CtHostVtable,
    CT_STATUS_SUCCESS,
    CT_STATUS_SANDBOX_VIOLATION,
    CT_STATUS_UNSUPPORTED,
    CT_STATUS_SEMANTIC_TRAP,
    CT_STATUS_FUEL_EXHAUSTED,
    ct_abi_verify_sizes,
}
import stage1.ct_jit.host_services.{CtHostState}
import stage1.ct_jit.protocol.{
    CtWireInvokeRequest,
    CtWireInvokeResponse,
    ct_wire_encode_invoke_req,
    ct_wire_decode_invoke_req,
    ct_wire_encode_invoke_resp,
    ct_wire_decode_invoke_resp,
}
import stage1.ct_jit.bootstrap_stub.{CT_NATIVE_EXEC_COMPILED_IN, ct_bootstrap_host_env, ct_bootstrap_invoke_stub}
import stage1.dev_cache.shm_zero_copy_comptime.{ComptimeWorldEntry, ComptimeReadDep, compute_read_set_digest}
import stage1.storage.vec.{DomainVec}
import std.mem.{GenHandle}

fn make_inv(id: u64, rev: u64, kind: CtInvocationKind, bypass: bool) -> CtInvocation {
    return CtInvocation {
        invocation_id: id,
        revision_id: rev,
        kind: kind,
        fn_logic_digest: 1001,
        canonical_args_digest: 2002,
        target: CtTargetSemantics.host_64_le("arm64-apple-darwin", 777),
        fuel_budget: 100,
        depth_budget: 16,
        arena_budget_bytes: 1024,
        capabilities_mask: ct_capabilities_for_kind(kind),
        bypass_cache: bypass,
        allow_native: true,
    }
}

fn interp_with_negative_dep(inv: CtInvocation, _sched: CtFuelSchedule, rec: CtReadSetRecorder) -> CtExecutionResult {
    // Record negative dependency: attribute 99 was absent during execution!
    let mut r = rec
    r.record_absent(CT_DEP_KIND_ATTR, 99)
    let cost: u64 = 12
    let depth: u32 = 3
    if inv.fuel_budget > 0 && cost > inv.fuel_budget {
        return CtExecutionResult {
            invocation_id: inv.invocation_id,
            revision_id: inv.revision_id,
            status: CtTerminalStatus.FuelExhausted,
            engine: CtEngineKind.Interpreter,
            value_digest: 0,
            value_tag: 0,
            value_hi: 0,
            fuel_used: inv.fuel_budget,
            depth_peak: depth,
            primary_span_start: 10,
            primary_span_len: 4,
            diag_count: 1,
            diag_message: "fuel exhausted",
            emitted_token_count: 0,
            read_set_digest: 0,
            cache_hit: false,
            revision_stale: false,
        }
    }
    if inv.depth_budget > 0 && depth > inv.depth_budget {
        return CtExecutionResult {
            invocation_id: inv.invocation_id,
            revision_id: inv.revision_id,
            status: CtTerminalStatus.DepthExceeded,
            engine: CtEngineKind.Interpreter,
            value_digest: 0,
            value_tag: 0,
            value_hi: 0,
            fuel_used: cost,
            depth_peak: inv.depth_budget,
            primary_span_start: 10,
            primary_span_len: 4,
            diag_count: 1,
            diag_message: "depth exceeded",
            emitted_token_count: 0,
            read_set_digest: 0,
            cache_hit: false,
            revision_stale: false,
        }
    }
    return CtExecutionResult {
        invocation_id: inv.invocation_id,
        revision_id: inv.revision_id,
        status: CtTerminalStatus.Success,
        engine: CtEngineKind.Interpreter,
        value_digest: 4242,
        value_tag: 2,
        value_hi: 0xABCD,
        fuel_used: cost,
        depth_peak: depth,
        primary_span_start: 17,
        primary_span_len: 9,
        diag_count: 2,
        diag_message: "ok_diag",
        emitted_token_count: 5,
        read_set_digest: 0,
        cache_hit: false,
        revision_stale: false,
    }
}

fn interp_conflicting_dep(inv: CtInvocation, _sched: CtFuelSchedule, rec: CtReadSetRecorder) -> CtExecutionResult {
    let mut r = rec
    r.record_absent(CT_DEP_KIND_ATTR, 77)
    r.record(CT_DEP_KIND_ATTR, 77, 1234)
    return CtExecutionResult {
        invocation_id: inv.invocation_id,
        revision_id: inv.revision_id,
        status: CtTerminalStatus.Success,
        engine: CtEngineKind.Interpreter,
        value_digest: 9999,
        value_tag: 3,
        value_hi: 0,
        fuel_used: 5,
        depth_peak: 1,
        primary_span_start: 0,
        primary_span_len: 1,
        diag_count: 0,
        diag_message: "",
        emitted_token_count: 0,
        read_set_digest: 0,
        cache_hit: false,
        revision_stale: false,
    }
}

fn main() -> i32 {
    // 1. Exact ABI v1 struct sizes
    assert(ct_abi_verify_sizes())
    assert_eq(builtin.size_of[CtStatus](), 4)
    assert_eq(builtin.size_of[CtSpan](), 8)
    assert_eq(builtin.size_of[CtHandle](), 8)
    assert_eq(builtin.size_of[GenHandle](), 8)
    assert_eq(builtin.size_of[CtValue](), 24)
    assert_eq(builtin.size_of[CtTokenBuffer](), 24)
    assert_eq(builtin.size_of[CtDiagSink](), 16)
    assert_eq(builtin.size_of[CtContext](), 64)
    assert_eq(builtin.size_of[CtOutput](), 64)
    assert_eq(builtin.size_of[CtHostVtable](), 96)

    // 2. All 10 CtTerminalStatus codes round-trip
    let mut code: u32 = 0
    while code < 10 {
        let st = ct_terminal_status_from_code(code)
        assert_eq(ct_terminal_status_code(st), code)
        code += 1
    }

    // 3. Closed capability profiles
    let const_caps = ct_capabilities_for_kind(CtInvocationKind.ConstEval)
    let check_caps = ct_capabilities_for_kind(CtInvocationKind.Check)
    let macro_caps = ct_capabilities_for_kind(CtInvocationKind.Macro)
    assert(ct_cap_allowed(const_caps, CT_CAP_ARENA_ALLOC))
    assert(!ct_cap_allowed(const_caps, CT_CAP_READ_AST_NODE))
    assert(!ct_cap_allowed(const_caps, CT_CAP_EMIT_TOKENS))
    assert(ct_cap_allowed(check_caps, CT_CAP_READ_AST_NODE))
    assert(ct_cap_allowed(check_caps, CT_CAP_EMIT_DIAGNOSTIC))
    assert(!ct_cap_allowed(check_caps, CT_CAP_EMIT_TOKENS))
    assert(ct_cap_allowed(macro_caps, CT_CAP_EMIT_TOKENS))
    assert(ct_query_kind_allowed(CT_QUERY_TYPE_SIZE))
    assert(!ct_query_kind_allowed(999))

    // 4. Policy matrix: off | auto | require
    assert(!CT_NATIVE_EXEC_COMPILED_IN)
    let inv = make_inv(1, 1, CtInvocationKind.ComptimeFn, false)
    let mk_env = |wasm: bool, san: bool, denied: bool| -> CtHostEnvironment {
        return CtHostEnvironment {
            compile_feature_enabled: true,
            is_wasm_host: wasm,
            sanitize_mem: san,
            is_stage1_bootstrap: false,
            confinement_available: true,
            confinement_denied_by_host: denied,
            native_backend_available: true,
        }
    }

    match ct_resolve_engine_policy(CtJitMode.Off, mk_env(false, false, false), make_inv(1, 1, CtInvocationKind.ComptimeFn, false)).decision {
        CtEngineDecision.UseInterpreter => {},
        _ => assert_msg(false, "off must use interpreter"),
    }
    match ct_resolve_engine_policy(CtJitMode.Auto, mk_env(false, false, false), make_inv(1, 1, CtInvocationKind.ComptimeFn, false)).decision {
        CtEngineDecision.UseNativeWorker => {},
        _ => assert_msg(false, "auto on capable host uses native"),
    }
    match ct_resolve_engine_policy(CtJitMode.Auto, mk_env(true, false, false), make_inv(1, 1, CtInvocationKind.ComptimeFn, false)).decision {
        CtEngineDecision.UseInterpreter => {},
        _ => assert_msg(false, "auto on wasm falls back"),
    }
    match ct_resolve_engine_policy(CtJitMode.Require, mk_env(false, true, false), make_inv(1, 1, CtInvocationKind.ComptimeFn, false)).decision {
        CtEngineDecision.FailClosed => {},
        _ => assert_msg(false, "require with sanitize=mem fails closed"),
    }
    let denied_dec = ct_resolve_engine_policy(CtJitMode.Require, mk_env(false, false, true), make_inv(1, 1, CtInvocationKind.ComptimeFn, false))
    assert_eq(ct_terminal_status_code(denied_dec.failure_status), 9) // SandboxViolation

    let stub_res = ct_bootstrap_invoke_stub(inv)
    assert_eq(ct_terminal_status_code(stub_res.status), 7) // RuntimeUnavailable

    // 5. P0 #1 + P0 #2 + P0 #4 + P1 #5: Full semantic cache round-trip, budget gating,
    //    explicit absence vs digest==-1, and conflict rejection.
    let mut svc = CtExecutionService.new(CtJitMode.Auto, ct_bootstrap_host_env(), CtFuelSchedule.v1())
    defer svc.drop()
    let mut world = DomainVec[ComptimeWorldEntry].new()
    defer world.drop()

    let r1 = svc.execute(make_inv(1, 1, CtInvocationKind.Check, false), world, interp_with_negative_dep, None)
    assert(!r1.cache_hit)
    assert_eq(r1.value_digest, 4242)

    // Still absent -> cache HIT with ALL semantic fields preserved identically (P0 #1)!
    let r2 = svc.execute(make_inv(2, 1, CtInvocationKind.Check, false), world, interp_with_negative_dep, None)
    assert(r2.cache_hit)
    assert_eq(ct_terminal_status_code(r2.status), ct_terminal_status_code(r1.status))
    assert_eq(r2.value_digest, r1.value_digest)
    assert_eq(r2.value_tag, r1.value_tag)
    assert_eq(r2.value_hi, r1.value_hi)
    assert_eq(r2.fuel_used, r1.fuel_used)
    assert_eq(r2.depth_peak, r1.depth_peak)
    assert_eq(r2.primary_span_start, r1.primary_span_start)
    assert_eq(r2.primary_span_len, r1.primary_span_len)
    assert_eq(r2.diag_count, r1.diag_count)
    assert_eq(r2.diag_message, r1.diag_message)
    assert_eq(r2.emitted_token_count, r1.emitted_token_count)
    assert_eq(r2.read_set_digest, r1.read_set_digest)

    // P0 #2: Re-running with fuel=10 (< recorded fuel_used=12) MUST NOT reuse cached Success!
    let mut low_fuel_inv = make_inv(20, 1, CtInvocationKind.Check, false)
    low_fuel_inv.fuel_budget = 10
    let r_low_fuel = svc.execute(low_fuel_inv, world, interp_with_negative_dep, None)
    assert(!r_low_fuel.cache_hit)
    assert_eq(ct_terminal_status_code(r_low_fuel.status), 2) // FuelExhausted

    // P0 #2: Re-running with depth=2 (< recorded depth_peak=3) MUST NOT reuse cached Success!
    let mut low_depth_inv = make_inv(21, 1, CtInvocationKind.Check, false)
    low_depth_inv.depth_budget = 2
    let r_low_depth = svc.execute(low_depth_inv, world, interp_with_negative_dep, None)
    assert(!r_low_depth.cache_hit)
    assert_eq(ct_terminal_status_code(r_low_depth.status), 3) // DepthExceeded

    // P0 #4: Digest of absent entry MUST differ from present entry with digest == -1!
    let mut d_absent = DomainVec[ComptimeReadDep].new()
    defer d_absent.drop()
    d_absent.push(ComptimeReadDep { dep_kind: CT_DEP_KIND_ATTR, target_id: 99, value_digest: 0, sub_kind: 0, is_present: false })
    let mut d_present_neg1 = DomainVec[ComptimeReadDep].new()
    defer d_present_neg1.drop()
    d_present_neg1.push(ComptimeReadDep { dep_kind: CT_DEP_KIND_ATTR, target_id: 99, value_digest: -1, sub_kind: 0, is_present: true })
    assert(compute_read_set_digest(d_absent) != compute_read_set_digest(d_present_neg1))

    // P0 #4: Attribute 99 appears WITH digest == -1 -> negative dependency MUST INVALIDATE cache!
    world.push(ComptimeWorldEntry { dep_kind: CT_DEP_KIND_ATTR, target_id: 99, current_value_digest: -1, sub_kind: 0, is_present: true })
    let r3 = svc.execute(make_inv(3, 1, CtInvocationKind.Check, false), world, interp_with_negative_dep, None)
    assert(!r3.cache_hit)

    // P1 #5: Conflicting duplicate dependency observations MUST NOT be committed to cache!
    let mut conflict_inv = make_inv(30, 1, CtInvocationKind.Check, false)
    conflict_inv.fn_logic_digest = 5050
    let rc1 = svc.execute(conflict_inv, world, interp_conflicting_dep, None)
    assert(!rc1.cache_hit)
    let mut conflict_inv2 = make_inv(31, 1, CtInvocationKind.Check, false)
    conflict_inv2.fn_logic_digest = 5050
    let rc2 = svc.execute(conflict_inv2, world, interp_conflicting_dep, None)
    assert(!rc2.cache_hit)

    // Stale LSP revision rejected
    let _ = svc.advance_revision()
    let r_stale = svc.execute(make_inv(4, 1, CtInvocationKind.Check, false), world, interp_with_negative_dep, None)
    assert(r_stale.revision_stale)

    // 6. CtHostState capability denial, fuel exhaustion, non-XOR query deps, multi-emission, handle ABA
    let mut hs = CtHostState.new(10, const_caps, 10, 4, 128, 2, 999)
    defer hs.drop()
    let sp = hs.svc_arena_alloc(16, 8) catch { return 10 }
    assert_eq(sp.len, 16)
    assert_eq(hs.svc_emit_tokens(sp, 1, 1).code, CT_STATUS_SANDBOX_VIOLATION)
    assert(hs.svc_read_ast_node(1, true, 123).is_err())
    assert_eq(hs.svc_poll(6, sp).code, CT_STATUS_SUCCESS)
    assert_eq(hs.svc_poll(6, sp).code, CT_STATUS_FUEL_EXHAUSTED)

    let mut ms = CtHostState.new(11, macro_caps, 100, 4, 128, 4, 999)
    defer ms.drop()
    assert(ms.svc_read_query(999, 1, false, 0).is_err())
    let _ = ms.svc_read_query(CT_QUERY_TYPE_SIZE, 42, false, 0) catch { return 11 }
    assert_eq(ms.read_set.negative_count, 1)

    // P1 #6: Two (query_kind, target_id) pairs with identical (query_kind << 40) ^ target_id
    // MUST be tracked distinctly!
    // (1 << 40) ^ 0 == (3 << 40) ^ (2 << 40)
    let _ = ms.svc_read_query(1, 0, true, 111) catch { return 15 }
    let _ = ms.svc_read_query(3, 2199023255552, true, 222) catch { return 16 }
    assert_eq(ms.read_set.len(), 3)
    assert(!ms.read_set.conflicted)

    // P1 #7: Multiple emit_tokens & emit_diagnostic calls preserve ALL records
    let sp1 = ms.svc_arena_alloc(8, 8) catch { return 17 }
    let sp2 = ms.svc_arena_alloc(8, 8) catch { return 18 }
    assert_eq(ms.svc_emit_diagnostic(sp1).code, CT_STATUS_SUCCESS)
    assert_eq(ms.svc_emit_diagnostic(sp2).code, CT_STATUS_SUCCESS)
    assert_eq(ms.diag_sink.emitted_count, 2)
    assert_eq(ms.emitted_diag_spans.len(), 2)
    assert_eq(ms.emitted_diag_spans.index_get(0).offset, sp1.offset)
    assert_eq(ms.emitted_diag_spans.index_get(1).offset, sp2.offset)

    assert_eq(ms.svc_emit_tokens(sp1, 3, 10).code, CT_STATUS_SUCCESS)
    assert_eq(ms.svc_emit_tokens(sp2, 4, 20).code, CT_STATUS_SUCCESS)
    assert_eq(ms.emitted_tokens, 7)
    assert_eq(ms.emitted_token_bufs.len(), 2)
    assert_eq(ms.emitted_token_bufs.index_get(0).count, 3)
    assert_eq(ms.emitted_token_bufs.index_get(1).count, 4)

    let h_ast = ms.svc_read_ast_node(7, true, 8888) catch { return 12 }
    assert(ms.handles.is_valid(h_ast))
    let resolved_ast = ms.handles.resolve(h_ast) catch { return 13 }
    assert_eq(resolved_ast, 8888)
    let _ = ms.handles.remove(h_ast) catch { return 14 }
    assert(!ms.handles.is_valid(h_ast))

    // 7. Pointer-free wire protocol round-trip, exact ASCII magic bytes "CTJ2", legacy CTJ1 rejection, & corruption rejection
    let req = CtWireInvokeRequest {
        invocation_id: 42,
        revision_id: 3,
        invocation_kind: 5,
        depth_budget: 64,
        capabilities_mask: macro_caps,
        fuel_budget: 50000,
        arena_budget_bytes: 65536,
        fn_logic_digest: 0x1122334455667788,
        args_digest: 0x99AABBCCDDEEFF00,
    }
    let req_bytes = ct_wire_encode_invoke_req(req)
    assert_eq(req_bytes[0], 0x43)
    assert_eq(req_bytes[1], 0x54)
    assert_eq(req_bytes[2], 0x4A)
    assert_eq(req_bytes[3], 0x32)
    let req_dec = ct_wire_decode_invoke_req(req_bytes) catch { return 20 }
    assert_eq(req_dec.invocation_id, 42)
    assert_eq(req_dec.fn_logic_digest, 0x1122334455667788)

    let resp = CtWireInvokeResponse {
        invocation_id: 42,
        status: CtStatus.from_code(CT_STATUS_SEMANTIC_TRAP),
        emitted_tokens: 7,
        value: CtValue.from_i64(-12345),
        primary_span: CtSpan.new(10, 4),
        fuel_used: 99,
        read_set_digest: 7777,
    }
    let resp_bytes = ct_wire_encode_invoke_resp(resp)
    assert_eq(resp_bytes[0], 0x43)
    assert_eq(resp_bytes[1], 0x54)
    assert_eq(resp_bytes[2], 0x4A)
    assert_eq(resp_bytes[3], 0x32)
    let resp_dec = ct_wire_decode_invoke_resp(resp_bytes) catch { return 21 }
    assert_eq(resp_dec.status.code, CT_STATUS_SEMANTIC_TRAP)
    assert_eq(resp_dec.emitted_tokens, 7)
    assert_eq(resp_dec.primary_span.offset, 10)
    assert_eq(resp_dec.fuel_used, 99)

    let mut corrupt = req_bytes
    corrupt.set(3, 0x31)
    assert(ct_wire_decode_invoke_req(corrupt).is_err())
    corrupt.set(3, 0x32)
    corrupt.set(4, 1)
    assert(ct_wire_decode_invoke_req(corrupt).is_err())
    corrupt.set(0, 0x00)
    assert(ct_wire_decode_invoke_req(corrupt).is_err())

    println("CTJIT_U4_CORE_OK")
    return 0
}
"""
        run = _run_inline_kova(code)
        self.assertIn("CTJIT_U4_CORE_OK", run.stdout)


if __name__ == "__main__":
    unittest.main()
