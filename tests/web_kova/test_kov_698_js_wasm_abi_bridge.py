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


if __name__ == "__main__":
    unittest.main()
