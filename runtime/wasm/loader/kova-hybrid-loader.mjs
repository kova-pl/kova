// SPDX-License-Identifier: Apache-2.0 OR MIT
// Unified JS/Wasm Hybrid Partition Loader & Manifest Gate (KOV-699 / Web C5).
// Reuses runtime/wasm/loader/keel-loader.mjs, runtime/wasm/loader/kova-wasm-abi-bridge.mjs,
// and runtime/web/esm_runtime.mjs with singleflight deduplication, SHA-256 verification,
// @no_suspend preload enforcement, and verified JS fallback execution.

import { createLoader } from "./keel-loader.mjs";
import { GenerationHandleTable } from "./kova-wasm-abi-bridge.mjs";
import { KovaTrapError } from "../../web/esm_runtime.mjs";

export { createLoader };

export class KovaHybridLoadError extends Error {
  constructor(code, partitionId, detail) {
    super(`[${code}] (${partitionId}): ${detail}`);
    this.name = "KovaHybridLoadError";
    this.code = code;
    this.partitionId = partitionId;
  }
}

async function sha256Hex(uint8Bytes) {
  if (globalThis.crypto?.subtle) {
    const digest = await globalThis.crypto.subtle.digest("SHA-256", uint8Bytes);
    return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
  }
  const { createHash } = await import("node:crypto");
  return createHash("sha256").update(uint8Bytes).digest("hex");
}

export function validateHybridManifest(manifest, expected = {}) {
  if (!manifest || manifest.schema !== "kova-web-manifest.v1") {
    throw new KovaHybridLoadError("KWC5_MANIFEST_SCHEMA_INVALID", "root", "expected kova-web-manifest.v1");
  }
  const reqProfile = expected.profileId ?? "web-portable-v1";
  if (manifest.profile_id !== reqProfile) {
    throw new KovaHybridLoadError(
      "KWC5_PROFILE_MISMATCH",
      "root",
      `manifest profile '${manifest.profile_id}' != '${reqProfile}'`
    );
  }
  const reqAbi = expected.abiBridgeVersion ?? 1;
  if (manifest.abi_bridge_version !== reqAbi) {
    throw new KovaHybridLoadError(
      "KWC5_ABI_MISMATCH",
      "root",
      `manifest abi_bridge_version ${manifest.abi_bridge_version} != ${reqAbi}`
    );
  }
  if (expected.stateSchemaHash && manifest.state_schema_hash !== expected.stateSchemaHash) {
    throw new KovaHybridLoadError(
      "KWC5_SCHEMA_MISMATCH",
      "root",
      `manifest state_schema_hash '${manifest.state_schema_hash}' != '${expected.stateSchemaHash}'`
    );
  }
  const parts = manifest.partitions || {};
  const visiting = new Set();
  const reachesWasm = new Map();
  function visit(id) {
    if (visiting.has(id)) {
      throw new KovaHybridLoadError("KWC5_PARTITION_CYCLE", id, "cyclic dependency or fallback");
    }
    if (reachesWasm.has(id)) return reachesWasm.get(id);
    if (!Object.hasOwn(parts, id)) {
      throw new KovaHybridLoadError("KWC5_UNKNOWN_PARTITION", id, "partition not declared in manifest");
    }
    const spec = parts[id];
    visiting.add(id);
    let dependsOnWasm = false;
    for (const depId of spec.depends_on || []) {
      dependsOnWasm = visit(depId) || dependsOnWasm;
    }
    if (spec.fallback_js_partition) visit(spec.fallback_js_partition);
    visiting.delete(id);
    if (spec.preload_tier === "boot" && dependsOnWasm) {
      throw new KovaHybridLoadError("KWC5_BOOT_DEPENDS_ON_WASM", id, "boot dependency graph reaches wasm_compute");
    }
    const usesWasm = dependsOnWasm || spec.kind === "wasm_compute";
    reachesWasm.set(id, usesWasm);
    return usesWasm;
  }
  for (const id of Object.keys(parts)) visit(id);
  return true;
}

export function createHybridPartitionRuntime(manifest, options = {}) {
  validateHybridManifest(manifest, options.expected || {});
  const fetchBytes = options.fetchBytes;
  const importJsModule = options.importJsModule;
  if (typeof fetchBytes !== "function") {
    throw new KovaHybridLoadError("KWC5_HOST_FETCH_MISSING", "root", "options.fetchBytes(assetRelPath) is required");
  }

  const loaded = new Map();
  const inflight = new Map();
  const handleTable = new GenerationHandleTable(1);
  const telemetry = {
    jsFetches: 0,
    wasmFetches: 0,
    coalescedHits: 0,
    fallbacksActivated: [],
    loadOrder: [],
  };

  async function instantiateSinglePartition(partitionId) {
    const partitions = manifest.partitions || {};
    if (!Object.hasOwn(partitions, partitionId)) {
      throw new KovaHybridLoadError("KWC5_UNKNOWN_PARTITION", partitionId, "partition not declared in manifest");
    }
    const spec = partitions[partitionId];
    for (const depId of spec.depends_on || []) {
      await loadPartition(depId);
    }

    const tryPrimary = async () => {
      if (spec.kind === "wasm_compute") {
        telemetry.wasmFetches += 1;
      } else {
        telemetry.jsFetches += 1;
      }
      const rawBytes = await fetchBytes(spec.asset_rel_path);
      const u8 = new Uint8Array(rawBytes instanceof Uint8Array ? rawBytes : new Uint8Array(rawBytes));
      const actualSha = await sha256Hex(u8);
      if (actualSha !== spec.sha256) {
        throw new KovaHybridLoadError(
          "KWC5_INTEGRITY_MISMATCH",
          partitionId,
          `sha256 mismatch: expected ${spec.sha256.slice(0, 12)}, got ${actualSha.slice(0, 12)}`
        );
      }
      telemetry.loadOrder.push(partitionId);
      if (spec.kind === "wasm_compute") {
        const wasmMod = await WebAssembly.compile(u8);
        const wasmInst = await WebAssembly.instantiate(wasmMod, options.wasmImports || {});
        return { kind: "wasm_compute", exports: wasmInst.exports, partitionId, usedFallback: false };
      }
      if (typeof importJsModule === "function") {
        const mod = await importJsModule(spec.asset_rel_path, u8);
        return { kind: spec.kind, exports: mod, partitionId, usedFallback: false };
      }
      let binary = "";
      for (let offset = 0; offset < u8.length; offset += 8192) {
        binary += String.fromCharCode(...u8.subarray(offset, offset + 8192));
      }
      const b64 = btoa(binary);
      const mod = await import(`data:text/javascript;base64,${b64}`);
      return { kind: spec.kind, exports: mod, partitionId, usedFallback: false };
    };

    try {
      return await tryPrimary();
    } catch (primaryErr) {
      if (spec.kind === "wasm_compute" && spec.fallback_js_partition) {
        if (!spec.fallback_verified_equivalent) {
          throw new KovaHybridLoadError(
            "KWC5_UNVERIFIED_FALLBACK_REJECTED",
            partitionId,
            "fallback JS partition is not marked verified_equivalent"
          );
        }
        const fb = await loadPartition(spec.fallback_js_partition);
        telemetry.fallbacksActivated.push({ from: partitionId, to: spec.fallback_js_partition, reason: primaryErr.code || primaryErr.message });
        return { kind: "js_fallback", exports: fb.exports, partitionId, usedFallback: true };
      }
      throw primaryErr;
    }
  }

  function loadPartition(partitionId) {
    if (loaded.has(partitionId)) {
      return Promise.resolve(loaded.get(partitionId));
    }
    if (inflight.has(partitionId)) {
      telemetry.coalescedHits += 1;
      return inflight.get(partitionId);
    }
    const p = instantiateSinglePartition(partitionId)
      .then((res) => {
        loaded.set(partitionId, res);
        inflight.delete(partitionId);
        return res;
      })
      .catch((err) => {
        inflight.delete(partitionId);
        throw err;
      });
    inflight.set(partitionId, p);
    return p;
  }

  async function bootCore() {
    const bootIds = Object.entries(manifest.partitions || {})
      .filter(([, s]) => s.preload_tier === "boot")
      .map(([id]) => id);
    const out = [];
    for (const id of bootIds) {
      out.push(await loadPartition(id));
    }
    return out;
  }

  async function preloadPartition(partitionId) {
    return loadPartition(partitionId);
  }

  function invokeInNoSuspend(partitionId, exportName, ...args) {
    if (!loaded.has(partitionId)) {
      throw new KovaHybridLoadError(
        "KWC5_NO_SUSPEND_UNPRELOADED",
        partitionId,
        `cannot dynamically fetch '${partitionId}.${exportName}' inside @no_suspend; call preloadPartition('${partitionId}') first`
      );
    }
    const mod = loaded.get(partitionId);
    const fn = mod.exports?.[exportName];
    if (typeof fn !== "function") {
      throw new KovaTrapError("missing_partition_export", `${partitionId}.${exportName}`);
    }
    const result = fn(...args);
    if (result && typeof result.then === "function") {
      Promise.resolve(result).catch(() => {});
      throw new KovaHybridLoadError(
        "KWC5_NO_SUSPEND_RETURNED_PROMISE",
        partitionId,
        `export '${exportName}' returned a Promise inside @no_suspend`
      );
    }
    return result;
  }

  async function invokeHandler(handlerId, ...args) {
    const binding = manifest.handlers?.[handlerId];
    if (!binding) {
      throw new KovaHybridLoadError("KWC5_MISSING_HANDLER", handlerId, `handler '${handlerId}' missing in manifest`);
    }
    const part = await loadPartition(binding.partition_id);
    const fn = part.exports?.[binding.export_name];
    if (typeof fn !== "function") {
      throw new KovaHybridLoadError(
        "KWC5_MISSING_EXPORT",
        binding.partition_id,
        `export '${binding.export_name}' not found`
      );
    }
    return fn(...args);
  }

  return {
    manifest,
    telemetry,
    handleTable,
    bootCore,
    loadPartition,
    preloadPartition,
    invokeInNoSuspend,
    invokeHandler,
    isLoaded: (id) => loaded.has(id),
  };
}
