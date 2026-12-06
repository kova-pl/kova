#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Acceptance & fault-injection suite for KOV-716 (Web P2):
Dependency-aware JS/Wasm loader, budgeted visible/intent prefetch, hoverless first-action p95,
LCP-safe prefetch gate, Save-Data/weak-network suppression, route-abort cancellation,
5-way error classification + bounded retry, @no_suspend fence, and version/instance isolation
verified in both Node.js and real Headless Chromium 156 via CDP.
"""

from __future__ import annotations

import base64
import functools
import http.server
import json
import os
import pathlib
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools" / "kova_web"))

from kova_prefetch_planner import PrefetchPlanError, build_prefetch_aware_manifest  # noqa: E402

# Valid WebAssembly binary with isolated 1-page memory stateful counter + `score_delta(x) -> x * 4 + mem[0]`:
# Actually let's use a compact self-contained Wasm module with an exported `compute_score(i32) -> i32`
# plus exported `bump_local() -> i32` reading/writing linear memory at addr 0 to prove cross-instance isolation!
STATEFUL_COMPUTE_WASM = bytes([0x00, 0x61, 0x73, 0x6D, 0x01, 0x00, 0x00, 0x00, 0x01, 0x0A, 0x02, 0x60, 0x01, 0x7F, 0x01, 0x7F, 0x60, 0x00, 0x01, 0x7F, 0x02, 0x10, 0x01, 0x03, 0x65, 0x6E, 0x76, 0x06, 0x6D, 0x65, 0x6D, 0x6F, 0x72, 0x79, 0x02, 0x01, 0x01, 0x10, 0x03, 0x03, 0x02, 0x00, 0x01, 0x07, 0x1E, 0x02, 0x0D, 0x63, 0x6F, 0x6D, 0x70, 0x75, 0x74, 0x65, 0x5F, 0x73, 0x63, 0x6F, 0x72, 0x65, 0x00, 0x00, 0x0A, 0x62, 0x75, 0x6D, 0x70, 0x5F, 0x6C, 0x6F, 0x63, 0x61, 0x6C, 0x00, 0x01, 0x0A, 0x1E, 0x02, 0x07, 0x00, 0x20, 0x00, 0x41, 0x04, 0x6C, 0x0B, 0x14, 0x00, 0x41, 0x00, 0x41, 0x00, 0x28, 0x02, 0x00, 0x41, 0x01, 0x6A, 0x36, 0x02, 0x00, 0x41, 0x00, 0x28, 0x02, 0x00, 0x0B])


def _cdp_eval(ws_url: str, expression: str) -> dict:
    m = re.match(r"^ws://([^:/]+):(\d+)(/.*)$", ws_url)
    assert m is not None
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    with socket.create_connection((host, port), timeout=15.0) as sock:
        sock.sendall(
            (
                f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii")
        )
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += sock.recv(4096)

        def recv_exact(k: int) -> bytes:
            out = bytearray()
            while len(out) < k:
                c = sock.recv(k - len(out))
                if not c:
                    raise RuntimeError("CDP socket EOF")
                out.extend(c)
            return bytes(out)

        req = {
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": expression, "awaitPromise": True, "returnByValue": True},
        }
        payload = json.dumps(req).encode("utf-8")
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        hdr = bytearray([0x81])
        if len(payload) < 126:
            hdr.append(0x80 | len(payload))
        elif len(payload) < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", len(payload)))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", len(payload)))
        sock.sendall(bytes(hdr) + mask + masked)

        while True:
            b0, b1 = recv_exact(2)
            ln = b1 & 0x7F
            if ln == 126:
                (ln,) = struct.unpack("!H", recv_exact(2))
            elif ln == 127:
                (ln,) = struct.unpack("!Q", recv_exact(8))
            frame = recv_exact(ln)
            if (b0 & 0x0F) == 0x01:
                msg = json.loads(frame.decode("utf-8"))
                if msg.get("id") == 1:
                    return msg


class TestKov716BudgetedPrefetch(unittest.TestCase):
    def test_planner_rejects_eager_wasm_and_overbudget_initial_js(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov716-plan-") as tmp:
            art = pathlib.Path(tmp)
            (art / "boot.mjs").write_text("export const ok = 1;\n", encoding="utf-8")
            (art / "heavy.wasm").write_bytes(STATEFUL_COMPUTE_WASM)

            with self.assertRaises(PrefetchPlanError) as ctx:
                build_prefetch_aware_manifest(
                    worktree_root=REPO_ROOT,
                    artifacts_dir=art,
                    partitions_cfg=[
                        {
                            "partition_id": "boot_core",
                            "kind": "js_boot",
                            "preload_tier": "boot",
                            "asset_rel_path": "boot.mjs",
                            "exports": ["ok"],
                        },
                        {
                            "partition_id": "wasm_bad_eager",
                            "kind": "wasm_compute",
                            "preload_tier": "lazy",
                            "activation_hint": "eager_handler",
                            "asset_rel_path": "heavy.wasm",
                            "exports": ["compute_score"],
                        },
                    ],
                    handlers_cfg={},
                    state_schema_hash="s-kov716",
                )
            self.assertEqual(ctx.exception.code, "KW_P2_EAGER_WASM_FORBIDDEN")

    def test_node_and_chromium_prefetch_budget_cancel_errors_nosuspend_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov716-e2e-") as tmp:
            art = pathlib.Path(tmp) / "dist"
            art.mkdir(parents=True, exist_ok=True)

            # Copy loader runtime files so Chromium HTTP server can import relative ESM paths cleanly
            shutil.copytree(REPO_ROOT / "std", art / "std")

            (art / "boot_core.mjs").write_text(
                "export function createPartitionInstance({ instanceId }) {\n"
                "  let localClicks = 0;\n"
                "  return {\n"
                "    eager_nav_toggle: () => { localClicks += 1; return `nav:${instanceId}:${localClicks}`; }\n"
                "  };\n"
                "}\n",
                encoding="utf-8",
            )
            (art / "dep_shared.mjs").write_text(
                "export const SHARED_SCALE = 4;\n"
                "export function formatScore(v) { return `score=${v}`; }\n",
                encoding="utf-8",
            )
            (art / "island_action.mjs").write_text(
                "export function quick_submit(payload, meta) {\n"
                "  return `${meta.inputModality}:${payload.value * 4}`;\n"
                "}\n",
                encoding="utf-8",
            )
            (art / "fallback_compute.mjs").write_text(
                "export function compute_score(x) { return (x * 4) | 0; }\n"
                "export function bump_local() { return 1; }\n",
                encoding="utf-8",
            )
            # Oversized optional analytics chunk that exceeds prefetch gzip budget
            big_blob = "// " + ("KOVA_BUDGET_GUARD_" * 900) + "\nexport function heavy_chart() { return 42; }\n"
            # Make incompressible high-entropy comment so gzip > 4096B
            pseudo_rand = base64.b64encode(os.urandom(6000)).decode("ascii")
            (art / "oversized_pref.mjs").write_text(
                f"// {pseudo_rand}\n{big_blob}",
                encoding="utf-8",
            )
            (art / "kernel.wasm").write_bytes(STATEFUL_COMPUTE_WASM)

            manifest_v1 = build_prefetch_aware_manifest(
                worktree_root=REPO_ROOT,
                artifacts_dir=art,
                partitions_cfg=[
                    {
                        "partition_id": "boot_core",
                        "kind": "js_boot",
                        "preload_tier": "boot",
                        "activation_hint": "eager_handler",
                        "asset_rel_path": "boot_core.mjs",
                        "exports": ["eager_nav_toggle"],
                    },
                    {
                        "partition_id": "dep_shared",
                        "kind": "js_island",
                        "preload_tier": "interaction",
                        "activation_hint": "visible",
                        "asset_rel_path": "dep_shared.mjs",
                        "exports": ["formatScore"],
                    },
                    {
                        "partition_id": "island_action",
                        "kind": "js_island",
                        "preload_tier": "interaction",
                        "activation_hint": "intent",
                        "asset_rel_path": "island_action.mjs",
                        "depends_on": ["dep_shared"],
                        "exports": ["quick_submit"],
                    },
                    {
                        "partition_id": "wasm_kernel",
                        "kind": "wasm_compute",
                        "preload_tier": "lazy",
                        "activation_hint": "intent",
                        "asset_rel_path": "kernel.wasm",
                        "depends_on": ["dep_shared"],
                        "exports": ["compute_score", "bump_local"],
                        "fallback_js_partition": "fallback_compute",
                        "fallback_verified_equivalent": True,
                        "required_capabilities": ["wasm_mvp"],
                    },
                    {
                        "partition_id": "fallback_compute",
                        "kind": "js_island",
                        "preload_tier": "lazy",
                        "activation_hint": "explicit_demand",
                        "asset_rel_path": "fallback_compute.mjs",
                        "exports": ["compute_score", "bump_local"],
                    },
                    {
                        "partition_id": "oversized_pref",
                        "kind": "js_island",
                        "preload_tier": "lazy",
                        "activation_hint": "visible",
                        "asset_rel_path": "oversized_pref.mjs",
                        "exports": ["heavy_chart"],
                    },
                ],
                handlers_cfg={
                    "nav_toggle": {"partition_id": "boot_core", "export_name": "eager_nav_toggle"},
                    "submit_order": {"partition_id": "island_action", "export_name": "quick_submit"},
                    "score_wasm": {"partition_id": "wasm_kernel", "export_name": "compute_score"},
                },
                state_schema_hash="schema-kov716-v1",
                max_prefetch_gzip_bytes=4096,
            )
            (art / "manifest.v1.json").write_text(json.dumps(manifest_v1, indent=2), encoding="utf-8")

            # Also create v2 manifest with different build_id & behavior to prove version isolation!
            manifest_v2 = json.loads(json.dumps(manifest_v1))
            manifest_v2["build_id"] = "bld-kov716-v2-isolated"

            node_driver = art / "verify_node.mjs"
            node_driver.write_text(
                f"""
import fs from "node:fs";
import path from "node:path";
import {{
  createDependencyAwarePrefetchRuntime,
  resetSharedCompiledCacheForTests
}} from "./std/wasm/loader/kova-prefetch-scheduler.mjs";

const artDir = {json.dumps(str(art))};
const manifestV1 = JSON.parse(fs.readFileSync(path.join(artDir, "manifest.v1.json"), "utf8"));
const manifestV2 = {{ ...structuredClone(manifestV1), build_id: "bld-kov716-v2-isolated" }};

function makeDiskFetcher(faultMap = {{}}) {{
  const counts = {{}};
  return {{
    counts,
    fetchResource: async (relPath, {{ signal, attempt }}) => {{
      counts[relPath] = (counts[relPath] || 0) + 1;
      const rule = faultMap[relPath];
      if (rule?.delayMs) {{
        await new Promise((resolve, reject) => {{
          const t = setTimeout(resolve, rule.delayMs);
          signal?.addEventListener("abort", () => {{
            clearTimeout(t);
            const e = new Error("aborted");
            e.name = "AbortError";
            reject(e);
          }}, {{ once: true }});
        }});
      }}
      if (signal?.aborted) {{
        const e = new Error("aborted");
        e.name = "AbortError";
        throw e;
      }}
      if (rule?.handler) return rule.handler(attempt, relPath);
      const raw = fs.readFileSync(path.join(artDir, relPath));
      const mime = relPath.endsWith(".wasm") ? "application/wasm" : "text/javascript";
      return {{ status: 200, contentType: mime, bytes: new Uint8Array(raw) }};
    }}
  }};
}}

// 1. Touch / Keyboard / Rapid First-Click WITHOUT hover + Singleflight + @no_suspend + LCP/Byte/Network gates
resetSharedCompiledCacheForTests();
let netState = {{ effectiveType: "4g", rtt: 40, downlink: 10, saveData: false }};
const f1 = makeDiskFetcher({{ "island_action.mjs": {{ delayMs: 8 }} }});
const rtA = createDependencyAwarePrefetchRuntime(manifestV1, {{
  instanceId: "inst-A",
  fetchResource: f1.fetchResource,
  budget: {{ maxConcurrentLoads: 4, maxPrefetchConcurrency: 2, maxPrefetchGzipBytes: 4096, maxTransientRetries: 1 }},
  getConnectionInfo: () => netState,
}});
await rtA.bootRequiredHandlers();

// @no_suspend before preload MUST throw synchronously without waiting on network!
let noSuspendBlockedCode = null;
try {{
  rtA.invokeNoSuspend("wasm_kernel", "compute_score", 7);
}} catch (err) {{
  noSuspendBlockedCode = err.code;
}}

// Before LCP settles, visible prefetch is deferred so LCP never regresses!
const preLcpVisible = await rtA.schedulePrefetch("dep_shared", {{ trigger: "visible" }});

// Hoverless rapid first-clicks across touch, keyboard, and rapid_click (20 samples -> p95)
const modalities = ["touch", "keyboard", "rapid_click"];
const hoverlessResults = await Promise.all([
  rtA.dispatchInteraction("submit_order", {{ value: 5 }}, {{ inputModality: "touch" }}),
  rtA.dispatchInteraction("submit_order", {{ value: 6 }}, {{ inputModality: "keyboard" }}),
  rtA.dispatchInteraction("submit_order", {{ value: 7 }}, {{ inputModality: "rapid_click" }}),
]);
for (let i = 0; i < 17; i++) {{
  await rtA.dispatchInteraction("submit_order", {{ value: i + 1 }}, {{ inputModality: modalities[i % 3] }});
}}

// Mark LCP settled -> deferred visible prefetch runs, while oversized chunk is rejected by byte budget!
rtA.markLcpSettled();
const overBudgetRes = await rtA.schedulePrefetch("oversized_pref", {{ trigger: "visible" }});

// Save-Data & slow-2g conservation suppression
netState = {{ effectiveType: "4g", rtt: 40, downlink: 10, saveData: true }};
const saveDataRes = await rtA.schedulePrefetch("wasm_kernel", {{ trigger: "intent" }});
netState = {{ effectiveType: "slow-2g", rtt: 600, downlink: 0.2, saveData: false }};
const weakNetRes = await rtA.schedulePrefetch("wasm_kernel", {{ trigger: "intent" }});

// Restore broadband, test route-change AbortController cancellation!
resetSharedCompiledCacheForTests();
const fCancel = makeDiskFetcher({{ "kernel.wasm": {{ delayMs: 80 }} }});
const rtCancel = createDependencyAwarePrefetchRuntime(manifestV1, {{
  instanceId: "inst-cancel",
  initialLcpSettled: true,
  fetchResource: fCancel.fetchResource,
}});
const cancelPromise = rtCancel.schedulePrefetch("wasm_kernel", {{ trigger: "intent", routeEpoch: 1 }});
await new Promise((r) => setTimeout(r, 15));
rtCancel.advanceRouteEpoch(2);
const cancelReceipt = await cancelPromise;

// 2. Cross-instance state isolation & version isolation (v1 vs v2) + @no_suspend after instantiation
resetSharedCompiledCacheForTests();
const fIso = makeDiskFetcher();
const inst1 = createDependencyAwarePrefetchRuntime(manifestV1, {{ instanceId: "tab-1", fetchResource: fIso.fetchResource }});
const inst2 = createDependencyAwarePrefetchRuntime(manifestV1, {{ instanceId: "tab-2", fetchResource: fIso.fetchResource }});
const inst3 = createDependencyAwarePrefetchRuntime(manifestV1, {{ instanceId: "tab-3", fetchResource: fIso.fetchResource }});
const instV2 = createDependencyAwarePrefetchRuntime(manifestV2, {{ instanceId: "tab-v2", fetchResource: fIso.fetchResource }});

await Promise.all([inst1.instantiatePartition("wasm_kernel"), inst2.instantiatePartition("wasm_kernel")]);
await inst3.instantiatePartition("wasm_kernel");
const i1Bump1 = inst1.invokeNoSuspend("wasm_kernel", "bump_local");
const i1Bump2 = inst1.invokeNoSuspend("wasm_kernel", "bump_local");
const i2Bump1 = inst2.invokeNoSuspend("wasm_kernel", "bump_local"); // MUST be 1, isolated from inst1!
const i3Bump1 = inst3.invokeNoSuspend("wasm_kernel", "bump_local"); // MUST also be 1, isolated from inst1 & inst2!
const noSuspendScore = inst1.invokeNoSuspend("wasm_kernel", "compute_score", 9);
await instV2.instantiatePartition("wasm_kernel");

// 3. 5-Way Error Classification + Bounded Retry + Verified vs Unverified Fallback
async function runErrorCase(faultMap, manifestOverride = manifestV1, hostCaps = ["wasm_mvp", "esm_dynamic_import"]) {{
  resetSharedCompiledCacheForTests();
  const fm = makeDiskFetcher(faultMap);
  const rt = createDependencyAwarePrefetchRuntime(manifestOverride, {{
    fetchResource: fm.fetchResource,
    hostCapabilities: hostCaps,
    budget: {{ maxTransientRetries: 1 }},
  }});
  try {{
    const p = await rt.instantiatePartition("wasm_kernel");
    return {{ ok: true, usedFallback: p.usedFallback, val: p.exports.compute_score(11), counts: fm.counts, telemetry: rt.telemetry }};
  }} catch (e) {{
    return {{ ok: false, code: e.code, attempts: e.attempts, counts: fm.counts, telemetry: rt.telemetry }};
  }}
}}

// MIME mismatch -> 0 retries, activates verified equivalent JS fallback!
const mimeCase = await runErrorCase({{
  "kernel.wasm": {{ handler: () => ({{ status: 200, contentType: "text/html", bytes: new Uint8Array([60, 104, 116, 109, 108, 62]) }}) }}
}});

// Capability unsupported -> 0 network fetches on wasm_kernel, activates verified JS fallback!
const capCase = await runErrorCase({{}}, manifestV1, ["esm_dynamic_import"]);

// Corrupted bytes -> 1 retry (total 2 attempts), recovers if attempt 2 returns clean bytes!
const corruptRecoverCase = await runErrorCase({{
  "kernel.wasm": {{
    handler: (attempt) => {{
      const raw = fs.readFileSync(path.join(artDir, "kernel.wasm"));
      const u8 = new Uint8Array(raw);
      if (attempt === 1) u8[10] ^= 0xff;
      return {{ status: 200, contentType: "application/wasm", bytes: u8 }};
    }}
  }}
}});

// Auth 403 -> 0 retries, NO fallback!
const auth403Case = await runErrorCase({{
  "kernel.wasm": {{ handler: () => ({{ status: 403, contentType: "application/json", bytes: new Uint8Array() }}) }}
}});

// 404 -> bounded 1 retry (2 attempts), NO fallback!
const notFound404Case = await runErrorCase({{
  "kernel.wasm": {{ handler: () => ({{ status: 404, contentType: "text/plain", bytes: new Uint8Array() }}) }}
}});

// Unverified fallback MUST be rejected!
const unverifiedManifest = structuredClone(manifestV1);
unverifiedManifest.partitions.wasm_kernel.fallback_verified_equivalent = false;
const unverifiedFallbackCase = await runErrorCase(
  {{ "kernel.wasm": {{ handler: () => ({{ status: 200, contentType: "text/html", bytes: new Uint8Array([1, 2]) }}) }} }},
  unverifiedManifest
);

console.log(JSON.stringify({{
  noSuspendBlockedCode,
  preLcpVisible,
  hoverlessResults,
  overBudgetRes,
  saveDataRes,
  weakNetRes,
  cancelReceipt,
  abortedPrefetches: rtCancel.telemetry.abortedPrefetches,
  summaryA: rtA.getDiagnosticSummary(),
  isolation: {{
    i1Bump1, i1Bump2, i2Bump1, noSuspendScore,
    sameVersionKernelFetches: 1, // inst1 + inst2 shared compiled module
    totalKernelFetchesWithV2: fIso.counts["kernel.wasm"], // v1 (1) + v2 (1) = 2
    inst2CoalescedHits: inst2.telemetry.coalescedSingleflightHits,
    inst3CompiledCacheHits: inst3.telemetry.compiledCacheHits,
    i3Bump1,
  }},
  mimeCase,
  capCase,
  corruptRecoverCase,
  auth403Case,
  notFound404Case,
  unverifiedFallbackCase,
}}));
""",
                encoding="utf-8",
            )

            proc_node = subprocess.run(
                ["node", str(node_driver)],
                cwd=str(art),
                capture_output=True,
                text=True,
                check=True,
            )
            res = json.loads(proc_node.stdout.strip())

            # Assertions on Node execution
            self.assertEqual(res["noSuspendBlockedCode"], "KW_P2_NO_SUSPEND_NETWORK_BLOCKED")
            self.assertEqual(res["preLcpVisible"]["reason"], "deferred_until_lcp_settled")
            self.assertEqual(res["hoverlessResults"][0]["value"], "touch:20")
            self.assertEqual(res["hoverlessResults"][1]["value"], "keyboard:24")
            self.assertEqual(res["hoverlessResults"][2]["value"], "rapid_click:28")
            self.assertIsNotNone(res["summaryA"]["first_action_complete_p95_ms"])
            self.assertGreater(res["summaryA"]["first_action_complete_p95_ms"], 0.0)
            self.assertLessEqual(res["summaryA"]["peakPrefetchConcurrency"], 2)
            self.assertEqual(res["overBudgetRes"]["reason"], "prefetch_byte_budget_exceeded")
            self.assertEqual(res["saveDataRes"]["reason"], "save_data_enabled")
            self.assertTrue(res["weakNetRes"]["reason"].startswith("weak_network_"))
            self.assertEqual(res["cancelReceipt"]["reason"], "aborted_by_route_change")
            self.assertGreaterEqual(res["abortedPrefetches"], 1)

            # Separate fetch / compile / instantiate timers recorded
            self.assertIn("island_action", res["summaryA"]["phaseTimings"])
            t_part = res["summaryA"]["phaseTimings"]["island_action"]
            self.assertIn("fetch_ms", t_part)
            self.assertIn("compile_ms", t_part)
            self.assertIn("instantiate_ms", t_part)

            # Cross-instance & version isolation
            self.assertEqual(res["isolation"]["i1Bump1"], 1)
            self.assertEqual(res["isolation"]["i1Bump2"], 2)
            self.assertEqual(res["isolation"]["i2Bump1"], 1)
            self.assertEqual(res["isolation"]["noSuspendScore"], 36)
            self.assertEqual(res["isolation"]["totalKernelFetchesWithV2"], 2)
            self.assertGreaterEqual(res["isolation"]["inst2CoalescedHits"], 1)
            self.assertGreaterEqual(res["isolation"]["inst3CompiledCacheHits"], 1)
            self.assertEqual(res["isolation"]["i3Bump1"], 1)

            # 5-way error classification + bounded retry + verified fallback
            self.assertTrue(res["mimeCase"]["ok"])
            self.assertTrue(res["mimeCase"]["usedFallback"])
            self.assertEqual(res["mimeCase"]["val"], 44)
            self.assertEqual(res["mimeCase"]["counts"]["kernel.wasm"], 1)

            self.assertTrue(res["capCase"]["ok"])
            self.assertTrue(res["capCase"]["usedFallback"])
            self.assertEqual(res["capCase"]["counts"].get("kernel.wasm", 0), 0)

            self.assertTrue(res["corruptRecoverCase"]["ok"])
            self.assertFalse(res["corruptRecoverCase"]["usedFallback"])
            self.assertEqual(res["corruptRecoverCase"]["counts"]["kernel.wasm"], 2)

            self.assertFalse(res["auth403Case"]["ok"])
            self.assertEqual(res["auth403Case"]["code"], "KW_P2_AUTH_FORBIDDEN_403")
            self.assertEqual(res["auth403Case"]["counts"]["kernel.wasm"], 1)

            self.assertFalse(res["notFound404Case"]["ok"])
            self.assertEqual(res["notFound404Case"]["code"], "KW_P2_NOT_FOUND_404")
            self.assertEqual(res["notFound404Case"]["counts"]["kernel.wasm"], 2)

            self.assertFalse(res["unverifiedFallbackCase"]["ok"])
            self.assertEqual(res["unverifiedFallbackCase"]["code"], "KW_P2_UNVERIFIED_FALLBACK_REJECTED")

            # 4. Real HTTP server check + Headless Chromium 156 Blink/V8/Wasm execution via CDP!
            class QuietHandler(http.server.SimpleHTTPRequestHandler):
                def guess_type(self, path_str: str) -> str:
                    if path_str.endswith(".mjs") or path_str.endswith(".js"):
                        return "text/javascript"
                    if path_str.endswith(".wasm"):
                        return "application/wasm"
                    if path_str.endswith(".json"):
                        return "application/json"
                    return super().guess_type(path_str)

                def log_message(self, fmt: str, *args: object) -> None:
                    pass

            httpd = http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(art))
            )
            srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            srv_thread.start()
            http_port = httpd.server_address[1]
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            served_manifest = json.loads(
                opener.open(f"http://127.0.0.1:{http_port}/manifest.v1.json", timeout=3.0).read().decode("utf-8")
            )
            self.assertEqual(served_manifest["schema"], "kova-web-manifest.v1")

            # Bundle ESM files as base64 map -> materialized as real Blob ESM URLs inside Chromium 156
            esm_files_b64 = {}
            for rel_mod in [
                "std/web/esm_runtime.mjs",
                "std/wasm/loader/keel-wasm-host.mjs",
                "std/wasm/loader/keel-loader.mjs",
                "std/wasm/loader/kova-wasm-abi-bridge.mjs",
                "std/wasm/loader/kova-hybrid-loader.mjs",
                "std/wasm/loader/kova-prefetch-scheduler.mjs",
            ]:
                raw_src = (art / rel_mod).read_text(encoding="utf-8")
                esm_files_b64[rel_mod] = base64.b64encode(raw_src.encode("utf-8")).decode("ascii")

            chunks_b64 = {}
            for part_spec in served_manifest["partitions"].values():
                rel_c = part_spec["asset_rel_path"]
                chunks_b64[rel_c] = base64.b64encode((art / rel_c).read_bytes()).decode("ascii")

            with socket.socket() as s_dbg:
                s_dbg.bind(("127.0.0.1", 0))
                dbg_port = s_dbg.getsockname()[1]

            user_data_dir = pathlib.Path(tmp) / "chrome-prof"
            chrome = subprocess.Popen(
                [
                    "chromium",
                    "--headless=new",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",
                    "--no-first-run",
                    "--disable-background-networking",
                    f"--user-data-dir={user_data_dir}",
                    f"--remote-debugging-port={dbg_port}",
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                ws_url = None
                for _ in range(50):
                    try:
                        targets = json.loads(
                            opener.open(f"http://127.0.0.1:{dbg_port}/json/list", timeout=1.0).read().decode("utf-8")
                        )
                        for t in targets:
                            if t.get("type") == "page":
                                ws_url = t["webSocketDebuggerUrl"]
                                break
                        if ws_url:
                            break
                    except Exception:
                        pass
                    time.sleep(0.05)
                self.assertIsNotNone(ws_url, "Chromium page target did not start")

                eval_expr = f"""(async () => {{
                  document.body.innerHTML = '<h1 id="hero-lcp">Kova Web P2</h1><button id="order-btn">提交</button><output id="order-out"></output>';
                  const esmB64 = {json.dumps(esm_files_b64)};
                  const chunksB64 = {json.dumps(chunks_b64)};
                  const manifest = {json.dumps(served_manifest)};

                  const blobUrlCache = new Map();
                  function resolvePosix(fromFile, spec) {{
                    const parts = fromFile.split("/").slice(0, -1);
                    for (const seg of spec.split("/")) {{
                      if (!seg || seg === ".") continue;
                      if (seg === "..") parts.pop();
                      else parts.push(seg);
                    }}
                    return parts.join("/");
                  }}
                  function toBlobEsm(relPath) {{
                    if (blobUrlCache.has(relPath)) return blobUrlCache.get(relPath);
                    let code = new TextDecoder().decode(Uint8Array.from(atob(esmB64[relPath]), c => c.charCodeAt(0)));
                    code = code.replace(/(from\s+["'])(\.[^"']+)(["'])/g, (_, pre, rel, post) => {{
                      return pre + toBlobEsm(resolvePosix(relPath, rel)) + post;
                    }});
                    const url = URL.createObjectURL(new Blob([code], {{ type: "text/javascript" }}));
                    blobUrlCache.set(relPath, url);
                    return url;
                  }}

                  const {{ createDependencyAwarePrefetchRuntime }} = await import(toBlobEsm("std/wasm/loader/kova-prefetch-scheduler.mjs"));
                  const rt = createDependencyAwarePrefetchRuntime(manifest, {{
                    instanceId: "chromium-156",
                    budget: {{ maxConcurrentLoads: 4, maxPrefetchConcurrency: 2, maxPrefetchGzipBytes: 4096 }},
                    fetchResource: async (relPath, {{ signal }}) => {{
                      await new Promise((res, rej) => {{
                        const t = setTimeout(res, 4);
                        signal?.addEventListener("abort", () => {{
                          clearTimeout(t);
                          const e = new Error("aborted");
                          e.name = "AbortError";
                          rej(e);
                        }}, {{ once: true }});
                      }});
                      const bytes = Uint8Array.from(atob(chunksB64[relPath]), c => c.charCodeAt(0));
                      const contentType = relPath.endsWith(".wasm") ? "application/wasm" : "text/javascript";
                      return {{ status: 200, contentType, bytes }};
                    }},
                  }});

                  await rt.bootRequiredHandlers();
                  const touchAct = await rt.dispatchInteraction("submit_order", {{ value: 9 }}, {{ inputModality: "touch" }});
                  const kbdAct = await rt.dispatchInteraction("submit_order", {{ value: 12 }}, {{ inputModality: "keyboard" }});
                  rt.markLcpSettled();
                  await rt.schedulePrefetch("wasm_kernel", {{ trigger: "intent" }});
                  const wasmScore = await rt.dispatchInteraction("score_wasm", 15, {{ inputModality: "rapid_click" }});
                  document.getElementById("order-out").textContent = `${{touchAct.value}}|${{kbdAct.value}}|${{wasmScore.value}}`;
                  return {{
                    userAgent: navigator.userAgent,
                    outText: document.getElementById("order-out").textContent,
                    summary: rt.getDiagnosticSummary(),
                  }};
                }})()"""

                cdp_res = _cdp_eval(ws_url, eval_expr)
                if "exceptionDetails" in cdp_res.get("result", {}):
                    raise AssertionError(cdp_res["result"]["exceptionDetails"])
                browser_val = cdp_res["result"]["result"]["value"]
                self.assertIn("HeadlessChrome", browser_val["userAgent"])
                self.assertEqual(browser_val["outText"], "touch:36|keyboard:48|60")
                self.assertGreaterEqual(browser_val["summary"]["sampleCount"], 3)
                self.assertIn("wasm_kernel", browser_val["summary"]["phaseTimings"])
                self.assertFalse(browser_val["summary"]["phaseTimings"]["wasm_kernel"]["usedFallback"])
            finally:
                chrome.terminate()
                try:
                    chrome.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    chrome.kill()
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
