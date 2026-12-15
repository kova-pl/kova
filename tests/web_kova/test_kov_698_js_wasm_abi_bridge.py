import json
import pathlib
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "kova_web"))
import kova_wasm_abi_gen as c4  # noqa: E402


class TestKov698JsWasmAbiBridge(unittest.TestCase):
    def test_abi_generator_compile_time_gates(self) -> None:
        ok = c4.generate_wasm_abi_descriptor(
            {
                "export_name": "compute_layout",
                "abi_version": 1,
                "call_kind": "sync",
                "may_suspend": False,
                "has_js_fallback": True,
                "js_fallback_verified_equivalent": True,
            }
        )
        self.assertEqual(ok["i64_wire_type"], "BigInt")

        with self.assertRaises(c4.WasmAbiGenError) as e1:
            c4.generate_wasm_abi_descriptor(
                {"export_name": "bad_fb", "call_kind": "sync", "has_js_fallback": True, "js_fallback_verified_equivalent": False}
            )
        self.assertEqual(e1.exception.code, "KC4_0001")

        with self.assertRaises(c4.WasmAbiGenError) as e2:
            c4.generate_wasm_abi_descriptor(
                {"export_name": "bad_sync", "call_kind": "sync", "may_suspend": True}
            )
        self.assertEqual(e2.exception.code, "KC4_0002")

        with self.assertRaises(c4.WasmAbiGenError) as e3:
            c4.generate_wasm_abi_descriptor(
                {"export_name": "bad_dom", "call_kind": "sync", "touches_dom_directly_from_wasm": True}
            )
        self.assertEqual(e3.exception.code, "KC4_0004")

    def test_bigint_nested_option_memory_grow_reentry_handles_and_revision_fence(self) -> None:
        bridge_url = json.dumps((ROOT / "runtime/wasm/loader/kova-wasm-abi-bridge.mjs").as_uri())
        esm_url = json.dumps((ROOT / "runtime/web/esm_runtime.mjs").as_uri())
        js = f"""
import {{
  RevisionFencedBridge,
  encodeNestedOptionUtf8,
  decodeNestedOptionUtf8,
  transferUint8ArrayToWasm
}} from {bridge_url};
import {{ Some, None }} from {esm_url};

// 1) Nested Option[Option[String]] roundtrip + UTF-8 fidelity
const rtNone = decodeNestedOptionUtf8(encodeNestedOptionUtf8(None));
const rtSomeNone = decodeNestedOptionUtf8(encodeNestedOptionUtf8(Some(None)));
const rtSomeText = decodeNestedOptionUtf8(encodeNestedOptionUtf8(Some(Some("🚀Kova混合ABI"))));

// 2) Real WebAssembly memory.grow during reentry + i64 BigInt + trap cleanup!
const mem = new WebAssembly.Memory({{ initial: 1, maximum: 4 }});
new DataView(mem.buffer).setBigUint64(0, 18446744073709551614n, true);

const bridge = new RevisionFencedBridge({{ instanceId: 7, abiVersion: 1 }});
let expiredBorrowErr = null;
let grownBorrowErr = null;
let capturedRef = null;

bridge.withBorrowedSlice(mem, 0, 8, (view) => {{
  capturedRef = view;
  const firstRead = new DataView(view.readBytes().buffer, 0, 8).getBigUint64(0, true);
  if (firstRead !== 18446744073709551614n) throw new Error("u64 mismatch");
  // Simulate reentry causing memory.grow(1) -> must invalidate existing borrowed view!
  mem.grow(1);
  try {{ view.readBytes(); }} catch (e) {{ grownBorrowErr = e.trapCode; }}
}});
try {{ capturedRef.readBytes(); }} catch (e) {{ expiredBorrowErr = e.trapCode; }}

// 3) Transfer ownership detaches sender buffer and survives allocFn triggering memory.grow!
const srcBuf = new Uint8Array([10, 20, 30, 40]);
const xfer = transferUint8ArrayToWasm(srcBuf, mem, () => {{
  mem.grow(1);
  return 64;
}});
const wasmCopied = Array.from(new Uint8Array(mem.buffer, xfer.ptr, xfer.len));

// 4) Generation handle + callback deregistration + partial-init trap cleanup
const disposedLog = [];
const h1 = bridge.handles.insertOwned({{ name: "gpu_buf" }}, () => disposedLog.push("free:gpu_buf"));
bridge.handles.dispose(h1);
let staleHandleErr = null;
try {{ bridge.handles.resolve(h1); }} catch (e) {{ staleHandleErr = e.trapCode; }}

const cbId = bridge.handles.registerCallback((x) => x + 1n);
bridge.handles.unregisterCallback(cbId);
let deadCbErr = null;
try {{ bridge.handles.invokeCallback(cbId, 1n); }} catch (e) {{ deadCbErr = e.trapCode; }}

// 5) Stale revision suppression & Wasm unreachable trap releasing live handles
const revOld = bridge.currentRevision;
bridge.bumpRevision();
const staleRes = await bridge.runSuspendableCall(revOld, null, async () => "late_payload");

// Assemble minimal Wasm module with `unreachable` instruction (0x00) to test trap cleanup
const sec = (id, b) => [id, b.length, ...b];
const trapWasmBytes = new Uint8Array([
  0x00,0x61,0x73,0x6d, 0x01,0x00,0x00,0x00,
  ...sec(1, [1, 0x60, 0, 0]),
  ...sec(3, [1, 0]),
  ...sec(7, [1, 4, ...Buffer.from("boom"), 0, 0]),
  ...sec(10, [1, 3, 0, 0x00, 0x0b])
]);
const trapInst = new WebAssembly.Instance(new WebAssembly.Module(trapWasmBytes), {{}});
bridge.handles.insertOwned({{ name: "partial_res" }}, () => disposedLog.push("free:partial_res"));
let wasmTrapCode = null;
try {{
  await bridge.runSuspendableCall(bridge.currentRevision, null, async () => trapInst.exports.boom());
}} catch (e) {{
  wasmTrapCode = e.trapCode;
}}

process.stdout.write(JSON.stringify({{
  rtNone, rtSomeNone, rtSomeText,
  grownBorrowErr, expiredBorrowErr,
  xferDetached: xfer.sourceDetached, wasmCopied,
  staleHandleErr, deadCbErr,
  staleRes,
  wasmTrapCode,
  disposedLog
}}));
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", js], check=True, capture_output=True, text=True)
        res = json.loads(proc.stdout)
        self.assertEqual(res["rtNone"], {"$tag": "None"})
        self.assertEqual(res["rtSomeNone"], {"$tag": "Some", "val": {"$tag": "None"}})
        self.assertEqual(res["rtSomeText"], {"$tag": "Some", "val": {"$tag": "Some", "val": "🚀Kova混合ABI"}})
        self.assertEqual(res["grownBorrowErr"], "borrowed_view_detached_by_memory_grow")
        self.assertEqual(res["expiredBorrowErr"], "borrowed_view_expired")
        self.assertTrue(res["xferDetached"])
        self.assertEqual(res["wasmCopied"], [10, 20, 30, 40])
        self.assertEqual(res["staleHandleErr"], "stale_or_disposed_handle")
        self.assertEqual(res["deadCbErr"], "deregistered_callback")
        self.assertEqual(res["staleRes"], {"$tag": "Err", "err": "stale_revision_suppressed"})
        self.assertEqual(res["wasmTrapCode"], "wasm_unreachable_trap")
        self.assertEqual(res["disposedLog"], ["free:gpu_buf", "free:partial_res"])

    def test_kov_1701_stale_revision_abort_and_error_preserve_newer_handles_and_callbacks(self) -> None:
        bridge_url = json.dumps((ROOT / "runtime/wasm/loader/kova-wasm-abi-bridge.mjs").as_uri())
        js = f"""
import {{ RevisionFencedBridge }} from {bridge_url};

// 1) Stale rev1 aborted after bumpRevision() (both resolve-after-abort and reject-after-abort):
//    rev2 live handles (allocated without explicit ownerRevision) AND callbacks stay alive;
//    rev1 uncommitted handles & callbacks ARE disposed.
const bridge1 = new RevisionFencedBridge({{ instanceId: 1, abiVersion: 1 }});
const rev1 = bridge1.currentRevision;
const ac1 = new AbortController();
let rev1Disposed = false;
const h1 = bridge1.handles.allocate({{ name: "rev1_tmp" }}, () => {{ rev1Disposed = true; }});
const cb1 = bridge1.handles.registerCallback(() => "rev1_cb");

let releaseRev1;
const p1 = bridge1.runSuspendableCall(rev1, ac1.signal, () => new Promise((r) => {{ releaseRev1 = r; }}));

const rev2 = bridge1.bumpRevision();
let rev2Disposed = false;
const h2 = bridge1.handles.allocate({{ name: "rev2_live" }}, () => {{ rev2Disposed = true; }});
const cb2 = bridge1.handles.registerCallback((v) => `rev2:${{v}}`);

ac1.abort();
releaseRev1("stale");
const res1 = await p1;
const rev2DisposedAfterRev1Abort = rev2Disposed;

let h1ResolveErr = null;
try {{ bridge1.handles.resolve(h1); }} catch (e) {{ h1ResolveErr = e.trapCode; }}
let cb1InvokeErr = null;
try {{ bridge1.handles.invokeCallback(cb1); }} catch (e) {{ cb1InvokeErr = e.trapCode; }}

const h2Resolved = bridge1.handles.resolve(h2);
const cb2Result = bridge1.handles.invokeCallback(cb2, "ok");

// Also verify reject-on-abort path (catch branch when abortSignal.aborted === true)
const ac2 = new AbortController();
let rejectRev2;
let rev2TmpDisposed = false;
const h2Tmp = bridge1.handles.insertOwned({{ name: "rev2_abort_reject" }}, () => {{ rev2TmpDisposed = true; }});
const p2 = bridge1.runSuspendableCall(rev2, ac2.signal, () => new Promise((_, rej) => {{ rejectRev2 = rej; }}));
const rev3 = bridge1.bumpRevision();
let rev3Disposed = false;
const h3 = bridge1.handles.allocate({{ name: "rev3_live" }}, () => {{ rev3Disposed = true; }});
const cb3 = bridge1.handles.registerCallback((n) => n * 2);
ac2.abort();
rejectRev2(new Error("AbortError"));
const res2 = await p2;
const rev2DisposedAfterRev2Abort = rev2Disposed;

const h3Resolved = bridge1.handles.resolve(h3);
const cb3Result = bridge1.handles.invokeCallback(cb3, 21);

// 2) Stale revision throwing/rejecting after bumpRevision() WITHOUT abort:
//    newer revision handles & callbacks remain alive, stale revision uncommitted handles/callbacks disposed.
const bridge2 = new RevisionFencedBridge({{ instanceId: 2, abiVersion: 1 }});
const rA = bridge2.currentRevision;
let rejectRA;
let rADisposed = false;
let rACallScopedDisposed = false;
const hA = bridge2.handles.allocate({{ name: "rA_tmp" }}, () => {{ rADisposed = true; }});
const cbA = bridge2.handles.registerCallback(() => "rA");
const pA = bridge2.runSuspendableCall(rA, null, () => {{
  bridge2.handles.allocate({{ name: "rA_in_call" }}, () => {{ rACallScopedDisposed = true; }});
  return new Promise((_, rej) => {{ rejectRA = rej; }});
}});

const rB = bridge2.bumpRevision();
let rBDisposed = false;
const hB = bridge2.handles.allocate({{ name: "rB_live" }}, () => {{ rBDisposed = true; }});
const cbB = bridge2.handles.registerCallback((s) => `B:${{s}}`);

rejectRA(new Error("stale_network_failure"));
let staleThrowMsg = null;
try {{
  await pA;
}} catch (err) {{
  staleThrowMsg = err.message;
}}
let hAErr = null;
try {{ bridge2.handles.resolve(hA); }} catch (e) {{ hAErr = e.trapCode; }}
let cbAErr = null;
try {{ bridge2.handles.invokeCallback(cbA); }} catch (e) {{ cbAErr = e.trapCode; }}
const hBResolved = bridge2.handles.resolve(hB);
const cbBResult = bridge2.handles.invokeCallback(cbB, "alive");

// 3) Call invoked with ALREADY-stale expectedRevision and pre-aborted AbortSignal:
//    rB handles & callbacks remain completely untouched!
const preAborted = new AbortController();
preAborted.abort();
let loaderRanOnPreAborted = false;
const preAbortRes = await bridge2.runSuspendableCall(rA, preAborted.signal, async () => {{
  loaderRanOnPreAborted = true;
  return "never";
}});
const hBAfterPreAbort = bridge2.handles.resolve(hB);
const cbBAfterPreAbort = bridge2.handles.invokeCallback(cbB, "still_alive");

process.stdout.write(JSON.stringify({{
  case1: {{
    res1,
    rev1Disposed,
    rev2DisposedAfterRev1Abort,
    rev2DisposedAfterRev2Abort,
    h1ResolveErr,
    cb1InvokeErr,
    h2Resolved,
    cb2Result,
    res2,
    rev2TmpDisposed,
    rev3Disposed,
    h3Resolved,
    cb3Result,
  }},
  case2: {{
    staleThrowMsg,
    rADisposed,
    rACallScopedDisposed,
    rBDisposed,
    hAErr,
    cbAErr,
    hBResolved,
    cbBResult,
  }},
  case3: {{
    preAbortRes,
    loaderRanOnPreAborted,
    rBDisposedAfterPreAbort: rBDisposed,
    hBAfterPreAbort,
    cbBAfterPreAbort,
  }},
}}));
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", js], check=True, capture_output=True, text=True)
        out = json.loads(proc.stdout)

        c1 = out["case1"]
        self.assertEqual(c1["res1"], {"$tag": "Err", "err": "cancelled_during_load"})
        self.assertTrue(c1["rev1Disposed"])
        self.assertFalse(c1["rev2DisposedAfterRev1Abort"])
        self.assertTrue(c1["rev2DisposedAfterRev2Abort"])
        self.assertEqual(c1["h1ResolveErr"], "stale_or_disposed_handle")
        self.assertEqual(c1["cb1InvokeErr"], "deregistered_callback")
        self.assertEqual(c1["h2Resolved"], {"name": "rev2_live"})
        self.assertEqual(c1["cb2Result"], "rev2:ok")
        self.assertEqual(c1["res2"], {"$tag": "Err", "err": "cancelled_during_load"})
        self.assertTrue(c1["rev2TmpDisposed"])
        self.assertFalse(c1["rev3Disposed"])
        self.assertEqual(c1["h3Resolved"], {"name": "rev3_live"})
        self.assertEqual(c1["cb3Result"], 42)

        c2 = out["case2"]
        self.assertEqual(c2["staleThrowMsg"], "stale_network_failure")
        self.assertTrue(c2["rADisposed"])
        self.assertTrue(c2["rACallScopedDisposed"])
        self.assertFalse(c2["rBDisposed"])
        self.assertEqual(c2["hAErr"], "stale_or_disposed_handle")
        self.assertEqual(c2["cbAErr"], "deregistered_callback")
        self.assertEqual(c2["hBResolved"], {"name": "rB_live"})
        self.assertEqual(c2["cbBResult"], "B:alive")

        c3 = out["case3"]
        self.assertEqual(c3["preAbortRes"], {"$tag": "Err", "err": "cancelled_before_start"})
        self.assertFalse(c3["loaderRanOnPreAborted"])
        self.assertFalse(c3["rBDisposedAfterPreAbort"])
        self.assertEqual(c3["hBAfterPreAbort"], {"name": "rB_live"})
        self.assertEqual(c3["cbBAfterPreAbort"], "B:still_alive")

    def test_kov_1701_active_revision_rollback_preserves_committed_handles_and_disposer_error_isolation(self) -> None:
        bridge_url = json.dumps((ROOT / "runtime/wasm/loader/kova-wasm-abi-bridge.mjs").as_uri())
        js = f"""
import {{ GenerationHandleTable, RevisionFencedBridge }} from {bridge_url};

// 4) Active revision commit -> subsequent active revision (and same-revision) abort/trap:
//    uncommitted handles/callbacks are 100% disposed, while previously committed state & handles survive!
const bridge = new RevisionFencedBridge({{ instanceId: 9, abiVersion: 1 }});
const rev1 = bridge.currentRevision;
let committedDisposed = false;
const hCommitted = bridge.handles.allocate({{ name: "committed_dom_root" }}, () => {{ committedDisposed = true; }});
const cbCommitted = bridge.handles.registerCallback((x) => `root:${{x}}`);

const commitRes = await bridge.runSuspendableCall(rev1, null, async () => ({{ view: "dashboard" }}));

// 4a) Same-revision failed second call rolls back only uncommitted handles/callbacks, keeping committed ones!
let sameRevTmpDisposed = false;
const hSameTmp = bridge.handles.allocate({{ name: "same_rev_tmp" }}, () => {{ sameRevTmpDisposed = true; }});
const cbSameTmp = bridge.handles.registerCallback(() => "tmp");
let sameRevErr = null;
try {{
  await bridge.runSuspendableCall(rev1, null, async () => {{
    throw new Error("same_rev_boom");
  }});
}} catch (e) {{
  sameRevErr = e.message;
}}
let hSameTmpErr = null;
try {{ bridge.handles.resolve(hSameTmp); }} catch (e) {{ hSameTmpErr = e.trapCode; }}
let cbSameTmpErr = null;
try {{ bridge.handles.invokeCallback(cbSameTmp); }} catch (e) {{ cbSameTmpErr = e.trapCode; }}

// 4b) Advance to rev2 (active), allocate uncommitted handles/callbacks, then abort AND trap -> zero leak,
//     while rev1 committed state/handles/callbacks remain intact!
const rev2 = bridge.bumpRevision();
const ac2 = new AbortController();
let rev2AbortTmpDisposed = false;
const h2AbortTmp = bridge.handles.allocate({{ name: "rev2_abort_tmp" }}, () => {{ rev2AbortTmpDisposed = true; }});
const cb2AbortTmp = bridge.handles.registerCallback(() => "rev2_abort_cb");
const rev2AbortRes = await bridge.runSuspendableCall(rev2, ac2.signal, async () => {{
  ac2.abort();
  return "never_commits";
}});
let h2AbortErr = null;
try {{ bridge.handles.resolve(h2AbortTmp); }} catch (e) {{ h2AbortErr = e.trapCode; }}
let cb2AbortErr = null;
try {{ bridge.handles.invokeCallback(cb2AbortTmp); }} catch (e) {{ cb2AbortErr = e.trapCode; }}

const sec = (id, b) => [id, b.length, ...b];
const trapWasmBytes = new Uint8Array([
  0x00,0x61,0x73,0x6d, 0x01,0x00,0x00,0x00,
  ...sec(1, [1, 0x60, 0, 0]),
  ...sec(3, [1, 0]),
  ...sec(7, [1, 4, ...Buffer.from("boom"), 0, 0]),
  ...sec(10, [1, 3, 0, 0x00, 0x0b])
]);
const trapInst = new WebAssembly.Instance(new WebAssembly.Module(trapWasmBytes), {{}});
let rev2TrapTmpDisposed = false;
const h2TrapTmp = bridge.handles.allocate({{ name: "rev2_trap_tmp" }}, () => {{ rev2TrapTmpDisposed = true; }});
let rev2TrapCode = null;
try {{
  await bridge.runSuspendableCall(rev2, null, async () => trapInst.exports.boom());
}} catch (e) {{
  rev2TrapCode = e.trapCode;
}}
let h2TrapErr = null;
try {{ bridge.handles.resolve(h2TrapTmp); }} catch (e) {{ h2TrapErr = e.trapCode; }}

const committedStateAfter = bridge.committedState;
const committedHandleAfter = bridge.handles.resolve(hCommitted);
const committedCbAfter = bridge.handles.invokeCallback(cbCommitted, "intact");

// 5) Exception isolation in disposeRevision() and disposeAll() (including multiple throwers & falsy throw):
const table = new GenerationHandleTable(11, 1);
const revIsoLog = [];
const hKeep = table.allocate({{ id: "keep_rev2" }}, () => revIsoLog.push("keep_rev2_disposed"), 2);
const cbKeep = table.registerCallback(() => "keep_cb", 2);

const hR1First = table.allocate({{ id: "r1_1" }}, () => revIsoLog.push("r1_1"), 1);
const hR1Second = table.allocate({{ id: "r1_2" }}, () => {{
  revIsoLog.push("r1_2_throw");
  throw new Error("second_err");
}}, 1);
const hR1Third = table.allocate({{ id: "r1_3" }}, () => {{
  revIsoLog.push("r1_3_throw_first");
  throw new Error("first_lifo_err");
}}, 1);
const cbR1 = table.registerCallback(() => "r1_cb", 1);

let disposeRevCaught = null;
try {{
  table.disposeRevision(1);
}} catch (e) {{
  disposeRevCaught = e.message;
}}

let r1FirstAfterErr = null;
try {{ table.resolve(hR1First); }} catch (e) {{ r1FirstAfterErr = e.trapCode; }}
let cbR1AfterErr = null;
try {{ table.invokeCallback(cbR1); }} catch (e) {{ cbR1AfterErr = e.trapCode; }}
const keepStillAlive = table.resolve(hKeep);
const keepCbStillAlive = table.invokeCallback(cbKeep);

// Test disposeAll() with falsy thrown value (`null`) followed by normal disposers
const allLog = [];
const tableAll = new GenerationHandleTable(12);
const hAll1 = tableAll.allocate({{ id: "a1" }}, () => allLog.push("a1_clean"));
const hAll2 = tableAll.allocate({{ id: "a2" }}, () => {{
  allLog.push("a2_throw_err");
  throw new Error("later_err");
}});
const hAll3 = tableAll.allocate({{ id: "a3" }}, () => {{
  allLog.push("a3_throw_null");
  throw null;
}});
const cbAll = tableAll.registerCallback(() => "all_cb");

let disposeAllCaughtSentinel = "not_caught";
try {{
  tableAll.disposeAll();
}} catch (e) {{
  disposeAllCaughtSentinel = e;
}}
let hAll1AfterErr = null;
try {{ tableAll.resolve(hAll1); }} catch (e) {{ hAll1AfterErr = e.trapCode; }}
let cbAllAfterErr = null;
try {{ tableAll.invokeCallback(cbAll); }} catch (e) {{ cbAllAfterErr = e.trapCode; }}

// Also verify fallbackConfig paths (verified fallback commits & cleans primary partial handles;
// unverified fallback rolls back revision without touching newer/committed handles)
let fbPrimaryTmpDisposed = false;
let fbFallbackHandleDisposed = false;
const rev3 = bridge.bumpRevision();
bridge.handles.allocate({{ name: "rev3_primary_tmp" }}, () => {{ fbPrimaryTmpDisposed = true; }});
let hFbLive;
const fbRes = await bridge.runSuspendableCall(
  rev3,
  null,
  async () => {{ throw new Error("primary_wasm_failed"); }},
  {{
    verifiedSemanticEquivalent: true,
    runJsFallback: async () => {{
      hFbLive = bridge.handles.allocate({{ name: "rev3_fb_committed" }}, () => {{ fbFallbackHandleDisposed = true; }});
      return {{ view: "fallback_dashboard" }};
    }},
  }}
);
const fbLiveResolved = bridge.handles.resolve(hFbLive);

process.stdout.write(JSON.stringify({{
  commitRes,
  sameRevErr,
  sameRevTmpDisposed,
  hSameTmpErr,
  cbSameTmpErr,
  rev2AbortRes,
  rev2AbortTmpDisposed,
  h2AbortErr,
  cb2AbortErr,
  rev2TrapCode,
  rev2TrapTmpDisposed,
  h2TrapErr,
  committedDisposed,
  committedStateAfter,
  committedHandleAfter,
  committedCbAfter,
  revIsoLog,
  disposeRevCaught,
  r1FirstAfterErr,
  cbR1AfterErr,
  keepStillAlive,
  keepCbStillAlive,
  allLog,
  disposeAllCaughtSentinel,
  hAll1AfterErr,
  cbAllAfterErr,
  tableAllSlotsLeft: tableAll.slots.size,
  tableAllCallbacksLeft: tableAll.callbacks.size,
  fbRes,
  fbPrimaryTmpDisposed,
  fbFallbackHandleDisposed,
  fbLiveResolved,
}}));
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", js], check=True, capture_output=True, text=True)
        out = json.loads(proc.stdout)

        self.assertEqual(out["commitRes"], {"$tag": "Ok", "val": {"view": "dashboard"}})
        self.assertEqual(out["sameRevErr"], "same_rev_boom")
        self.assertTrue(out["sameRevTmpDisposed"])
        self.assertEqual(out["hSameTmpErr"], "stale_or_disposed_handle")
        self.assertEqual(out["cbSameTmpErr"], "deregistered_callback")

        self.assertEqual(out["rev2AbortRes"], {"$tag": "Err", "err": "cancelled_during_load"})
        self.assertTrue(out["rev2AbortTmpDisposed"])
        self.assertEqual(out["h2AbortErr"], "stale_or_disposed_handle")
        self.assertEqual(out["cb2AbortErr"], "deregistered_callback")

        self.assertEqual(out["rev2TrapCode"], "wasm_unreachable_trap")
        self.assertTrue(out["rev2TrapTmpDisposed"])
        self.assertEqual(out["h2TrapErr"], "stale_or_disposed_handle")

        self.assertFalse(out["committedDisposed"])
        self.assertEqual(out["committedStateAfter"], {"view": "dashboard"})
        self.assertEqual(out["committedHandleAfter"], {"name": "committed_dom_root"})
        self.assertEqual(out["committedCbAfter"], "root:intact")

        # LIFO disposal ran all 3 rev-1 disposers despite 2 of them throwing, left rev-2 untouched, and rethrew first error
        self.assertEqual(out["revIsoLog"], ["r1_3_throw_first", "r1_2_throw", "r1_1"])
        self.assertEqual(out["disposeRevCaught"], "first_lifo_err")
        self.assertEqual(out["r1FirstAfterErr"], "stale_or_disposed_handle")
        self.assertEqual(out["cbR1AfterErr"], "deregistered_callback")
        self.assertEqual(out["keepStillAlive"], {"id": "keep_rev2"})
        self.assertEqual(out["keepCbStillAlive"], "keep_cb")

        # disposeAll isolated falsy `null` throw, ran all remaining disposers, cleared slots & callbacks, and rethrew `null`
        self.assertEqual(out["allLog"], ["a3_throw_null", "a2_throw_err", "a1_clean"])
        self.assertIsNone(out["disposeAllCaughtSentinel"])
        self.assertEqual(out["hAll1AfterErr"], "stale_or_disposed_handle")
        self.assertEqual(out["cbAllAfterErr"], "deregistered_callback")
        self.assertEqual(out["tableAllSlotsLeft"], 0)
        self.assertEqual(out["tableAllCallbacksLeft"], 0)

        self.assertEqual(out["fbRes"], {"$tag": "Ok", "val": {"view": "fallback_dashboard"}})
        self.assertTrue(out["fbPrimaryTmpDisposed"])
        self.assertFalse(out["fbFallbackHandleDisposed"])
        self.assertEqual(out["fbLiveResolved"], {"name": "rev3_fb_committed"})


    def test_kov_1701_post_await_sync_bump_and_same_revision_concurrent_scopes(self) -> None:
        bridge_url = json.dumps((ROOT / "runtime/wasm/loader/kova-wasm-abi-bridge.mjs").as_uri())
        js = f"""
import {{ RevisionFencedBridge }} from {bridge_url};

// Scenario 1: Primary path allocates resources AFTER await while revision bumped -> must dispose old, keep new.
const b1 = new RevisionFencedBridge({{ instanceId: 21, abiVersion: 1 }});
const b1Rev1 = b1.currentRevision;
let releaseS1;
let s1AfterDisposed = false;
let s1Rev2Disposed = false;
let s1AfterHandle;
let s1AfterCb;
const pS1 = b1.runSuspendableCall(b1Rev1, null, async (scope) => {{
  await new Promise((r) => {{ releaseS1 = r; }});
  s1AfterHandle = scope.allocate({{ name: "s1_post_await" }}, () => {{ s1AfterDisposed = true; }});
  s1AfterCb = scope.registerCallback(() => "s1_post_await_cb");
  return "s1_stale";
}});
b1.bumpRevision();
const hS1Rev2 = b1.handles.allocate({{ name: "s1_rev2" }}, () => {{ s1Rev2Disposed = true; }});
const cbS1Rev2 = b1.handles.registerCallback(() => "s1_rev2_cb");
releaseS1();
const s1Res = await pS1;
let s1AfterHandleErr = null;
try {{ b1.handles.resolve(s1AfterHandle); }} catch (e) {{ s1AfterHandleErr = e.trapCode; }}
let s1AfterCbErr = null;
try {{ b1.handles.invokeCallback(s1AfterCb); }} catch (e) {{ s1AfterCbErr = e.trapCode; }}

// Scenario 2: Fallback path allocates resources AFTER await while revision bumped -> must dispose old, keep new.
const b2 = new RevisionFencedBridge({{ instanceId: 22, abiVersion: 1 }});
const b2Rev1 = b2.currentRevision;
let releaseS2Fb;
let s2PrimaryDisposed = false;
let s2FbBeforeDisposed = false;
let s2FbAfterDisposed = false;
let s2Rev2Disposed = false;
let s2FbAfterHandle;
let s2FbAfterCb;
const pS2 = b2.runSuspendableCall(
  b2Rev1,
  null,
  async (scope) => {{
    scope.allocate({{ name: "s2_primary" }}, () => {{ s2PrimaryDisposed = true; }});
    throw new Error("s2_primary_fail");
  }},
  {{
    verifiedSemanticEquivalent: true,
    runJsFallback: async (fbScope) => {{
      fbScope.allocate({{ name: "s2_fb_before" }}, () => {{ s2FbBeforeDisposed = true; }});
      await new Promise((r) => {{ releaseS2Fb = r; }});
      s2FbAfterHandle = fbScope.allocate({{ name: "s2_fb_after" }}, () => {{ s2FbAfterDisposed = true; }});
      s2FbAfterCb = fbScope.registerCallback(() => "s2_fb_after_cb");
      return "s2_fb_stale";
    }},
  }}
);
// Wait a microtask so primary fails and fallback suspends on releaseS2Fb
await new Promise((r) => setTimeout(r, 0));
b2.bumpRevision();
const hS2Rev2 = b2.handles.allocate({{ name: "s2_rev2" }}, () => {{ s2Rev2Disposed = true; }});
const cbS2Rev2 = b2.handles.registerCallback(() => "s2_rev2_cb");
releaseS2Fb();
const s2Res = await pS2;
let s2FbAfterHandleErr = null;
try {{ b2.handles.resolve(s2FbAfterHandle); }} catch (e) {{ s2FbAfterHandleErr = e.trapCode; }}
let s2FbAfterCbErr = null;
try {{ b2.handles.invokeCallback(s2FbAfterCb); }} catch (e) {{ s2FbAfterCbErr = e.trapCode; }}

// Scenario 3: Revision bumped synchronously inside loader -> new revision resources must NOT be disposed.
const b3 = new RevisionFencedBridge({{ instanceId: 23, abiVersion: 1 }});
const b3Rev1 = b3.currentRevision;
let s3OldSyncDisposed = false;
let s3OldExplicitDisposed = false;
let s3NewSyncDisposed = false;
let hS3NewSync;
let cbS3NewSync;
const s3Res = await b3.runSuspendableCall(b3Rev1, null, async (scope) => {{
  b3.handles.allocate({{ name: "s3_old_sync" }}, () => {{ s3OldSyncDisposed = true; }});
  b3.bumpRevision();
  hS3NewSync = b3.handles.allocate({{ name: "s3_new_sync" }}, () => {{ s3NewSyncDisposed = true; }});
  cbS3NewSync = b3.handles.registerCallback(() => "s3_new_sync_cb");
  scope.allocate({{ name: "s3_old_explicit" }}, () => {{ s3OldExplicitDisposed = true; }});
  return "s3_stale";
}});

// Scenario 4: Same-revision concurrent calls A & B: B commits first, then A fails -> A MUST NOT leak.
const b4 = new RevisionFencedBridge({{ instanceId: 24, abiVersion: 1 }});
const b4Rev = b4.currentRevision;
let rejectS4A;
let resolveS4B;
let s4ADisposed = false;
let s4BDisposed = false;
let hS4A, cbS4A, hS4B, cbS4B;
const pS4A = b4.runSuspendableCall(b4Rev, null, async (scope) => {{
  hS4A = scope.allocate({{ name: "s4_A" }}, () => {{ s4ADisposed = true; }});
  cbS4A = scope.registerCallback(() => "s4_A_cb");
  await new Promise((_, rej) => {{ rejectS4A = rej; }});
  return "A_never";
}});
const pS4B = b4.runSuspendableCall(b4Rev, null, async (scope) => {{
  hS4B = scope.allocate({{ name: "s4_B" }}, () => {{ s4BDisposed = true; }});
  cbS4B = scope.registerCallback(() => "s4_B_cb");
  await new Promise((r) => {{ resolveS4B = r; }});
  return "B_ok";
}});
resolveS4B();
const s4BRes = await pS4B;
rejectS4A(new Error("s4_A_failed"));
let s4AErrMsg = null;
try {{ await pS4A; }} catch (e) {{ s4AErrMsg = e.message; }}
let s4AHandleErr = null;
try {{ b4.handles.resolve(hS4A); }} catch (e) {{ s4AHandleErr = e.trapCode; }}
let s4ACbErr = null;
try {{ b4.handles.invokeCallback(cbS4A); }} catch (e) {{ s4ACbErr = e.trapCode; }}

// Scenario 5: Same-revision concurrent calls A & B: B rolls back first, then A succeeds -> A handles/callbacks MUST stay valid.
const b5 = new RevisionFencedBridge({{ instanceId: 25, abiVersion: 1 }});
const b5Rev = b5.currentRevision;
let resolveS5A;
let rejectS5B;
let s5ADisposed = false;
let s5BDisposed = false;
let hS5A, cbS5A, hS5B, cbS5B;
const pS5A = b5.runSuspendableCall(b5Rev, null, async (scope) => {{
  hS5A = scope.allocate({{ name: "s5_A" }}, () => {{ s5ADisposed = true; }});
  cbS5A = scope.registerCallback((x) => `s5_A:${{x}}`);
  await new Promise((r) => {{ resolveS5A = r; }});
  return "A_ok";
}});
const pS5B = b5.runSuspendableCall(b5Rev, null, async (scope) => {{
  hS5B = scope.allocate({{ name: "s5_B" }}, () => {{ s5BDisposed = true; }});
  cbS5B = scope.registerCallback(() => "s5_B_cb");
  await new Promise((_, rej) => {{ rejectS5B = rej; }});
  return "B_never";
}});
rejectS5B(new Error("s5_B_failed"));
let s5BErrMsg = null;
try {{ await pS5B; }} catch (e) {{ s5BErrMsg = e.message; }}
resolveS5A();
const s5ARes = await pS5A;
let s5BHandleErr = null;
try {{ b5.handles.resolve(hS5B); }} catch (e) {{ s5BHandleErr = e.trapCode; }}
let s5BCbErr = null;
try {{ b5.handles.invokeCallback(cbS5B); }} catch (e) {{ s5BCbErr = e.trapCode; }}

process.stdout.write(JSON.stringify({{
  s1: {{
    res: s1Res,
    afterDisposed: s1AfterDisposed,
    afterHandleErr: s1AfterHandleErr,
    afterCbErr: s1AfterCbErr,
    rev2Disposed: s1Rev2Disposed,
    rev2Handle: b1.handles.resolve(hS1Rev2),
    rev2Cb: b1.handles.invokeCallback(cbS1Rev2),
  }},
  s2: {{
    res: s2Res,
    primaryDisposed: s2PrimaryDisposed,
    fbBeforeDisposed: s2FbBeforeDisposed,
    fbAfterDisposed: s2FbAfterDisposed,
    fbAfterHandleErr: s2FbAfterHandleErr,
    fbAfterCbErr: s2FbAfterCbErr,
    rev2Disposed: s2Rev2Disposed,
    rev2Handle: b2.handles.resolve(hS2Rev2),
    rev2Cb: b2.handles.invokeCallback(cbS2Rev2),
  }},
  s3: {{
    res: s3Res,
    oldSyncDisposed: s3OldSyncDisposed,
    oldExplicitDisposed: s3OldExplicitDisposed,
    newSyncDisposed: s3NewSyncDisposed,
    newSyncHandle: b3.handles.resolve(hS3NewSync),
    newSyncCb: b3.handles.invokeCallback(cbS3NewSync),
  }},
  s4: {{
    bRes: s4BRes,
    aErrMsg: s4AErrMsg,
    aDisposed: s4ADisposed,
    aHandleErr: s4AHandleErr,
    aCbErr: s4ACbErr,
    bDisposed: s4BDisposed,
    bHandle: b4.handles.resolve(hS4B),
    bCb: b4.handles.invokeCallback(cbS4B),
  }},
  s5: {{
    bErrMsg: s5BErrMsg,
    aRes: s5ARes,
    bDisposed: s5BDisposed,
    bHandleErr: s5BHandleErr,
    bCbErr: s5BCbErr,
    aDisposed: s5ADisposed,
    aHandle: b5.handles.resolve(hS5A),
    aCb: b5.handles.invokeCallback(cbS5A, "alive"),
  }},
}}));
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", js], check=True, capture_output=True, text=True)
        out = json.loads(proc.stdout)

        s1 = out["s1"]
        self.assertEqual(s1["res"], {"$tag": "Err", "err": "stale_revision_suppressed"})
        self.assertTrue(s1["afterDisposed"])
        self.assertEqual(s1["afterHandleErr"], "stale_or_disposed_handle")
        self.assertEqual(s1["afterCbErr"], "deregistered_callback")
        self.assertFalse(s1["rev2Disposed"])
        self.assertEqual(s1["rev2Handle"], {"name": "s1_rev2"})
        self.assertEqual(s1["rev2Cb"], "s1_rev2_cb")

        s2 = out["s2"]
        self.assertEqual(s2["res"], {"$tag": "Err", "err": "stale_revision_suppressed"})
        self.assertTrue(s2["primaryDisposed"])
        self.assertTrue(s2["fbBeforeDisposed"])
        self.assertTrue(s2["fbAfterDisposed"])
        self.assertEqual(s2["fbAfterHandleErr"], "stale_or_disposed_handle")
        self.assertEqual(s2["fbAfterCbErr"], "deregistered_callback")
        self.assertFalse(s2["rev2Disposed"])
        self.assertEqual(s2["rev2Handle"], {"name": "s2_rev2"})
        self.assertEqual(s2["rev2Cb"], "s2_rev2_cb")

        s3 = out["s3"]
        self.assertEqual(s3["res"], {"$tag": "Err", "err": "stale_revision_suppressed"})
        self.assertTrue(s3["oldSyncDisposed"])
        self.assertTrue(s3["oldExplicitDisposed"])
        self.assertFalse(s3["newSyncDisposed"])
        self.assertEqual(s3["newSyncHandle"], {"name": "s3_new_sync"})
        self.assertEqual(s3["newSyncCb"], "s3_new_sync_cb")

        s4 = out["s4"]
        self.assertEqual(s4["bRes"], {"$tag": "Ok", "val": "B_ok"})
        self.assertEqual(s4["aErrMsg"], "s4_A_failed")
        self.assertTrue(s4["aDisposed"])
        self.assertEqual(s4["aHandleErr"], "stale_or_disposed_handle")
        self.assertEqual(s4["aCbErr"], "deregistered_callback")
        self.assertFalse(s4["bDisposed"])
        self.assertEqual(s4["bHandle"], {"name": "s4_B"})
        self.assertEqual(s4["bCb"], "s4_B_cb")

        s5 = out["s5"]
        self.assertEqual(s5["bErrMsg"], "s5_B_failed")
        self.assertEqual(s5["aRes"], {"$tag": "Ok", "val": "A_ok"})
        self.assertTrue(s5["bDisposed"])
        self.assertEqual(s5["bHandleErr"], "stale_or_disposed_handle")
        self.assertEqual(s5["bCbErr"], "deregistered_callback")
        self.assertFalse(s5["aDisposed"])
        self.assertEqual(s5["aHandle"], {"name": "s5_A"})
        self.assertEqual(s5["aCb"], "s5_A:alive")

    def test_kov_1701_cleanup_error_on_frozen_primary_and_cancel_paths_single_dispose(self) -> None:
        bridge_url = json.dumps((ROOT / "runtime/wasm/loader/kova-wasm-abi-bridge.mjs").as_uri())
        js = f"""
import {{ RevisionFencedBridge }} from {bridge_url};

// Scenario 6a: Frozen primary error + throwing disposer -> never mutates frozen error, preserves both via AggregateError, disposes once.
const b6 = new RevisionFencedBridge({{ instanceId: 31, abiVersion: 1 }});
const frozenPrimary = Object.freeze(new Error("frozen_primary_boom"));
const cleanupBoom = new Error("cleanup_disposer_boom");
let s6DisposeCalls = 0;
let s6Caught = null;
try {{
  await b6.runSuspendableCall(b6.currentRevision, null, async (scope) => {{
    scope.allocate({{ name: "s6_res" }}, () => {{
      s6DisposeCalls += 1;
      throw cleanupBoom;
    }});
    throw frozenPrimary;
  }});
}} catch (e) {{
  s6Caught = e;
}}

// Scenario 6b: Frozen error on fallback path + throwing fallback disposer
const b6fb = new RevisionFencedBridge({{ instanceId: 32, abiVersion: 1 }});
const frozenFbPrimary = Object.freeze(new Error("frozen_fb_boom"));
const fbCleanupBoom = new Error("fb_cleanup_boom");
let s6FbDisposeCalls = 0;
let s6FbCaught = null;
try {{
  await b6fb.runSuspendableCall(
    b6fb.currentRevision,
    null,
    async () => {{ throw new Error("primary_triggers_fb"); }},
    {{
      verifiedSemanticEquivalent: true,
      runJsFallback: async (fbScope) => {{
        fbScope.allocate({{ name: "s6_fb_res" }}, () => {{
          s6FbDisposeCalls += 1;
          throw fbCleanupBoom;
        }});
        throw frozenFbPrimary;
      }},
    }}
  );
}} catch (e) {{
  s6FbCaught = e;
}}

// Scenario 7a: Cancelled during load (resolved path) + throwing disposer -> cleanup error NOT swallowed, disposed strictly once.
const b7a = new RevisionFencedBridge({{ instanceId: 33, abiVersion: 1 }});
const ac7a = new AbortController();
let s7aDisposeCalls = 0;
let s7aCaught = null;
let s7aReturned = null;
try {{
  s7aReturned = await b7a.runSuspendableCall(b7a.currentRevision, ac7a.signal, async (scope) => {{
    scope.allocate({{ name: "s7a_res" }}, () => {{
      s7aDisposeCalls += 1;
      throw new Error("cancel_resolve_cleanup_err");
    }});
    ac7a.abort();
    return "resolved_after_abort";
  }});
}} catch (e) {{
  s7aCaught = e.message;
}}

// Scenario 7b: Cancelled during load (rejected path) + throwing disposer -> cleanup error NOT swallowed, disposed strictly once.
const b7b = new RevisionFencedBridge({{ instanceId: 34, abiVersion: 1 }});
const ac7b = new AbortController();
let s7bDisposeCalls = 0;
let s7bCaught = null;
let s7bReturned = null;
try {{
  s7bReturned = await b7b.runSuspendableCall(b7b.currentRevision, ac7b.signal, async (scope) => {{
    scope.allocate({{ name: "s7b_res" }}, () => {{
      s7bDisposeCalls += 1;
      throw new Error("cancel_reject_cleanup_err");
    }});
    ac7b.abort();
    throw new Error("AbortError");
  }});
}} catch (e) {{
  s7bCaught = e.message;
}}

// Scenario 7c: Fallback cancelled during load (resolved path) + throwing disposer -> cleanup error NOT swallowed, disposed strictly once.
const b7c = new RevisionFencedBridge({{ instanceId: 35, abiVersion: 1 }});
const ac7c = new AbortController();
let s7cFbDisposeCalls = 0;
let s7cCaught = null;
let s7cReturned = null;
try {{
  s7cReturned = await b7c.runSuspendableCall(
    b7c.currentRevision,
    ac7c.signal,
    async () => {{ throw new Error("primary_fail_for_fb_cancel"); }},
    {{
      verifiedSemanticEquivalent: true,
      runJsFallback: async (fbScope) => {{
        fbScope.allocate({{ name: "s7c_fb_res" }}, () => {{
          s7cFbDisposeCalls += 1;
          throw new Error("fb_cancel_cleanup_err");
        }});
        ac7c.abort();
        return "fb_resolved_after_abort";
      }},
    }}
  );
}} catch (e) {{
  s7cCaught = e.message;
}}

// Scenario 7d: Stale revision after resolve + throwing disposer -> cleanup error NOT swallowed, fallback NOT triggered, disposed strictly once.
const b7d = new RevisionFencedBridge({{ instanceId: 36, abiVersion: 1 }});
const b7dRev1 = b7d.currentRevision;
let s7dDisposeCalls = 0;
let s7dFallbackRan = false;
let s7dCaught = null;
try {{
  await b7d.runSuspendableCall(
    b7dRev1,
    null,
    async (scope) => {{
      scope.allocate({{ name: "s7d_res" }}, () => {{
        s7dDisposeCalls += 1;
        throw new Error("stale_cleanup_err");
      }});
      b7d.bumpRevision();
      return "stale_resolved";
    }},
    {{
      verifiedSemanticEquivalent: true,
      runJsFallback: async () => {{
        s7dFallbackRan = true;
        return "should_not_run";
      }},
    }}
  );
}} catch (e) {{
  s7dCaught = e.message;
}}

process.stdout.write(JSON.stringify({{
  s6a: {{
    disposeCalls: s6DisposeCalls,
    isAggregate: s6Caught instanceof AggregateError,
    primaryPreserved: s6Caught?.primaryError === frozenPrimary && s6Caught?.errors?.[0] === frozenPrimary && s6Caught?.cause === frozenPrimary,
    cleanupPreserved: s6Caught?.cleanupError === cleanupBoom && s6Caught?.errors?.[1] === cleanupBoom,
    frozenUntouched: Object.isFrozen(frozenPrimary) && !("cleanupError" in frozenPrimary),
  }},
  s6b: {{
    disposeCalls: s6FbDisposeCalls,
    isAggregate: s6FbCaught instanceof AggregateError,
    primaryPreserved: s6FbCaught?.primaryError === frozenFbPrimary && s6FbCaught?.errors?.[0] === frozenFbPrimary,
    cleanupPreserved: s6FbCaught?.cleanupError === fbCleanupBoom && s6FbCaught?.errors?.[1] === fbCleanupBoom,
    frozenUntouched: Object.isFrozen(frozenFbPrimary) && !("cleanupError" in frozenFbPrimary),
  }},
  s7a: {{ disposeCalls: s7aDisposeCalls, caught: s7aCaught, returned: s7aReturned }},
  s7b: {{ disposeCalls: s7bDisposeCalls, caught: s7bCaught, returned: s7bReturned }},
  s7c: {{ disposeCalls: s7cFbDisposeCalls, caught: s7cCaught, returned: s7cReturned }},
  s7d: {{ disposeCalls: s7dDisposeCalls, caught: s7dCaught, fallbackRan: s7dFallbackRan }},
}}));
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", js], check=True, capture_output=True, text=True)
        out = json.loads(proc.stdout)

        s6a = out["s6a"]
        self.assertEqual(s6a["disposeCalls"], 1)
        self.assertTrue(s6a["isAggregate"])
        self.assertTrue(s6a["primaryPreserved"])
        self.assertTrue(s6a["cleanupPreserved"])
        self.assertTrue(s6a["frozenUntouched"])

        s6b = out["s6b"]
        self.assertEqual(s6b["disposeCalls"], 1)
        self.assertTrue(s6b["isAggregate"])
        self.assertTrue(s6b["primaryPreserved"])
        self.assertTrue(s6b["cleanupPreserved"])
        self.assertTrue(s6b["frozenUntouched"])

        self.assertEqual(out["s7a"], {"disposeCalls": 1, "caught": "cancel_resolve_cleanup_err", "returned": None})
        self.assertEqual(out["s7b"], {"disposeCalls": 1, "caught": "cancel_reject_cleanup_err", "returned": None})
        self.assertEqual(out["s7c"], {"disposeCalls": 1, "caught": "fb_cancel_cleanup_err", "returned": None})
        self.assertEqual(out["s7d"], {"disposeCalls": 1, "caught": "stale_cleanup_err", "fallbackRan": False})

if __name__ == "__main__":
    unittest.main()
