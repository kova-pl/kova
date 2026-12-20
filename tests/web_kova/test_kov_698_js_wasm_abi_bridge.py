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
  sameTriple: hA.instanceId === hB.instanceId && hA.slot === hB.slot && hA.generation === hB.generation,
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
        self.assertFalse(res["sameTriple"])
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


if __name__ == "__main__":
    unittest.main()
