// SPDX-License-Identifier: Apache-2.0 OR MIT
// Dependency-Aware JS/Wasm Loader & Budgeted Prefetch Scheduler (KOV-716 / Web P2).
// Extends runtime/wasm/loader/kova-hybrid-loader.mjs with:
//   - Unified concurrency cap + singleflight deduplication + priority promotion
//   - Eager critical handlers vs budgeted visible / intent prefetch + LCP settle gate
//   - Weak-network (slow-2g / 2g / high RTT) & Save-Data conservation mode
//   - Route-epoch AbortController prefetch cancellation
//   - Separate fetch_ms / compile_ms / instantiate_ms phase timers
//   - 5-way error classification (MIME / CAPABILITY / CORRUPTED / 403 / 404) + bounded retry
//   - Verified-equivalent-only JS fallback, @no_suspend fence, version & cross-instance isolation.

import { validateHybridManifest } from "./kova-hybrid-loader.mjs";
import { GenerationHandleTable } from "./kova-wasm-abi-bridge.mjs";
import { KovaTrapError } from "../../web/esm_runtime.mjs";

export class KovaPrefetchLoadError extends Error {
  constructor(code, partitionId, detail, meta = {}) {
    super(`[${code}] (${partitionId}): ${detail}`);
    this.name = "KovaPrefetchLoadError";
    this.code = code;
    this.partitionId = partitionId;
    this.attempts = meta.attempts ?? 1;
    this.httpStatus = meta.httpStatus ?? null;
  }
}

// Shared immutable compiled-artifact cache keyed by `${buildId}:${partitionId}:${sha256}`
// Prevents duplicate network + WebAssembly.compile across runtime instances of the SAME version
// while isolating different versions (`buildId`/`sha256`) and never sharing mutable instances!
const SHARED_COMPILED_CACHE = new Map();
const SHARED_SINGLEFLIGHT_COMPILE = new Map();
let nextRuntimeId = 0;

export function resetSharedCompiledCacheForTests() {
  SHARED_COMPILED_CACHE.clear();
  SHARED_SINGLEFLIGHT_COMPILE.clear();
}

const SHA256_K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

function sha256FallbackHex(bytes) {
  const rotr = (x, n) => (x >>> n) | (x << (32 - n));
  const h = new Uint32Array([
    0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
    0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
  ]);
  const bitLenHi = Math.floor((bytes.length * 8) / 0x100000000);
  const bitLenLo = (bytes.length * 8) >>> 0;
  const padLen = ((bytes.length + 9 + 63) & ~63);
  const buf = new Uint8Array(padLen);
  buf.set(bytes);
  buf[bytes.length] = 0x80;
  const dv = new DataView(buf.buffer);
  dv.setUint32(padLen - 8, bitLenHi, false);
  dv.setUint32(padLen - 4, bitLenLo, false);
  const w = new Uint32Array(64);
  for (let off = 0; off < padLen; off += 64) {
    for (let i = 0; i < 16; i++) w[i] = dv.getUint32(off + i * 4, false);
    for (let i = 16; i < 64; i++) {
      const s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3);
      const s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, hh] = h;
    for (let i = 0; i < 64; i++) {
      const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const ch = (e & f) ^ (~e & g);
      const t1 = (hh + S1 + ch + SHA256_K[i] + w[i]) >>> 0;
      const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const t2 = (S0 + maj) >>> 0;
      hh = g; g = f; f = e; e = (d + t1) >>> 0;
      d = c; c = b; b = a; a = (t1 + t2) >>> 0;
    }
    h[0] = (h[0] + a) >>> 0; h[1] = (h[1] + b) >>> 0; h[2] = (h[2] + c) >>> 0; h[3] = (h[3] + d) >>> 0;
    h[4] = (h[4] + e) >>> 0; h[5] = (h[5] + f) >>> 0; h[6] = (h[6] + g) >>> 0; h[7] = (h[7] + hh) >>> 0;
  }
  return Array.from(h, (v) => v.toString(16).padStart(8, "0")).join("");
}

async function computeSha256Hex(uint8Bytes) {
  if (globalThis.crypto?.subtle) {
    const digest = await globalThis.crypto.subtle.digest("SHA-256", uint8Bytes);
    return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
  }
  if (globalThis.process?.versions?.node) {
    const { createHash } = await import("node:crypto");
    return createHash("sha256").update(uint8Bytes).digest("hex");
  }
  return sha256FallbackHex(uint8Bytes);
}

function nowMs() {
  return typeof performance !== "undefined" && typeof performance.now === "function"
    ? performance.now()
    : Date.now();
}

export function evaluateNetworkPolicy(connectionInfo = {}) {
  const saveData = Boolean(connectionInfo.saveData);
  const effectiveType = String(connectionInfo.effectiveType || "4g").toLowerCase();
  const rtt = Number(connectionInfo.rtt ?? 50);
  const downlink = Number(connectionInfo.downlink ?? 10);

  if (saveData) {
    return { allowSpeculativePrefetch: false, mode: "save_data", reason: "save_data_enabled" };
  }
  if (effectiveType === "slow-2g" || effectiveType === "2g" || rtt >= 450 || downlink < 0.4) {
    return { allowSpeculativePrefetch: false, mode: "weak_network", reason: `weak_network_${effectiveType}_rtt_${rtt}` };
  }
  return { allowSpeculativePrefetch: true, mode: "normal_broadband", reason: "network_healthy" };
}

export function classifyNetworkFailure({ status = 200, contentType = "", kind = "js_island" }) {
  if (status === 403) {
    return { code: "KW_P2_AUTH_FORBIDDEN_403", retryable: false };
  }
  if (status === 404) {
    return { code: "KW_P2_NOT_FOUND_404", retryable: true };
  }
  const normalizedMime = String(contentType || "").split(";")[0].trim().toLowerCase();
  if (kind === "wasm_compute") {
    if (normalizedMime && normalizedMime !== "application/wasm") {
      return { code: "KW_P2_MIME_MISMATCH", retryable: false };
    }
  } else if (normalizedMime) {
    const validJsMimes = new Set([
      "text/javascript",
      "application/javascript",
      "application/ecmascript",
      "text/ecmascript",
    ]);
    if (!validJsMimes.has(normalizedMime)) {
      return { code: "KW_P2_MIME_MISMATCH", retryable: false };
    }
  }
  return null;
}

function percentile(sortedValues, p) {
  if (sortedValues.length === 0) return null;
  const idx = Math.min(sortedValues.length - 1, Math.max(0, Math.ceil((p / 100) * sortedValues.length) - 1));
  return Number(sortedValues[idx].toFixed(3));
}

export function createDependencyAwarePrefetchRuntime(manifest, options = {}) {
  validateHybridManifest(manifest, options.expected || {});
  const fetchResource = options.fetchResource;
  if (typeof fetchResource !== "function") {
    throw new KovaPrefetchLoadError("KW_P2_HOST_FETCH_MISSING", "root", "options.fetchResource(relPath, opts) is required");
  }

  const budget = {
    maxConcurrentLoads: options.budget?.maxConcurrentLoads ?? manifest.prefetch_policy?.max_total_concurrency ?? 4,
    maxPrefetchConcurrency: options.budget?.maxPrefetchConcurrency ?? manifest.prefetch_policy?.max_prefetch_concurrency ?? 2,
    maxPrefetchGzipBytes: options.budget?.maxPrefetchGzipBytes ?? manifest.prefetch_policy?.max_prefetch_gzip_bytes ?? 32768,
    requireLcpSettledForVisible: options.budget?.requireLcpSettledForVisible ?? manifest.prefetch_policy?.require_lcp_settled_for_visible ?? true,
    maxTransientRetries: options.budget?.maxTransientRetries ?? 1,
  };
  if (!Number.isSafeInteger(budget.maxConcurrentLoads) || budget.maxConcurrentLoads < 1) {
    throw new KovaPrefetchLoadError("KW_P2_INVALID_BUDGET", "root", "maxConcurrentLoads must be positive");
  }
  for (const key of ["maxPrefetchConcurrency", "maxPrefetchGzipBytes", "maxTransientRetries"]) {
    if (!Number.isSafeInteger(budget[key]) || budget[key] < 0) {
      throw new KovaPrefetchLoadError("KW_P2_INVALID_BUDGET", "root", `${key} must be a nonnegative integer`);
    }
  }

  const runtimeId = ++nextRuntimeId;
  const hostCapabilities = new Set(options.hostCapabilities || ["wasm_mvp", "esm_dynamic_import"]);
  let getConnectionInfo = options.getConnectionInfo || (() => globalThis.navigator?.connection || {});
  let lcpSettled = Boolean(options.initialLcpSettled ?? false);
  let activeRouteEpoch = Number(options.initialRouteEpoch ?? 1);

  const instanceCache = new Map(); // partitionId -> per-instance instantiated exports & isolated memory
  const inflightInstance = new Map(); // partitionId -> Promise
  const handleTable = new GenerationHandleTable(options.instanceSeed ?? 1);

  // Concurrency semaphores & prefetch controllers
  let activeTotalFetches = 0;
  let activePrefetchFetches = 0;
  let peakTotalConcurrency = 0;
  let peakPrefetchConcurrency = 0;
  let usedPrefetchGzipBytes = 0;
  const completedPrefetchPartitions = new Set();
  const activePrefetchReservations = new Map(); // partitionId -> Set<symbol>
  const demandWaitQueue = [];
  const prefetchWaitQueue = [];
  const routeAbortControllers = new Map(); // routeEpoch -> Set<AbortController>
  const pendingPostLcpVisible = [];

  const telemetry = {
    buildId: manifest.build_id,
    networkFetches: 0,
    coalescedSingleflightHits: 0,
    compiledCacheHits: 0,
    prefetchAdmitted: [],
    prefetchRejected: [],
    abortedPrefetches: 0,
    retryEvents: [],
    fallbacksActivated: [],
    phaseTimings: {},
    firstActionSamplesMs: [],
    errors: [],
  };

  function drainWaitQueues() {
    // Always drain foreground demand queue before background speculative prefetches!
    while (demandWaitQueue.length > 0 && activeTotalFetches < budget.maxConcurrentLoads) {
      const next = demandWaitQueue.shift();
      if (next.cancelled || next.settled) continue;
      next.settled = true;
      next.cleanupAbort?.();
      activeTotalFetches += 1;
      peakTotalConcurrency = Math.max(peakTotalConcurrency, activeTotalFetches);
      next.resolve({ isPrefetch: false, released: false });
    }
    while (
      prefetchWaitQueue.length > 0 &&
      activeTotalFetches < budget.maxConcurrentLoads &&
      activePrefetchFetches < budget.maxPrefetchConcurrency
    ) {
      const next = prefetchWaitQueue.shift();
      if (next.cancelled || next.settled) continue;
      next.settled = true;
      next.cleanupAbort?.();
      activeTotalFetches += 1;
      activePrefetchFetches += 1;
      peakTotalConcurrency = Math.max(peakTotalConcurrency, activeTotalFetches);
      peakPrefetchConcurrency = Math.max(peakPrefetchConcurrency, activePrefetchFetches);
      next.resolve({ isPrefetch: true, released: false });
    }
  }

  function promoteWaitEntry(entry) {
    if (!entry || entry.settled || entry.cancelled || !entry.isPrefetch) {
      return false;
    }
    const idx = prefetchWaitQueue.indexOf(entry);
    if (idx !== -1) {
      prefetchWaitQueue.splice(idx, 1);
    }
    entry.isPrefetch = false;
    if (activeTotalFetches < budget.maxConcurrentLoads) {
      entry.settled = true;
      entry.cleanupAbort?.();
      activeTotalFetches += 1;
      peakTotalConcurrency = Math.max(peakTotalConcurrency, activeTotalFetches);
      entry.resolve({ isPrefetch: false, released: false });
      return true;
    }
    demandWaitQueue.push(entry);
    return true;
  }

  function acquireSlot(isPrefetch, signal, onWaitEntry = null) {
    const canRunNow = () => {
      if (activeTotalFetches >= budget.maxConcurrentLoads) return false;
      if (isPrefetch && activePrefetchFetches >= budget.maxPrefetchConcurrency) return false;
      return true;
    };
    if (canRunNow()) {
      activeTotalFetches += 1;
      if (isPrefetch) activePrefetchFetches += 1;
      peakTotalConcurrency = Math.max(peakTotalConcurrency, activeTotalFetches);
      peakPrefetchConcurrency = Math.max(peakPrefetchConcurrency, activePrefetchFetches);
      return Promise.resolve({ isPrefetch, released: false });
    }
    return new Promise((resolve, reject) => {
      if (signal?.aborted) {
        reject(new KovaPrefetchLoadError("KW_P2_ROUTE_PREFETCH_ABORTED", "queue", "aborted while queued"));
        return;
      }
      const entry = {
        isPrefetch,
        resolve,
        reject,
        cancelled: false,
        settled: false,
        cleanupAbort: null,
      };
      if (signal) {
        const onQueueAbort = () => {
          if (entry.settled || entry.cancelled) return;
          entry.cancelled = true;
          entry.settled = true;
          const q = entry.isPrefetch ? prefetchWaitQueue : demandWaitQueue;
          const idx = q.indexOf(entry);
          if (idx !== -1) q.splice(idx, 1);
          reject(new KovaPrefetchLoadError("KW_P2_ROUTE_PREFETCH_ABORTED", "queue", "aborted while queued"));
        };
        signal.addEventListener("abort", onQueueAbort, { once: true });
        entry.cleanupAbort = () => signal.removeEventListener("abort", onQueueAbort);
      }
      if (isPrefetch) {
        prefetchWaitQueue.push(entry);
      } else {
        demandWaitQueue.push(entry);
      }
      if (typeof onWaitEntry === "function") {
        onWaitEntry(entry);
      }
    });
  }

  function releaseSlot(slot) {
    if (!slot || slot.released) return;
    slot.released = true;
    activeTotalFetches = Math.max(0, activeTotalFetches - 1);
    if (slot.isPrefetch) {
      activePrefetchFetches = Math.max(0, activePrefetchFetches - 1);
    }
    drainWaitQueues();
  }

  function topologicalClosure(targetId) {
    const ordered = [];
    const visited = new Set();
    const visiting = new Set();
    function dfs(pid) {
      if (visited.has(pid)) return;
      if (visiting.has(pid)) {
        throw new KovaPrefetchLoadError("KW_P2_DEPENDENCY_CYCLE", pid, "dependency cycle in manifest");
      }
      const spec = manifest.partitions?.[pid];
      if (!spec) {
        throw new KovaPrefetchLoadError("KW_P2_UNKNOWN_PARTITION", pid, "partition missing from manifest");
      }
      visiting.add(pid);
      for (const dep of spec.depends_on || []) {
        dfs(dep);
      }
      visiting.delete(pid);
      visited.add(pid);
      ordered.push(pid);
    }
    dfs(targetId);
    return ordered;
  }

  async function fetchAndCompileArtifact(partitionId, { isPrefetch = false, signal = null } = {}) {
    const spec = manifest.partitions[partitionId];
    const cacheKey = `${manifest.build_id}:${partitionId}:${spec.sha256}`;

    if (signal?.aborted) {
      throw new KovaPrefetchLoadError("KW_P2_ROUTE_PREFETCH_ABORTED", partitionId, "aborted before load");
    }

    // Check required capabilities BEFORE network fetch so unsupported Wasm features fail/fallback fast!
    for (const reqCap of spec.required_capabilities || []) {
      if (!hostCapabilities.has(reqCap)) {
        throw new KovaPrefetchLoadError(
          "KW_P2_CAPABILITY_UNSUPPORTED",
          partitionId,
          `host lacks required capability '${reqCap}'`
        );
      }
    }

    if (SHARED_COMPILED_CACHE.has(cacheKey)) {
      telemetry.compiledCacheHits += 1;
      return { ...SHARED_COMPILED_CACHE.get(cacheKey), fetchMs: 0, compileMs: 0, fromCache: true };
    }

    const attachWaiter = (record) => {
      if (!isPrefetch) {
        record.promoteToDemand();
        return record.promise;
      }
      record.activePrefetchWaiters += 1;
      if (!signal) {
        return record.promise;
      }
      return new Promise((resolve, reject) => {
        let settled = false;
        const cleanup = () => {
          signal.removeEventListener("abort", onLocalAbort);
        };
        const onLocalAbort = () => {
          if (settled) return;
          settled = true;
          cleanup();
          record.activePrefetchWaiters = Math.max(0, record.activePrefetchWaiters - 1);
          if (record.activePrefetchWaiters === 0 && !record.promotedToDemand) {
            record.controller?.abort();
          }
          telemetry.abortedPrefetches += 1;
          reject(
            new KovaPrefetchLoadError(
              "KW_P2_ROUTE_PREFETCH_ABORTED",
              partitionId,
              "aborted by route change"
            )
          );
        };
        if (signal.aborted) {
          onLocalAbort();
          return;
        }
        signal.addEventListener("abort", onLocalAbort, { once: true });
        record.promise.then(
          (val) => {
            if (settled) return;
            settled = true;
            cleanup();
            resolve(val);
          },
          (err) => {
            if (settled) return;
            settled = true;
            cleanup();
            reject(err);
          }
        );
      });
    };

    // If a foreground demand arrives while a prefetch singleflight is running or queued,
    // join and promote it if not aborted.
    if (SHARED_SINGLEFLIGHT_COMPILE.has(cacheKey)) {
      const existing = SHARED_SINGLEFLIGHT_COMPILE.get(cacheKey);
      if (!existing.signal?.aborted) {
        telemetry.coalescedSingleflightHits += 1;
        return attachWaiter(existing);
      }
    }

    const controller = isPrefetch && signal ? new AbortController() : null;
    const flightRecord = {
      controller,
      signal: controller?.signal ?? null,
      promotedToDemand: !isPrefetch,
      activePrefetchWaiters: 0,
      waitEntry: null,
      promise: null,
      promoteToDemand() {
        if (this.promotedToDemand) return;
        this.promotedToDemand = true;
        if (this.waitEntry) {
          promoteWaitEntry(this.waitEntry);
        }
      },
    };
    const runFetchCompile = async () => {
      let attempt = 0;
      const maxAttempts = 1 + budget.maxTransientRetries;

      while (attempt < maxAttempts) {
        attempt += 1;
        const effectiveSignal = controller?.signal ?? null;
        const speculativeSlot = isPrefetch && !flightRecord.promotedToDemand;
        let slot = null;
        let fetchMs = 0;
        let compileMs = 0;
        try {
          slot = await acquireSlot(speculativeSlot, effectiveSignal, (entry) => {
            flightRecord.waitEntry = entry;
          });
          flightRecord.waitEntry = null;
          if (effectiveSignal?.aborted) {
            throw new KovaPrefetchLoadError("KW_P2_ROUTE_PREFETCH_ABORTED", partitionId, "aborted before fetch");
          }
          const tFetch0 = nowMs();
          telemetry.networkFetches += 1;
          const resp = await fetchResource(spec.asset_rel_path, {
            signal: effectiveSignal,
            attempt,
            buildId: manifest.build_id,
            partitionId,
          });
          fetchMs = nowMs() - tFetch0;

          if (effectiveSignal?.aborted) {
            throw new KovaPrefetchLoadError("KW_P2_ROUTE_PREFETCH_ABORTED", partitionId, "aborted after fetch");
          }

          const httpCheck = classifyNetworkFailure({
            status: resp.status ?? 200,
            contentType: resp.contentType ?? "",
            kind: spec.kind,
          });
          if (httpCheck) {
            if (httpCheck.retryable && attempt < maxAttempts) {
              telemetry.retryEvents.push({ partitionId, attempt, reason: httpCheck.code });
              continue;
            }
            throw new KovaPrefetchLoadError(
              httpCheck.code,
              partitionId,
              `status=${resp.status ?? 200} contentType=${resp.contentType || "none"}`,
              { attempts: attempt, httpStatus: resp.status ?? 200 }
            );
          }

          const bytes = new Uint8Array(resp.bytes instanceof Uint8Array ? resp.bytes : new Uint8Array(resp.bytes));
          const actualSha = await computeSha256Hex(bytes);
          if (actualSha !== spec.sha256) {
            if (attempt < maxAttempts) {
              telemetry.retryEvents.push({ partitionId, attempt, reason: "KW_P2_CORRUPTED_BYTES_SHA256" });
              continue;
            }
            throw new KovaPrefetchLoadError(
              "KW_P2_CORRUPTED_BYTES",
              partitionId,
              `sha256 mismatch expected=${spec.sha256.slice(0, 12)} actual=${actualSha.slice(0, 12)}`,
              { attempts: attempt }
            );
          }

          const tComp0 = nowMs();
          let compiledArtifact;
          if (spec.kind === "wasm_compute") {
            try {
              const wasmModule = await WebAssembly.compile(bytes);
              compiledArtifact = { kind: "wasm_compute", wasmModule, rawBytes: bytes };
            } catch (compErr) {
              if (attempt < maxAttempts) {
                telemetry.retryEvents.push({ partitionId, attempt, reason: "KW_P2_CORRUPTED_BYTES_WASM" });
                continue;
              }
              throw new KovaPrefetchLoadError(
                "KW_P2_CORRUPTED_BYTES",
                partitionId,
                `WebAssembly.compile failed: ${compErr.message}`,
                { attempts: attempt }
              );
            }
          } else {
            compiledArtifact = { kind: spec.kind, rawBytes: bytes };
          }
          compileMs = nowMs() - tComp0;

          if (effectiveSignal?.aborted) {
            throw new KovaPrefetchLoadError("KW_P2_ROUTE_PREFETCH_ABORTED", partitionId, "aborted before publishing");
          }
          SHARED_COMPILED_CACHE.set(cacheKey, compiledArtifact);
          return { ...compiledArtifact, fetchMs, compileMs, fromCache: false };
        } catch (err) {
          flightRecord.waitEntry = null;
          if (err?.name === "AbortError" || err?.code === "KW_P2_ROUTE_PREFETCH_ABORTED") {
            if (!controller?.signal?.aborted) {
              telemetry.abortedPrefetches += 1;
            }
            throw new KovaPrefetchLoadError("KW_P2_ROUTE_PREFETCH_ABORTED", partitionId, err.message || "aborted");
          }
          throw err;
        } finally {
          if (slot) {
            releaseSlot(slot);
          }
        }
      }
      throw new KovaPrefetchLoadError("KW_P2_LOAD_EXHAUSTED", partitionId, "exhausted retry budget");
    };

    flightRecord.promise = runFetchCompile().finally(() => {
      if (SHARED_SINGLEFLIGHT_COMPILE.get(cacheKey) === flightRecord) {
        SHARED_SINGLEFLIGHT_COMPILE.delete(cacheKey);
      }
    });
    SHARED_SINGLEFLIGHT_COMPILE.set(cacheKey, flightRecord);
    return attachWaiter(flightRecord);
  }

  async function importPartitionModule(spec, bytes) {
    if (typeof options.importJsModule === "function") {
      return options.importJsModule(spec.asset_rel_path, bytes.slice(), manifest.build_id);
    }
    if (globalThis.process?.versions?.node) {
      const b64 = Buffer.from(bytes).toString("base64");
      return import(`data:text/javascript;base64,${b64}#${runtimeId}-${encodeURIComponent(spec.partition_id)}`);
    }
    const blobUrl = URL.createObjectURL(new Blob([bytes], { type: "text/javascript" }));
    try {
      return await import(blobUrl);
    } finally {
      URL.revokeObjectURL(blobUrl);
    }
  }

  async function instantiateForThisRuntime(partitionId, { isPrefetch = false, signal = null } = {}) {
    if (instanceCache.has(partitionId)) {
      return instanceCache.get(partitionId);
    }
    if (inflightInstance.has(partitionId)) {
      telemetry.coalescedSingleflightHits += 1;
      return inflightInstance.get(partitionId);
    }

    const p = (async () => {
      const spec = manifest.partitions?.[partitionId];
      if (!spec) {
        throw new KovaPrefetchLoadError("KW_P2_UNKNOWN_PARTITION", partitionId, "not in manifest");
      }
      for (const depId of spec.depends_on || []) {
        await instantiateForThisRuntime(depId, { isPrefetch, signal });
      }

      const tryPrimary = async () => {
        const compiled = await fetchAndCompileArtifact(partitionId, { isPrefetch, signal });
        const tInst0 = nowMs();
        let exportsObj;
        let wasmMemory = null;
        if (compiled.kind === "wasm_compute") {
          wasmMemory = new WebAssembly.Memory({ initial: 1, maximum: 16 });
          const inst = await WebAssembly.instantiate(compiled.wasmModule, {
            env: { memory: wasmMemory, ...(options.wasmHostImports || {}) },
          });
          exportsObj = inst.exports;
        } else {
          const namespace = await importPartitionModule({ ...spec, partition_id: partitionId }, compiled.rawBytes);
          if (typeof namespace.createPartitionInstance === "function") {
            exportsObj = namespace.createPartitionInstance({
              buildId: manifest.build_id,
              instanceId: options.instanceId || "default",
            });
          } else {
            exportsObj = namespace;
          }
        }
        const instantiateMs = nowMs() - tInst0;
        const timing = {
          fetch_ms: Number(compiled.fetchMs.toFixed(3)),
          compile_ms: Number(compiled.compileMs.toFixed(3)),
          instantiate_ms: Number(instantiateMs.toFixed(3)),
          total_ms: Number((compiled.fetchMs + compiled.compileMs + instantiateMs).toFixed(3)),
          usedFallback: false,
        };
        telemetry.phaseTimings[partitionId] = timing;
        return { kind: spec.kind, exports: exportsObj, wasmMemory, partitionId, usedFallback: false, timing };
      };

      try {
        const res = await tryPrimary();
        instanceCache.set(partitionId, res);
        return res;
      } catch (primaryErr) {
        telemetry.errors.push({ partitionId, code: primaryErr.code || "UNKNOWN", message: primaryErr.message });
        const fallbackAllowedByError =
          primaryErr.code === "KW_P2_CAPABILITY_UNSUPPORTED" ||
          primaryErr.code === "KW_P2_MIME_MISMATCH" ||
          primaryErr.code === "KW_P2_CORRUPTED_BYTES";
        if (spec.kind === "wasm_compute" && spec.fallback_js_partition && fallbackAllowedByError) {
          if (!spec.fallback_verified_equivalent) {
            throw new KovaPrefetchLoadError(
              "KW_P2_UNVERIFIED_FALLBACK_REJECTED",
              partitionId,
              "fallback_js_partition is not verified_equivalent"
            );
          }
          const fb = await instantiateForThisRuntime(spec.fallback_js_partition, { isPrefetch, signal });
          const prevTiming = telemetry.phaseTimings[spec.fallback_js_partition] || {
            fetch_ms: 0,
            compile_ms: 0,
            instantiate_ms: 0,
          };
          const fbTiming = { ...prevTiming, usedFallback: true };
          telemetry.phaseTimings[partitionId] = fbTiming;
          telemetry.fallbacksActivated.push({
            from: partitionId,
            to: spec.fallback_js_partition,
            reason: primaryErr.code,
          });
          const wrapped = {
            kind: "js_fallback",
            exports: fb.exports,
            wasmMemory: null,
            partitionId,
            usedFallback: true,
            timing: fbTiming,
          };
          instanceCache.set(partitionId, wrapped);
          return wrapped;
        }
        throw primaryErr;
      }
    })().finally(() => {
      inflightInstance.delete(partitionId);
    });

    inflightInstance.set(partitionId, p);
    return p;
  }

  async function bootRequiredHandlers() {
    const eagerTargets = Object.entries(manifest.partitions || {})
      .filter(([, s]) => s.preload_tier === "boot" || s.activation_hint === "eager_handler")
      .map(([id]) => id);
    const out = [];
    for (const pid of eagerTargets) {
      out.push(await instantiateForThisRuntime(pid, { isPrefetch: false }));
    }
    return out;
  }

  function markLcpSettled() {
    lcpSettled = true;
    while (pendingPostLcpVisible.length > 0) {
      const deferred = pendingPostLcpVisible.shift();
      if (deferred.routeEpoch === activeRouteEpoch) {
        schedulePrefetch(deferred.partitionId, { trigger: "visible", routeEpoch: deferred.routeEpoch }).catch(() => {});
      }
    }
  }

  async function schedulePrefetch(partitionId, { trigger = "visible", routeEpoch = activeRouteEpoch } = {}) {
    if (budget.maxPrefetchConcurrency === 0) {
      return { admitted: false, reason: "prefetch_disabled" };
    }
    if (routeEpoch !== activeRouteEpoch) {
      telemetry.prefetchRejected.push({ partitionId, trigger, reason: "stale_route_epoch" });
      return { admitted: false, reason: "stale_route_epoch" };
    }
    const net = evaluateNetworkPolicy(getConnectionInfo());
    if (!net.allowSpeculativePrefetch) {
      telemetry.prefetchRejected.push({ partitionId, trigger, reason: net.reason });
      return { admitted: false, reason: net.reason };
    }
    if (trigger === "visible" && budget.requireLcpSettledForVisible && !lcpSettled) {
      pendingPostLcpVisible.push({ partitionId, routeEpoch });
      telemetry.prefetchRejected.push({ partitionId, trigger, reason: "deferred_until_lcp_settled" });
      return { admitted: false, reason: "deferred_until_lcp_settled" };
    }

    const partitionGzipBytes = (pid) => Number(manifest.partitions[pid]?.gzip_bytes || 0);
    const closure = topologicalClosure(partitionId);
    const newlyReserved = [];
    const sharedReserved = [];
    for (const pid of closure) {
      if (instanceCache.has(pid) || completedPrefetchPartitions.has(pid)) {
        continue;
      }
      if (activePrefetchReservations.has(pid)) {
        sharedReserved.push(pid);
      } else {
        newlyReserved.push(pid);
      }
    }
    const deltaGzip = newlyReserved.reduce((sum, pid) => sum + partitionGzipBytes(pid), 0);

    if (usedPrefetchGzipBytes + deltaGzip > budget.maxPrefetchGzipBytes) {
      telemetry.prefetchRejected.push({
        partitionId,
        trigger,
        reason: "prefetch_byte_budget_exceeded",
        projectedGzipBytes: usedPrefetchGzipBytes + deltaGzip,
      });
      return { admitted: false, reason: "prefetch_byte_budget_exceeded" };
    }

    const reservationToken = Symbol(`prefetch:${routeEpoch}:${partitionId}`);
    const heldPartitions = new Set();
    usedPrefetchGzipBytes += deltaGzip;
    for (const pid of newlyReserved) {
      activePrefetchReservations.set(pid, new Set([reservationToken]));
      heldPartitions.add(pid);
    }
    for (const pid of sharedReserved) {
      activePrefetchReservations.get(pid).add(reservationToken);
      heldPartitions.add(pid);
    }
    telemetry.prefetchAdmitted.push({ partitionId, trigger, deltaGzip, totalPrefetchGzip: usedPrefetchGzipBytes });

    const completeReservation = (pid) => {
      if (!heldPartitions.has(pid)) return;
      heldPartitions.delete(pid);
      if (!completedPrefetchPartitions.has(pid)) {
        completedPrefetchPartitions.add(pid);
        activePrefetchReservations.delete(pid);
      }
    };

    const releaseReservation = (pid) => {
      if (completedPrefetchPartitions.has(pid)) return;
      const holders = activePrefetchReservations.get(pid);
      if (!holders) return;
      holders.delete(reservationToken);
      if (holders.size === 0) {
        activePrefetchReservations.delete(pid);
        usedPrefetchGzipBytes = Math.max(0, usedPrefetchGzipBytes - partitionGzipBytes(pid));
      }
    };

    const ctrl = new AbortController();
    if (!routeAbortControllers.has(routeEpoch)) {
      routeAbortControllers.set(routeEpoch, new Set());
    }
    routeAbortControllers.get(routeEpoch).add(ctrl);

    try {
      for (const pid of closure) {
        if (ctrl.signal.aborted) {
          return { admitted: false, reason: "aborted_by_route_change" };
        }
        await fetchAndCompileArtifact(pid, { isPrefetch: true, signal: ctrl.signal });
        completeReservation(pid);
      }
      if (ctrl.signal.aborted) {
        return { admitted: false, reason: "aborted_by_route_change" };
      }
      return { admitted: true, reason: "prefetched_ok", deltaGzip };
    } catch (err) {
      if (err?.code === "KW_P2_ROUTE_PREFETCH_ABORTED") {
        return { admitted: false, reason: "aborted_by_route_change" };
      }
      throw err;
    } finally {
      routeAbortControllers.get(routeEpoch)?.delete(ctrl);
      for (const pid of heldPartitions) {
        releaseReservation(pid);
      }
      heldPartitions.clear();
    }
  }

  function advanceRouteEpoch(nextEpoch) {
    const prevEpoch = activeRouteEpoch;
    activeRouteEpoch = nextEpoch;
    for (const [ep, set] of routeAbortControllers.entries()) {
      if (ep !== nextEpoch) {
        for (const ctrl of set) ctrl.abort();
        routeAbortControllers.delete(ep);
      }
    }
    return { prevEpoch, activeRouteEpoch };
  }

  async function dispatchInteraction(handlerId, payload, { inputModality = "pointer", routeEpoch = activeRouteEpoch } = {}) {
    const tAction0 = nowMs();
    const ensureCurrent = () => {
      if (routeEpoch !== activeRouteEpoch) {
        throw new KovaPrefetchLoadError("KW_P2_STALE_INTERACTION_EPOCH", handlerId, "interaction epoch superseded");
      }
    };
    ensureCurrent();
    const binding = manifest.handlers?.[handlerId];
    if (!binding) {
      throw new KovaPrefetchLoadError("KW_P2_MISSING_HANDLER", handlerId, `handler '${handlerId}' missing`);
    }
    const part = await instantiateForThisRuntime(binding.partition_id, { isPrefetch: false });
    ensureCurrent();
    const fn = part.exports?.[binding.export_name];
    if (typeof fn !== "function") {
      throw new KovaPrefetchLoadError("KW_P2_MISSING_EXPORT", binding.partition_id, `missing ${binding.export_name}`);
    }
    const value = await fn(payload, { inputModality, buildId: manifest.build_id });
    ensureCurrent();
    const completeMs = Number((nowMs() - tAction0).toFixed(3));
    telemetry.firstActionSamplesMs.push(completeMs);
    return { value, firstActionCompleteMs: completeMs, inputModality, usedFallback: part.usedFallback };
  }

  function invokeNoSuspend(partitionId, exportName, ...args) {
    const closure = topologicalClosure(partitionId);
    for (const pid of closure) {
      if (!instanceCache.has(pid)) {
        throw new KovaPrefetchLoadError(
          "KW_P2_NO_SUSPEND_NETWORK_BLOCKED",
          pid,
          `@no_suspend cannot wait on network or async instantiation for '${pid}'`
        );
      }
    }
    const part = instanceCache.get(partitionId);
    const fn = part.exports?.[exportName];
    if (typeof fn !== "function") {
      throw new KovaTrapError("missing_partition_export", `${partitionId}.${exportName}`);
    }
    const out = fn(...args);
    if (out && typeof out.then === "function") {
      Promise.resolve(out).catch(() => {});
      throw new KovaPrefetchLoadError(
        "KW_P2_NO_SUSPEND_RETURNED_PROMISE",
        partitionId,
        `export '${exportName}' returned a Promise inside @no_suspend`
      );
    }
    return out;
  }

  function getDiagnosticSummary() {
    const sortedSamples = [...telemetry.firstActionSamplesMs].sort((a, b) => a - b);
    return {
      buildId: manifest.build_id,
      peakTotalConcurrency,
      peakPrefetchConcurrency,
      usedPrefetchGzipBytes,
      maxPrefetchGzipBytes: budget.maxPrefetchGzipBytes,
      networkFetches: telemetry.networkFetches,
      coalescedSingleflightHits: telemetry.coalescedSingleflightHits,
      compiledCacheHits: telemetry.compiledCacheHits,
      abortedPrefetches: telemetry.abortedPrefetches,
      first_action_complete_p50_ms: percentile(sortedSamples, 50),
      first_action_complete_p95_ms: percentile(sortedSamples, 95),
      sampleCount: sortedSamples.length,
      phaseTimings: telemetry.phaseTimings,
      prefetchAdmitted: telemetry.prefetchAdmitted,
      prefetchRejected: telemetry.prefetchRejected,
      retryEvents: telemetry.retryEvents,
      fallbacksActivated: telemetry.fallbacksActivated,
    };
  }

  return {
    manifest,
    handleTable,
    telemetry,
    bootRequiredHandlers,
    markLcpSettled,
    schedulePrefetch,
    advanceRouteEpoch,
    dispatchInteraction,
    instantiatePartition: (pid) => instantiateForThisRuntime(pid, { isPrefetch: false }),
    invokeNoSuspend,
    isInstantiated: (pid) => instanceCache.has(pid),
    setConnectionInfoProvider: (fn) => {
      getConnectionInfo = fn;
    },
    getDiagnosticSummary,
  };
}
