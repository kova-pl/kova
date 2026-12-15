#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Acceptance tests for KOV-699 (Web C5) explicit hybrid partitioning, manifest & JS/Wasm loader."""

from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools" / "kova_web"))

from kova_hybrid_manifest_gen import HybridManifestBuildError, build_hybrid_manifest  # noqa: E402


# Minimal valid WebAssembly binary module exporting `fib_step(a: i32, b: i32) -> i32 { a + b * 2 }`
# (module
#   (func (export "weighted_sum") (param i32 i32) (result i32)
#     local.get 0
#     local.get 1
#     i32.const 2
#     i32.mul
#     i32.add))
MINIMAL_COMPUTE_WASM = bytes(
    [
        0x00, 0x61, 0x73, 0x6D, 0x01, 0x00, 0x00, 0x00,
        0x01, 0x07, 0x01, 0x60, 0x02, 0x7F, 0x7F, 0x01, 0x7F,
        0x03, 0x02, 0x01, 0x00,
        0x07, 0x10, 0x01, 0x0C, 0x77, 0x65, 0x69, 0x67, 0x68, 0x74, 0x65, 0x64, 0x5F, 0x73, 0x75, 0x6D, 0x00, 0x00,
        0x0A, 0x0C, 0x01, 0x0A, 0x00, 0x20, 0x00, 0x20, 0x01, 0x41, 0x02, 0x6C, 0x6A, 0x0B,
    ]
)


class TestKov699HybridManifestLoader(unittest.TestCase):
    def _write_fixture_artifacts(self, out_dir: pathlib.Path) -> tuple[list[dict], dict]:
        (out_dir / "chunks").mkdir(parents=True, exist_ok=True)
        (out_dir / "chunks" / "boot_core.mjs").write_text(
            "export function initShell() { return 'shell-ready'; }\n",
            encoding="utf-8",
        )
        (out_dir / "chunks" / "ui_counter.mjs").write_text(
            "export function onIncrement(v) { return Number(v) + 1; }\n",
            encoding="utf-8",
        )
        (out_dir / "chunks" / "compute_fallback.mjs").write_text(
            "export function weighted_sum(a, b) { return (a | 0) + Math.imul(b | 0, 2); }\n",
            encoding="utf-8",
        )
        (out_dir / "chunks" / "compute_kernel.wasm").write_bytes(MINIMAL_COMPUTE_WASM)

        partitions = [
            {
                "partition_id": "core.boot",
                "kind": "js_core",
                "preload_tier": "boot",
                "asset_rel_path": "chunks/boot_core.mjs",
                "depends_on": [],
                "exports": ["initShell"],
            },
            {
                "partition_id": "island.counter",
                "kind": "js_island",
                "preload_tier": "interaction",
                "asset_rel_path": "chunks/ui_counter.mjs",
                "depends_on": ["core.boot"],
                "exports": ["onIncrement"],
            },
            {
                "partition_id": "compute.js_fb",
                "kind": "js_island",
                "preload_tier": "lazy_compute",
                "asset_rel_path": "chunks/compute_fallback.mjs",
                "depends_on": [],
                "exports": ["weighted_sum"],
            },
            {
                "partition_id": "compute.wasm",
                "kind": "wasm_compute",
                "preload_tier": "lazy_compute",
                "asset_rel_path": "chunks/compute_kernel.wasm",
                "depends_on": [],
                "exports": ["weighted_sum"],
                "fallback_js_partition": "compute.js_fb",
                "fallback_verified_equivalent": True,
            },
        ]
        handlers = {
            "counter.inc": {"partition_id": "island.counter", "export_name": "onIncrement"},
            "analytics.weighted_sum": {"partition_id": "compute.wasm", "export_name": "weighted_sum"},
        }
        return partitions, handlers

    def test_cross_worktree_manifest_determinism_and_boot_wasm_ban(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov699-") as tmp:
            base = pathlib.Path(tmp)
            wt1, out1 = base / "wt_one", base / "wt_one" / "dist"
            wt2, out2 = base / "wt_two", base / "wt_two" / "dist"
            parts1, handlers1 = self._write_fixture_artifacts(out1)
            parts2, handlers2 = self._write_fixture_artifacts(out2)

            m1 = build_hybrid_manifest(
                worktree_root=wt1,
                artifacts_dir=out1,
                partitions_cfg=parts1,
                handlers_cfg=handlers1,
                state_schema_hash="schema-v1-8f3a",
            )
            m2 = build_hybrid_manifest(
                worktree_root=wt2,
                artifacts_dir=out2,
                partitions_cfg=parts2,
                handlers_cfg=handlers2,
                state_schema_hash="schema-v1-8f3a",
            )
            self.assertEqual(json.dumps(m1, sort_keys=True), json.dumps(m2, sort_keys=True))

            # Boot partition depending on lazy Wasm must fail deterministically
            bad_parts = [dict(p) for p in parts1]
            bad_parts[0] = {**bad_parts[0], "depends_on": ["compute.wasm"]}
            with self.assertRaises(HybridManifestBuildError) as ctx:
                build_hybrid_manifest(
                    worktree_root=wt1,
                    artifacts_dir=out1,
                    partitions_cfg=bad_parts,
                    handlers_cfg=handlers1,
                    state_schema_hash="schema-v1-8f3a",
                )
            self.assertEqual(ctx.exception.code, "KWC5_BOOT_DEPENDS_ON_WASM")

    def test_node_runtime_singleflight_no_suspend_integrity_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov699-rt-") as tmp:
            base = pathlib.Path(tmp)
            wt, out = base / "wt", base / "wt" / "dist"
            parts, handlers = self._write_fixture_artifacts(out)
            manifest = build_hybrid_manifest(
                worktree_root=wt,
                artifacts_dir=out,
                partitions_cfg=parts,
                handlers_cfg=handlers,
                state_schema_hash="schema-v1-8f3a",
            )
            manifest_path = out / "kova-web-manifest.json"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

            loader_url = (REPO_ROOT / "runtime" / "wasm" / "loader" / "kova-hybrid-loader.mjs").as_uri()
            script = f"""
import fs from "node:fs/promises";
import path from "node:path";
import {{ createHybridPartitionRuntime, validateHybridManifest }} from {json.dumps(loader_url)};

const distDir = {json.dumps(str(out))};
const manifest = JSON.parse(await fs.readFile(path.join(distDir, "kova-web-manifest.json"), "utf8"));

const rt = createHybridPartitionRuntime(manifest, {{
  expected: {{ profileId: "web-portable-v1", abiBridgeVersion: 1, stateSchemaHash: "schema-v1-8f3a" }},
  fetchBytes: async (rel) => new Uint8Array(await fs.readFile(path.join(distDir, rel))),
}});

// 1. Boot + light JS interaction NEVER fetches lazy Wasm
await rt.bootCore();
const incVal = await rt.invokeHandler("counter.inc", 41);
const wasmFetchesAfterLightInteraction = rt.telemetry.wasmFetches;

// 2. @no_suspend rejects unpreloaded Wasm partition
let noSuspendErr = null;
try {{
  rt.invokeInNoSuspend("compute.wasm", "weighted_sum", 10, 5);
}} catch (e) {{
  noSuspendErr = e.code;
}}

// 3. 12 concurrent loadPartition calls deduplicate via singleflight into 1 Wasm fetch
const concurrentResults = await Promise.all(
  Array.from({{ length: 12 }}, () => rt.loadPartition("compute.wasm"))
);
const wasmOut = rt.invokeInNoSuspend("compute.wasm", "weighted_sum", 10, 5);

// 4. Corrupted Wasm bytes trigger KWC5_INTEGRITY_MISMATCH -> verified JS fallback produces exact same output (20)
const rtFallback = createHybridPartitionRuntime(manifest, {{
  expected: {{ profileId: "web-portable-v1", abiBridgeVersion: 1, stateSchemaHash: "schema-v1-8f3a" }},
  fetchBytes: async (rel) => {{
    const bytes = new Uint8Array(await fs.readFile(path.join(distDir, rel)));
    if (rel.endsWith(".wasm")) bytes[bytes.length - 1] ^= 0xff;
    return bytes;
  }},
}});
const fbOut = await rtFallback.invokeHandler("analytics.weighted_sum", 10, 5);

// 5. ABI mismatch fails deterministically
let abiMismatchCode = null;
try {{
  validateHybridManifest(manifest, {{ abiBridgeVersion: 99 }});
}} catch (e) {{
  abiMismatchCode = e.code;
}}

process.stdout.write(JSON.stringify({{
  incVal,
  wasmFetchesAfterLightInteraction,
  noSuspendErr,
  wasmFetchesAfterConcurrent: rt.telemetry.wasmFetches,
  coalescedHits: rt.telemetry.coalescedHits,
  allSameRef: concurrentResults.every((x) => x === concurrentResults[0]),
  wasmOut,
  fbOut,
  fallbacksActivated: rtFallback.telemetry.fallbacksActivated,
  abiMismatchCode,
}}));
"""
            proc = subprocess.run(["node", "--input-type=module", "-e", script], check=True, capture_output=True, text=True)
            res = json.loads(proc.stdout)
            self.assertEqual(res["incVal"], 42)
            self.assertEqual(res["wasmFetchesAfterLightInteraction"], 0)
            self.assertEqual(res["noSuspendErr"], "KWC5_NO_SUSPEND_UNPRELOADED")
            self.assertEqual(res["wasmFetchesAfterConcurrent"], 1)
            self.assertEqual(res["coalescedHits"], 11)
            self.assertTrue(res["allSameRef"])
            self.assertEqual(res["wasmOut"], 20)
            self.assertEqual(res["fbOut"], 20)
            self.assertEqual(len(res["fallbacksActivated"]), 1)
            self.assertEqual(res["fallbacksActivated"][0]["reason"], "KWC5_INTEGRITY_MISMATCH")
            self.assertEqual(res["abiMismatchCode"], "KWC5_ABI_MISMATCH")

    def test_pure_kova_hygiene(self) -> None:
        kova_src = (REPO_ROOT / "compiler" / "web" / "hybrid_manifest.kova").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"\+\+|\borelse\b|catch\s*\||::|\bgen\b", kova_src))


if __name__ == "__main__":
    unittest.main()
