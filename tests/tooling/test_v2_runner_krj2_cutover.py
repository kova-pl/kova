#!/usr/bin/env python3
"""Track V2 (`feat/053-v2-runner-krj2`) end-to-end verification suite:
1. Retired `compiler/opt/persistent_test_host.kova`, zero `KTH1` and zero
   `PersistentTestHost` references across `compiler/`.
2. CI Ratchet R12 (`status == "pass"`, `kth1_refs == 0`, `persistent_test_host_refs == 0`)
   and R11 (`status == "pass"`, `ctj1_refs == 0`, `ctj2_refs > 0`) clean, plus
   zero violations on `audit_stage1_boundaries.py`, `audit_std_core_boundaries.py`,
   and `audit_isa_boundaries.py`.
3. Live `stage1.host_test_runner` KRJ2 cutover (`CleanRunnerPool`, binary KRJ2
   PREPARE/EXEC_COMMIT/EXIT/SHUTDOWN framing, legacy KTH1 rejection).
4. Live `stage1.ct_jit.ct_engine` and `stage1.ct_jit.bootstrap_stub` wired with
   `stage1.v2.jit.{ctj2_dispatch, ctj2_pool, ctj2_protocol}` (5-tier dispatch,
   worker pool lifecycle, native code cache, and CTJ2 binary invoke framing).
5. Live `kova test --discover --json` reports `runner_protocol: "KRJ2"` and
   `kova check compiler/obsd_main.kova` stays 100% green.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
DEFAULT_BUILD_DIR = Path(os.environ.get("KOVA_BUILD_DIR", str(ROOT / "build")))
KOVA_BIN = Path(os.environ.get("KOVA_BIN", str(DEFAULT_BUILD_DIR / f"kova{EXE}")))
KOVA_BACKEND_RSP = Path(
    os.environ.get("KOVA_BACKEND_RSP", str(KOVA_BIN.parent / "keel_backend_libs.rsp"))
)


def _kova_env() -> dict[str, str]:
    env = os.environ.copy()
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KEEL_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    env["KEEL_STD_DIR"] = str(ROOT / "std")
    if KOVA_BACKEND_RSP.is_file():
        env["KOVA_BACKEND_RSP"] = str(KOVA_BACKEND_RSP)
    if os.name == "nt":
        env["PATH"] = str(KOVA_BIN.parent) + os.pathsep + env.get("PATH", "")
    env["KOVA_DAEMON"] = "0"
    return env


LIVE_V2_WIRING_TEST_KOVA = r"""
package main

import std.collections.{Vec}
import stage1.host_test_runner.{
    TestRunSummary,
    host_test_batch_probe,
    host_test_decision_source,
    host_test_host_decode,
    host_test_host_encode,
    host_test_host_reply_is_bye,
    host_test_krj2_encode_shutdown_frame,
    host_test_krj2_is_shutdown_frame,
    host_test_runner_pool_create,
}
import stage1.ct_jit.ct_engine.{CtEvalEngine, CtJitCliMode}
import stage1.ct_jit.bootstrap_stub.{ct_jit_bootstrap_route_check, ct_jit_v2_route_tier}
import stage1.ct_jit.ct_ir.{CtIrFunc, CtIrInst, CtIrProgram, CtHostQuerySnapshot, CtEvalTrace, ct_ir_interpret}
import stage1.ct_jit.host_services.{CtHostState}
import stage1.comptime.contract.{
    CtInvocation,
    CtInvocationKind,
    CtFuelSchedule,
    CtTargetSemantics,
    ct_terminal_status_code,
}
import stage1.comptime.capabilities.{ct_capabilities_for_kind}
import stage1.comptime.semantic_policy.{CtHostEnvironment}
import stage1.dev_cache.shm_zero_copy_comptime.{ComptimeWorldEntry}
import stage1.storage.vec.{DomainVec}
import stage1.v2.jit.ctj2_protocol.{CTJ2_OP_INVOKE_REQ, ctj2_decode_frame, ctj2_decode_invoke_req}
import stage1.v2.jit.runner_krj2.{Krj2GraphChunk, krj2_encode_graph_chunk, krj2_decode_graph_chunk}
import stage1.v2.jit.ctj2_types.{digest256_from_byte}

fn fake_native_exec(
    prog: CtIrProgram,
    args: Vec[i64],
    mut hs: CtHostState,
    snaps: Vec[CtHostQuerySnapshot],
    sched: CtFuelSchedule,
    _kind_id: u32,
) -> Result[CtEvalTrace, String] {
    return Ok(ct_ir_interpret(prog, args, hs, snaps, sched))
}

fn make_confined_env() -> CtHostEnvironment {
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

fn make_const_prog() -> CtIrProgram {
    let mut f = CtIrFunc.new(1, 0, 1)
    f.push(CtIrInst.const_i64(0, 42))
    f.push(CtIrInst.ret(0, 2))
    let mut prog = CtIrProgram.new(1)
    prog.add_func(move f)
    return prog
}

fn make_inv(id: u64, fn_digest: i64, bypass: bool) -> CtInvocation {
    return CtInvocation {
        invocation_id: id,
        revision_id: 1,
        kind: CtInvocationKind.ComptimeFn,
        fn_logic_digest: fn_digest,
        canonical_args_digest: 7,
        target: CtTargetSemantics.host_64_le("host", 1),
        fuel_budget: 0, // exercise v2 normalize_fuel_budget(0) -> 1_000_000
        depth_budget: 0, // exercise v2 normalize_depth_budget(0) -> 128
        arena_budget_bytes: 4096,
        capabilities_mask: ct_capabilities_for_kind(CtInvocationKind.ComptimeFn),
        bypass_cache: bypass,
        allow_native: true,
    }
}

fn main() -> i32 {
    // 1. Live KRJ2 host_test_runner verification
    let dec = host_test_batch_probe(12)
    assert(dec.use_batch)
    assert_eq(dec.passed, 12)
    assert_eq(dec.failed, 0)
    assert_eq(dec.trapped, 0)
    assert_eq(host_test_decision_source(dec), "KRJ2 OK 12 0 0 0 0")

    let sum = host_test_host_decode("KRJ2 OK 5 0 0 1 777") catch { return 10 }
    assert_eq(sum.passed, 5)
    assert_eq(sum.skipped_unaffected, 1)
    assert_eq(sum.digest, 777)
    assert_eq(host_test_host_encode(sum), "KRJ2 OK 5 0 0 1 777")
    assert(host_test_host_decode("KTH1 OK 5 0 0 1 777").is_err())
    assert(host_test_host_decode("KRJ2 OK -1 0 0 0 777").is_err())
    assert(host_test_host_reply_is_bye("KRJ2 SHUTDOWN"))
    assert(!host_test_host_reply_is_bye("KTH1 BYE"))

    // P1-3: u64 overflow in krj2_decode_graph_chunk MUST be rejected (offset + clen wraparound)
    let mut ovf_chunk = Vec[u8].new()
    ovf_chunk.push(0xAA)
    ovf_chunk.push(0xBB)
    let ovf_raw = krj2_encode_graph_chunk(Krj2GraphChunk {
        graph_digest: digest256_from_byte(9),
        total_bytes: 16,
        chunk_offset: 18446744073709551615, // u64::MAX
        chunk_bytes: ovf_chunk,
    })
    assert(krj2_decode_graph_chunk(ovf_raw).is_err())

    let shut = host_test_krj2_encode_shutdown_frame(9, 1, 1, 50) catch { return 11 }
    assert(host_test_krj2_is_shutdown_frame(shut))

    let mut pool = host_test_runner_pool_create()
    let mut g1 = pool.claim_clean_generation() catch { return 12 }
    assert(!g1.tainted)
    let _ = g1.begin_load()
    let _ = g1.commit_run()
    assert(g1.tainted)
    let _ = g1.finish_run(0)
    let _ = pool.recycle_and_reap(g1)
    let mut g2 = pool.claim_clean_generation() catch { return 13 }
    assert(!g2.tainted)
    assert_eq(pool.reused_executed_processes, 0)
    let _ = pool.recycle_and_reap(g2)

    // 2. Live CTJ2 wiring in CtEvalEngine (5-tier dispatch + CtWorkerPool + CTJ2 framing)
    let mut eng = CtEvalEngine.new(CtJitCliMode.On, make_confined_env(), false)
    defer eng.drop()
    assert_eq(eng.v2_fuel_schedule_version, 2)

    let world = DomainVec[ComptimeWorldEntry].new()
    defer world.drop()
    let args = Vec[i64].new()
    let snaps = Vec[CtHostQuerySnapshot].new()

    // First call: compiles & installs into v2_pool slot 0, selects T3_SandboxedCtJit (3)
    let (r1, _) = eng.eval_ir(make_inv(1, 500, false), make_const_prog(), args, snaps, world, Some(fake_native_exec))
    assert_eq(ct_terminal_status_code(r1.status), 0)
    assert_eq(r1.value_digest, 42)
    assert_eq(eng.v2_dispatch_tier_id(), 3)
    assert_eq(eng.v2_pool_completed_calls(), 1)

    // Second call (cached): hits semantic cache -> T0_SemanticCache (0)
    let (r2, _) = eng.eval_ir(make_inv(2, 500, false), make_const_prog(), args, snaps, world, Some(fake_native_exec))
    assert(r2.cache_hit)
    assert_eq(eng.v2_dispatch_tier_id(), 0)

    // Third call (bypass cache, same compiled key): hits v2_pool native_cache exactly ONCE (no double-count)!
    let (r3, _) = eng.eval_ir(make_inv(3, 500, true), make_const_prog(), args, snaps, world, Some(fake_native_exec))
    assert_eq(r3.value_digest, 42)
    assert_eq(eng.v2_dispatch_tier_id(), 3)
    assert_eq(eng.v2_pool_completed_calls(), 2)
    assert_eq(eng.v2_pool_native_cache_hits(), 1)

    // P1-1: v2_encode_invoke_frame MUST mask granted_caps by kind and reject > u32::MAX arena budget
    let mut over_cap_inv = make_inv(4, 500, true)
    over_cap_inv.capabilities_mask = 0xFFFFFFFFFFFFFFFF
    let frame = eng.v2_encode_invoke_frame(over_cap_inv, 99, 1, 1, 1) catch { return 20 }
    let dec_f = ctj2_decode_frame(frame) catch { return 21 }
    assert_eq(dec_f.header.opcode, CTJ2_OP_INVOKE_REQ)
    let dec_req = ctj2_decode_invoke_req(dec_f.payload) catch { return 22 }
    assert_eq(dec_req.fuel_schedule_version, 2)
    assert_eq(dec_req.fuel_limit, 1000000)
    assert_eq(dec_req.max_depth, 128)
    assert_eq(dec_req.granted_caps, ct_capabilities_for_kind(CtInvocationKind.ComptimeFn))

    let mut huge_arena_inv = make_inv(5, 500, true)
    huge_arena_inv.arena_budget_bytes = 5000000000 // > u32::MAX
    assert(eng.v2_encode_invoke_frame(huge_arena_inv, 99, 1, 2, 1).is_err())

    // P1-2: Auto mode on trivial 2-op scalar program stays on T1_InlineInterpreter (tier 1) without invoking native
    let mut auto_eng = CtEvalEngine.new(CtJitCliMode.Auto, make_confined_env(), false)
    defer auto_eng.drop()
    let (ar1, _) = auto_eng.eval_ir(make_inv(6, 501, true), make_const_prog(), args, snaps, world, Some(fake_native_exec))
    assert_eq(ct_terminal_status_code(ar1.status), 0)
    assert_eq(ar1.value_digest, 42)
    assert_eq(auto_eng.v2_dispatch_tier_id(), 1)
    assert_eq(auto_eng.v2_pool_completed_calls(), 0)

    // Worker respawn advances generation in v2_pool
    let gen_before = eng.v2_pool.slots[0].generation
    eng.record_worker_respawn()
    assert(eng.v2_pool.slots[0].generation > gen_before)

    // 3. Live bootstrap_stub V2 route tier check
    let off_route = ct_jit_bootstrap_route_check("off", "") catch { return 30 }
    assert_eq(off_route, "interpreter")
    let off_tier = ct_jit_v2_route_tier("off", "") catch { return 31 }
    assert_eq(off_tier, 2)
    assert(ct_jit_v2_route_tier("on", "").is_err())

    println("V2 KRJ2 + CTJ2 LIVE CUTOVER PASS")
    return 0
}
"""


class V2RunnerKrj2CutoverTests(unittest.TestCase):
    def test_persistent_test_host_retired_and_zero_kth1_refs(self) -> None:
        self.assertFalse(
            (ROOT / "compiler" / "opt" / "persistent_test_host.kova").exists(),
            "compiler/opt/persistent_test_host.kova must be deleted",
        )
        pat_kth1 = re.compile(r"\bKTH1\b")
        pat_pth = re.compile(r"\bPersistentTestHost\b")
        kth1_hits: list[str] = []
        pth_hits: list[str] = []
        for path in (ROOT / "compiler").rglob("*.kova"):
            text = path.read_text(encoding="utf-8", errors="replace")
            if pat_kth1.search(text):
                kth1_hits.append(str(path.relative_to(ROOT)))
            if pat_pth.search(text):
                pth_hits.append(str(path.relative_to(ROOT)))
        self.assertEqual(kth1_hits, [], f"Legacy KTH1 references remain in compiler/: {kth1_hits}")
        self.assertEqual(pth_hits, [], f"Legacy PersistentTestHost references remain in compiler/: {pth_hits}")

    def test_boundaries_and_r11_r12_ratchets_clean(self) -> None:
        for script in (
            "audit_stage1_boundaries.py",
            "audit_std_core_boundaries.py",
            "audit_isa_boundaries.py",
        ):
            proc = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts" / script)],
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

        ratchet = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts" / "check_v2_ratchets.py"), "--mode", "baseline", "--json"],
            cwd=str(ROOT),
            text=True,
            capture_output=True,
            timeout=120,
        )
        self.assertEqual(ratchet.returncode, 0, f"ratchet script failed:\n{ratchet.stdout}\n{ratchet.stderr}")
        doc = json.loads(ratchet.stdout)
        self.assertEqual(doc["summary"]["failed"], 0, doc["summary"])
        by_id = {r["id"]: r for r in doc["ratchets"]}
        r11 = by_id["R11"]
        r12 = by_id["R12"]
        self.assertEqual(r11["status"], "pass", r11)
        self.assertEqual(r11["metrics"]["ctj1_refs"], 0, r11)
        self.assertGreater(r11["metrics"]["ctj2_refs"], 0, r11)
        self.assertEqual(r12["status"], "pass", r12)
        self.assertEqual(r12["metrics"]["kth1_refs"], 0, r12)
        self.assertEqual(r12["metrics"]["persistent_test_host_refs"], 0, r12)

    def test_obsd_main_check_green(self) -> None:
        if not KOVA_BIN.is_file():
            self.fail(f"Kova binary not found at {KOVA_BIN}")
        proc = subprocess.run(
            [str(KOVA_BIN), "check", str(ROOT / "compiler" / "obsd_main.kova")],
            cwd=str(ROOT),
            env=_kova_env(),
            text=True,
            capture_output=True,
            timeout=240,
        )
        self.assertEqual(proc.returncode, 0, f"kova check obsd_main.kova failed:\n{proc.stdout}\n{proc.stderr}")

    def test_live_krj2_and_ctj2_wiring_executable(self) -> None:
        if not KOVA_BIN.is_file():
            self.fail(f"Kova binary not found at {KOVA_BIN}")
        with tempfile.TemporaryDirectory(prefix="kova-v2-cutover-") as td_s:
            td = Path(td_s)
            src = td / "main.kova"
            exe = td / f"v2_wiring_test{EXE}"
            src.write_text(LIVE_V2_WIRING_TEST_KOVA, encoding="utf-8")
            bld = subprocess.run(
                [str(KOVA_BIN), "build", str(src), "-o", str(exe)],
                cwd=str(ROOT),
                env=_kova_env(),
                text=True,
                capture_output=True,
                timeout=180,
            )
            self.assertEqual(bld.returncode, 0, f"build failed:\n{bld.stdout}\n{bld.stderr}")
            run = subprocess.run(
                [str(exe)],
                cwd=str(ROOT),
                env=_kova_env(),
                text=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(run.returncode, 0, f"run failed:\n{run.stdout}\n{run.stderr}")
            self.assertIn("V2 KRJ2 + CTJ2 LIVE CUTOVER PASS", run.stdout)

    def test_discover_json_reports_krj2_protocol(self) -> None:
        if not KOVA_BIN.is_file():
            self.fail(f"Kova binary not found at {KOVA_BIN}")
        with tempfile.TemporaryDirectory(prefix="kova-v2-disc-") as td_s:
            td = Path(td_s)
            suite_dir = td / "tests" / "sample"
            suite_dir.mkdir(parents=True)
            (suite_dir / "ok_test.kova").write_text('@test("ok")\nfn ok() { assert_eq(1, 1) }\n', encoding="utf-8")
            proc = subprocess.run(
                [str(KOVA_BIN), "test", "--discover", "--root", str(td), "tests/sample", "--check", "--json"],
                cwd=str(td),
                env=_kova_env(),
                text=True,
                capture_output=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, f"discover --check failed:\n{proc.stdout}\n{proc.stderr}")
            doc = json.loads(proc.stdout)
            self.assertEqual(doc["summary"]["runner_protocol"], "KRJ2", doc)
            self.assertEqual(doc["summary"]["passed"], 1, doc)
            self.assertEqual(doc["summary"]["failed"], 0, doc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
