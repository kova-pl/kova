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

    def test_oom_transfer_preserves_guest_memory_and_source_buffer(self) -> None:
        bridge_url = json.dumps((ROOT / "runtime/wasm/loader/kova-wasm-abi-bridge.mjs").as_uri())
        js = f"""
import {{ transferUint8ArrayToWasm }} from {bridge_url};

const mem = new WebAssembly.Memory({{ initial: 1, maximum: 2 }});
const initialPrefix = [0xaa, 0xbb, 0xcc, 0xdd, 0xee, 0xff];
new Uint8Array(mem.buffer, 0, initialPrefix.length).set(initialPrefix);

const src = new Uint8Array([11, 22, 33, 44]);
const badAllocators = [
  () => 0,
  () => -1,
  () => Number.NaN,
  () => null,
  () => undefined,
  () => mem.buffer.byteLength,
  () => mem.buffer.byteLength - 2,
];

const trapCodes = [];
for (const allocFn of badAllocators) {{
  try {{
    transferUint8ArrayToWasm(src, mem, allocFn);
    trapCodes.push("UNEXPECTED_SUCCESS");
  }} catch (e) {{
    trapCodes.push(e.trapCode ?? String(e));
  }}
}}

const guestPrefixAfter = Array.from(new Uint8Array(mem.buffer, 0, initialPrefix.length));
const srcAfterFailures = Array.from(src);

// Subsequent valid transfer (with memory.grow) still succeeds and detaches once
const okXfer = transferUint8ArrayToWasm(src, mem, () => {{
  mem.grow(1);
  return 65536;
}});
const guestCopied = Array.from(new Uint8Array(mem.buffer, okXfer.ptr, okXfer.len));

process.stdout.write(JSON.stringify({{
  trapCodes,
  guestPrefixAfter,
  srcAfterFailures,
  okDetached: okXfer.sourceDetached,
  guestCopied,
}}));
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", js], check=True, capture_output=True, text=True)
        res = json.loads(proc.stdout)
        self.assertEqual(res["trapCodes"], ["wasm_allocation_failed"] * 7)
        self.assertEqual(res["guestPrefixAfter"], [0xAA, 0xBB, 0xCC, 0xDD, 0xEE, 0xFF])
        self.assertEqual(res["srcAfterFailures"], [11, 22, 33, 44])
        self.assertTrue(res["okDetached"])
        self.assertEqual(res["guestCopied"], [11, 22, 33, 44])

    def test_throwing_disposer_releases_retired_revision(self) -> None:
        bridge_url = json.dumps((ROOT / "runtime/wasm/loader/kova-wasm-abi-bridge.mjs").as_uri())
        js = f"""
import assert from "node:assert/strict";
import {{ RevisionFencedBridge }} from {bridge_url};
const bridge = new RevisionFencedBridge();
const released = [];
bridge.handles.insertOwned("old", () => released.push("old"));
const pending = bridge.runSuspendableCall(bridge.currentRevision, null, async handles => {{
  handles.insertOwned("call", () => {{ throw new Error("dispose failed"); }});
  bridge.bumpRevision();
  throw new Error("kernel failed");
}});
await assert.rejects(pending, /dispose failed/);
assert.deepEqual(released, ["old"]);
"""
        subprocess.run(["node", "--input-type=module", "-e", js], check=True)

    def test_revision_and_concurrent_call_ownership_isolation(self) -> None:
        bridge_url = json.dumps((ROOT / "runtime/wasm/loader/kova-wasm-abi-bridge.mjs").as_uri())
        js = f"""
import {{ RevisionFencedBridge, GenerationHandleTable }} from {bridge_url};

const deferred = () => {{
  let resolve, reject;
  const promise = new Promise((res, rej) => {{ resolve = res; reject = rej; }});
  return {{ promise, resolve, reject }};
}};

const disposed = [];
const bridge = new RevisionFencedBridge({{ instanceId: 9, abiVersion: 1 }});

// 1) Old revision cancel and exception after bumpRevision must not touch new revision handles/callbacks
const rev1 = bridge.currentRevision;
const hOldRev = bridge.handles.insertOwned({{ tag: "rev1_res" }}, () => disposed.push("free:rev1_res"));
const acOldCancel = new AbortController();
const dOldCancel = deferred();
const dOldThrow = deferred();

const pOldCancel = bridge.runSuspendableCall(rev1, acOldCancel.signal, async (callHandles) => {{
  callHandles.insertOwned({{ tag: "old_cancel_call" }}, () => disposed.push("free:old_cancel_call"));
  return await dOldCancel.promise;
}});
const pOldThrow = bridge.runSuspendableCall(rev1, null, async (callHandles) => {{
  callHandles.insertOwned({{ tag: "old_throw_call" }}, () => disposed.push("free:old_throw_call"));
  return await dOldThrow.promise;
}});

const rev2 = bridge.bumpRevision();
const hNewRev = bridge.handles.insertOwned({{ tag: "rev2_res" }}, () => disposed.push("free:rev2_res"));
const cbNewRev = bridge.handles.registerCallback((n) => n * 3);
bridge.handles.commitRevision(rev2);

// Old handle must not resolve in new revision table even though both have instanceId=9 and slot=1
let crossRevResolveErr = null;
try {{
  bridge.handles.resolve(hOldRev);
}} catch (e) {{
  crossRevResolveErr = e.trapCode;
}}

acOldCancel.abort();
dOldCancel.resolve("ignored");
const oldCancelRes = await pOldCancel;

dOldThrow.reject(new Error("old_rev_boom"));
let oldThrowMsg = null;
try {{
  await pOldThrow;
}} catch (e) {{
  oldThrowMsg = e.message;
}}

const newResStillAlive = bridge.handles.resolve(hNewRev).tag;
const newCbStillAlive = bridge.handles.invokeCallback(cbNewRev, 7);

// 2) Same-revision concurrent calls: failing call must not destroy sibling active call or rev2 handles
const dSiblingFail = deferred();
const dSiblingOk = deferred();
let siblingHandleInCall = null;

const pSiblingFail = bridge.runSuspendableCall(rev2, null, async (callHandles) => {{
  callHandles.insertOwned({{ tag: "sibling_fail_res" }}, () => disposed.push("free:sibling_fail_res"));
  await dSiblingFail.promise;
  throw new Error("sibling_boom");
}});

const pSiblingOk = bridge.runSuspendableCall(rev2, null, async (callHandles) => {{
  siblingHandleInCall = callHandles.insertOwned({{ tag: "sibling_ok_res" }}, () => disposed.push("free:sibling_ok_res"));
  await dSiblingOk.promise;
  return callHandles.resolve(siblingHandleInCall).tag;
}});

dSiblingFail.resolve();
let siblingFailErr = null;
try {{
  await pSiblingFail;
}} catch (e) {{
  siblingFailErr = e.message;
}}

// rev2 handle & callback must survive sibling failure
const rev2AliveMidFlight = bridge.handles.resolve(hNewRev).tag;
const rev2CbMidFlight = bridge.handles.invokeCallback(cbNewRev, 10);

dSiblingOk.resolve();
const siblingOkRes = await pSiblingOk;

// Another failing call on rev2 after a call already succeeded must also leave rev2 handles intact
let postSuccessFailErr = null;
try {{
  await bridge.runSuspendableCall(rev2, null, async (callHandles) => {{
    callHandles.insertOwned({{ tag: "post_success_fail" }}, () => disposed.push("free:post_success_fail"));
    throw new Error("post_success_boom");
  }});
}} catch (e) {{
  postSuccessFailErr = e.message;
}}
const rev2AliveAfterPostFail = bridge.handles.resolve(hNewRev).tag;

// Unverified fallback still rejected with exact trap code without touching rev2 handles
let unverifiedFallbackErr = null;
try {{
  await bridge.runSuspendableCall(
    rev2,
    null,
    async () => {{ throw new Error("trigger_fb"); }},
    {{ verifiedSemanticEquivalent: false, runJsFallback: async () => "nope" }}
  );
}} catch (e) {{
  unverifiedFallbackErr = e.trapCode;
}}

// Bumping to rev3 now cleans up rev2's handles and retained call resources exactly once
bridge.bumpRevision();

// Distinct standalone tables with same instanceId must not emit mutually resolvable triples
const tA = new GenerationHandleTable(42);
const tB = new GenerationHandleTable(42);
const hA = tA.insertOwned("alpha");
const hB = tB.insertOwned("beta");
let crossTableErr = null;
try {{
  tB.resolve(hA);
}} catch (e) {{
  crossTableErr = e.trapCode;
}}

process.stdout.write(JSON.stringify({{
  crossRevResolveErr,
  oldCancelRes,
  oldThrowMsg,
  newResStillAlive,
  newCbStillAlive,
  siblingFailErr,
  rev2AliveMidFlight,
  rev2CbMidFlight,
  siblingOkRes,
  postSuccessFailErr,
  rev2AliveAfterPostFail,
  unverifiedFallbackErr,
  disposed,
  sameHandleIdentity:
    hA.instanceId === hB.instanceId &&
    hA.tableId === hB.tableId &&
    hA.slot === hB.slot &&
    hA.generation === hB.generation,
  crossTableErr,
}}));
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", js], check=True, capture_output=True, text=True)
        res = json.loads(proc.stdout)
        self.assertEqual(res["crossRevResolveErr"], "stale_or_disposed_handle")
        self.assertEqual(res["oldCancelRes"], {"$tag": "Err", "err": "cancelled_during_load"})
        self.assertEqual(res["oldThrowMsg"], "old_rev_boom")
        self.assertEqual(res["newResStillAlive"], "rev2_res")
        self.assertEqual(res["newCbStillAlive"], 21)
        self.assertEqual(res["siblingFailErr"], "sibling_boom")
        self.assertEqual(res["rev2AliveMidFlight"], "rev2_res")
        self.assertEqual(res["rev2CbMidFlight"], 30)
        self.assertEqual(res["siblingOkRes"], {"$tag": "Ok", "val": "sibling_ok_res"})
        self.assertEqual(res["postSuccessFailErr"], "post_success_boom")
        self.assertEqual(res["rev2AliveAfterPostFail"], "rev2_res")
        self.assertEqual(res["unverifiedFallbackErr"], "unverified_js_fallback_forbidden")
        self.assertFalse(res["sameHandleIdentity"])
        self.assertEqual(res["crossTableErr"], "stale_or_disposed_handle")
        # Each disposer must execute exactly once
        self.assertEqual(len(res["disposed"]), len(set(res["disposed"])))
        self.assertEqual(
            set(res["disposed"]),
            {
                "free:old_cancel_call",
                "free:old_throw_call",
                "free:rev1_res",
                "free:sibling_fail_res",
                "free:post_success_fail",
                "free:sibling_ok_res",
                "free:rev2_res",
            },
        )

    def test_handle_table_100k_churn_bounded_size_and_stale_rejection(self) -> None:
        bridge_url = json.dumps((ROOT / "runtime/wasm/loader/kova-wasm-abi-bridge.mjs").as_uri())
        js = f"""
import {{ GenerationHandleTable }} from {bridge_url};

const table = new GenerationHandleTable(11);
let disposeCount = 0;
const liveHandles = [
  table.insertOwned("keep_0", () => disposeCount++),
  table.insertOwned("keep_1", () => disposeCount++),
];

const sampledOld = [];
for (let i = 0; i < 100000; i++) {{
  const h = table.insertOwned(i, () => disposeCount++);
  if (i === 0 || i === 49999 || i === 99999) sampledOld.push(h);
  table.dispose(h);
}}

const sizeAfterChurn = table.slots.size;
const freshAfterChurn = table.insertOwned("fresh", () => disposeCount++);
const sizeWithFresh = table.slots.size;

const staleResolveErrors = sampledOld.map((h) => {{
  try {{
    table.resolve(h);
    return "UNEXPECTED_OK";
  }} catch (e) {{
    return e.trapCode;
  }}
}});

const staleDisposeErrors = sampledOld.map((h) => {{
  try {{
    table.dispose(h);
    return "UNEXPECTED_OK";
  }} catch (e) {{
    return e.trapCode;
  }}
}});

const liveValues = [
  table.resolve(liveHandles[0]),
  table.resolve(liveHandles[1]),
  table.resolve(freshAfterChurn),
];

table.disposeAll();
const sizeAfterDisposeAll = table.slots.size;

process.stdout.write(JSON.stringify({{
  disposeCount,
  sizeAfterChurn,
  sizeWithFresh,
  staleResolveErrors,
  staleDisposeErrors,
  liveValues,
  sizeAfterDisposeAll,
}}));
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", js], check=True, capture_output=True, text=True)
        res = json.loads(proc.stdout)
        self.assertEqual(res["sizeAfterChurn"], 2)
        self.assertEqual(res["sizeWithFresh"], 3)
        self.assertEqual(res["staleResolveErrors"], ["stale_or_disposed_handle"] * 3)
        self.assertEqual(res["staleDisposeErrors"], ["stale_or_disposed_handle"] * 3)
        self.assertEqual(res["liveValues"], ["keep_0", "keep_1", "fresh"])
        self.assertEqual(res["sizeAfterDisposeAll"], 0)
        self.assertEqual(res["disposeCount"], 100003)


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

    def test_kov_393_r1_p1_table_scope_and_pre_abort_guards(self) -> None:
        bridge_url = json.dumps((ROOT / "runtime/wasm/loader/kova-wasm-abi-bridge.mjs").as_uri())
        js = f"""
import {{ GenerationHandleTable, RevisionFencedBridge }} from {bridge_url};

// Handles from different tables with the same instanceId must have distinct identity.
const tableA = new GenerationHandleTable(77);
const tableB = new GenerationHandleTable(77);
const handleA = tableA.allocate("table-a");
const handleB = tableB.allocate("table-b");
let crossTableError = null;
try {{ tableB.resolve(handleA); }} catch (e) {{ crossTableError = e.trapCode; }}

// A rolled-back scope must reject every operation that could access its table.
const bridge = new RevisionFencedBridge({{ instanceId: 78, abiVersion: 1 }});
const rolledScope = bridge.createCallScope();
const rolledHandle = rolledScope.allocate("rolled");
const rolledCallback = rolledScope.registerCallback(() => "rolled-callback");
rolledScope.rollback();
const rolledErrors = {{}};
for (const [name, action] of [
  ["resolve", () => rolledScope.resolve(rolledHandle)],
  ["dispose", () => rolledScope.dispose(rolledHandle)],
  ["invokeCallback", () => rolledScope.invokeCallback(rolledCallback)],
]) {{
  try {{ action(); }} catch (e) {{ rolledErrors[name] = e.trapCode; }}
}}

// A pre-aborted call must leave existing unscoped resources untouched.
const retainedHandle = bridge.handles.allocate("retained");
const retainedCallback = bridge.handles.registerCallback(() => "retained-callback");
const abortController = new AbortController();
abortController.abort();
const preAbortResult = await bridge.runSuspendableCall(
  bridge.currentRevision,
  abortController.signal,
  async () => {{ throw new Error("must not run"); }}
);

process.stdout.write(JSON.stringify({{
  tableIdsDistinct: handleA.tableId !== handleB.tableId,
  crossTableError,
  rolledErrors,
  preAbortResult,
  retainedHandle: bridge.handles.resolve(retainedHandle),
  retainedCallback: bridge.handles.invokeCallback(retainedCallback),
}}));
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", js], check=True, capture_output=True, text=True)
        out = json.loads(proc.stdout)
        self.assertTrue(out["tableIdsDistinct"])
        self.assertEqual(out["crossTableError"], "stale_or_disposed_handle")
        self.assertEqual(out["rolledErrors"], {
            "resolve": "disposed_call_scope",
            "dispose": "disposed_call_scope",
            "invokeCallback": "disposed_call_scope",
        })
        self.assertEqual(out["preAbortResult"], {"$tag": "Err", "err": "cancelled_before_start"})
        self.assertEqual(out["retainedHandle"], "retained")
        self.assertEqual(out["retainedCallback"], "retained-callback")

    def test_deferred_revision_disposal_after_inflight_scopes_exit(self) -> None:
        bridge_url = json.dumps((ROOT / "runtime/wasm/loader/kova-wasm-abi-bridge.mjs").as_uri())
        js = f"""
import assert from "node:assert/strict";
import {{ RevisionFencedBridge }} from {bridge_url};

// (a) rev 1 committed handle/callback + concurrent in-flight scope -> bumpRevision -> rollback flushes rev 1
{{
  const disposed = [];
  const bridge = new RevisionFencedBridge({{ instanceId: 101, abiVersion: 1 }});
  const s1 = bridge.createCallScope();
  s1.insertOwned("committed_h1", () => disposed.push("h1"));
  const cb1 = s1.registerCallback(() => "cb1");
  s1.commit();

  const s2 = bridge.createCallScope();
  s2.insertOwned("inflight_h2", () => disposed.push("h2"));

  bridge.bumpRevision();
  assert.deepEqual(disposed, [], "rev 1 must not dispose while s2 is still active");
  assert.equal(bridge.handles.slots.size, 2);
  assert.equal(bridge.handles.callbacks.size, 1);

  s2.rollback();
  assert.deepEqual(disposed, ["h2", "h1"]);
  assert.equal(bridge.handles.slots.size, 0);
  assert.equal(bridge.handles.callbacks.size, 0);
  assert.throws(() => bridge.handles.invokeCallback(cb1), /deregistered_callback/);
}}

// (b) multi-revision consecutive bumps (1 -> 2 -> 3) with two in-flight scopes on rev 1:
// rev 1 frees only when its last scope exits, without touching rev 2/3 resources.
{{
  const disposed = [];
  const bridge = new RevisionFencedBridge({{ instanceId: 102, abiVersion: 1 }});
  const s1Commit = bridge.createCallScope();
  s1Commit.insertOwned("r1_committed", () => disposed.push("r1_committed"));
  s1Commit.registerCallback(() => "r1_cb");
  s1Commit.commit();

  const s1a = bridge.createCallScope();
  s1a.insertOwned("r1_a", () => disposed.push("r1_a"));
  const s1b = bridge.createCallScope();
  s1b.insertOwned("r1_b", () => disposed.push("r1_b"));

  bridge.bumpRevision(); // -> rev 2
  const s2 = bridge.createCallScope();
  s2.insertOwned("r2_committed", () => disposed.push("r2_committed"));
  s2.commit();

  bridge.bumpRevision(); // -> rev 3 (rev 2 has no active scopes, so rev 2 disposes immediately)
  assert.deepEqual(disposed, ["r2_committed"]);
  const h3 = bridge.handles.insertOwned("r3_live", () => disposed.push("r3_live"));
  const cb3 = bridge.handles.registerCallback(() => "r3_cb");

  s1a.rollback();
  assert.deepEqual(disposed, ["r2_committed", "r1_a"], "rev 1 committed must wait for s1b");
  assert.equal(bridge.handles.resolve(h3), "r3_live");

  s1b.rollback();
  assert.deepEqual(disposed, ["r2_committed", "r1_a", "r1_b", "r1_committed"]);
  assert.equal(bridge.handles.resolve(h3), "r3_live");
  assert.equal(bridge.handles.invokeCallback(cb3), "r3_cb");
  assert.equal(bridge.handles.slots.size, 1);
  assert.equal(bridge.handles.callbacks.size, 1);
}}

// (c) throwing disposer in rollback still flushes pending rev 1 and preserves both errors
{{
  const disposed = [];
  const bridge = new RevisionFencedBridge({{ instanceId: 103, abiVersion: 1 }});
  const s1 = bridge.createCallScope();
  s1.insertOwned("r1_ok", () => disposed.push("r1_ok"));
  s1.insertOwned("r1_throw", () => {{
    disposed.push("r1_throw");
    throw new Error("flush_rev1_failed");
  }});
  s1.commit();

  const s2 = bridge.createCallScope();
  s2.insertOwned("s2_throw", () => {{
    disposed.push("s2_throw");
    throw new Error("scope_rollback_failed");
  }});

  bridge.bumpRevision();
  let caught = null;
  try {{
    s2.rollback();
  }} catch (err) {{
    caught = err;
  }}
  assert.ok(caught instanceof AggregateError, "must combine scope rollback error and revision flush error");
  assert.match(caught.message, /scope_rollback_failed/);
  assert.match(caught.message, /flush_rev1_failed/);
  assert.deepEqual(disposed, ["s2_throw", "r1_throw", "r1_ok"]);
  assert.equal(bridge.handles.slots.size, 0);
}}
"""
        subprocess.run(["node", "--input-type=module", "-e", js], check=True)

if __name__ == "__main__":
    unittest.main()
