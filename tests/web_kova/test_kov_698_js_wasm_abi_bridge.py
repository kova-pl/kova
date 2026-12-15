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


if __name__ == "__main__":
    unittest.main()
