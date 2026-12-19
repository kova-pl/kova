// SPDX-License-Identifier: Apache-2.0 OR MIT
import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";

import {
  createDependencyAwarePrefetchRuntime,
  resetSharedCompiledCacheForTests,
} from "../../runtime/wasm/loader/kova-prefetch-scheduler.mjs";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function makeJsAsset(label) {
  const code = `let n = 0; export function tag() { return ${JSON.stringify(label)}; } export function bump() { return ++n; }`;
  const bytes = new TextEncoder().encode(code);
  const sha256 = createHash("sha256").update(bytes).digest("hex");
  return { bytes, sha256 };
}

function makePartitionSpec(id, asset, { gzipBytes = 100, dependsOn = [] } = {}) {
  return {
    partition_id: id,
    kind: "js_island",
    preload_tier: "lazy",
    activation_hint: "intent",
    asset_rel_path: `${id}.mjs`,
    sha256: asset.sha256,
    gzip_bytes: gzipBytes,
    depends_on: dependsOn,
  };
}

function makeManifest(buildId, partitions) {
  return {
    schema: "kova-web-manifest.v1",
    profile_id: "web-portable-v1",
    abi_bridge_version: 1,
    build_id: buildId,
    partitions,
  };
}

function makeControlledFetcher(assetsByPath) {
  const started = new Map();
  const gates = new Map();
  const counts = {};
  const startOrder = [];

  function ensureStart(relPath) {
    if (!started.has(relPath)) started.set(relPath, deferred());
    return started.get(relPath);
  }

  function hold(relPath) {
    const g = deferred();
    gates.set(relPath, g);
    return g;
  }

  async function fetchResource(relPath, { signal }) {
    counts[relPath] = (counts[relPath] || 0) + 1;
    startOrder.push(relPath);
    ensureStart(relPath).resolve();

    const gate = gates.get(relPath);
    if (gate) {
      await new Promise((resolve, reject) => {
        if (signal?.aborted) {
          const e = new Error("aborted");
          e.name = "AbortError";
          reject(e);
          return;
        }
        const onAbort = () => {
          const e = new Error("aborted");
          e.name = "AbortError";
          reject(e);
        };
        signal?.addEventListener("abort", onAbort, { once: true });
        gate.promise.then(
          (val) => {
            signal?.removeEventListener("abort", onAbort);
            resolve(val);
          },
          (err) => {
            signal?.removeEventListener("abort", onAbort);
            reject(err);
          }
        );
      });
    }

    if (signal?.aborted) {
      const e = new Error("aborted");
      e.name = "AbortError";
      throw e;
    }
    const asset = assetsByPath[relPath];
    return { status: 200, contentType: "text/javascript", bytes: asset.bytes };
  }

  return {
    fetchResource,
    counts,
    startOrder,
    waitStarted: (relPath) => ensureStart(relPath).promise,
    hold,
  };
}

test("queued_prefetch_promotes_into_free_demand_slot", async () => {
  resetSharedCompiledCacheForTests();
  const a = makeJsAsset("A");
  const b = makeJsAsset("B");
  const manifest = makeManifest("r29-promote-free-slot", {
    partA: makePartitionSpec("partA", a),
    partB: makePartitionSpec("partB", b),
  });

  const fetcher = makeControlledFetcher({ "partA.mjs": a, "partB.mjs": b });
  const gateA = fetcher.hold("partA.mjs");
  const gateB = fetcher.hold("partB.mjs");

  const rt = createDependencyAwarePrefetchRuntime(manifest, {
    initialLcpSettled: true,
    fetchResource: fetcher.fetchResource,
    budget: { maxConcurrentLoads: 2, maxPrefetchConcurrency: 1, maxPrefetchGzipBytes: 1024 },
  });

  const prefA = rt.schedulePrefetch("partA", { trigger: "intent" });
  await fetcher.waitStarted("partA.mjs");

  // Prefetch concurrency is 1, so partB is queued in prefetchWaitQueue while total concurrency has 1 free slot.
  const prefB = rt.schedulePrefetch("partB", { trigger: "intent" });
  assert.equal(fetcher.counts["partB.mjs"] || 0, 0);

  // Foreground demand promotes queued partB into the free total concurrency slot immediately while partA is still blocked.
  const demandB = rt.instantiatePartition("partB");
  await fetcher.waitStarted("partB.mjs");
  assert.equal(fetcher.counts["partB.mjs"], 1);

  gateB.resolve();
  const modB = await demandB;
  assert.equal(modB.exports.tag(), "B");
  assert.equal((await prefB).admitted, true);

  gateA.resolve();
  assert.equal((await prefA).admitted, true);

  const summary = rt.getDiagnosticSummary();
  assert.equal(summary.peakTotalConcurrency, 2);
  assert.equal(summary.peakPrefetchConcurrency, 1);
  assert.deepEqual(fetcher.counts, { "partA.mjs": 1, "partB.mjs": 1 });
});

test("queued_demand_precedes_other_prefetches", async () => {
  resetSharedCompiledCacheForTests();
  const a = makeJsAsset("A");
  const b = makeJsAsset("B");
  const c = makeJsAsset("C");
  const manifest = makeManifest("r29-demand-precedes-prefetch", {
    partA: makePartitionSpec("partA", a),
    partB: makePartitionSpec("partB", b),
    partC: makePartitionSpec("partC", c),
  });

  const fetcher = makeControlledFetcher({ "partA.mjs": a, "partB.mjs": b, "partC.mjs": c });
  const gateA = fetcher.hold("partA.mjs");
  const gateB = fetcher.hold("partB.mjs");
  const gateC = fetcher.hold("partC.mjs");

  const rt = createDependencyAwarePrefetchRuntime(manifest, {
    initialLcpSettled: true,
    fetchResource: fetcher.fetchResource,
    budget: { maxConcurrentLoads: 1, maxPrefetchConcurrency: 1, maxPrefetchGzipBytes: 1024 },
  });

  const prefA = rt.schedulePrefetch("partA", { trigger: "intent" });
  await fetcher.waitStarted("partA.mjs");

  // Queue partB first, then partC behind it in prefetchWaitQueue.
  const prefB = rt.schedulePrefetch("partB", { trigger: "intent" });
  const prefC = rt.schedulePrefetch("partC", { trigger: "intent" });

  // Promote partC to foreground demand; since total concurrency (1) is full, partC moves to demandWaitQueue.
  const demandC = rt.instantiatePartition("partC");

  // Release partA -> demandWaitQueue (partC) must start BEFORE prefetchWaitQueue (partB).
  gateA.resolve();
  await fetcher.waitStarted("partC.mjs");
  assert.deepEqual(fetcher.startOrder, ["partA.mjs", "partC.mjs"]);
  assert.equal(fetcher.counts["partB.mjs"] || 0, 0);

  gateC.resolve();
  assert.equal((await demandC).exports.tag(), "C");
  await fetcher.waitStarted("partB.mjs");
  assert.deepEqual(fetcher.startOrder, ["partA.mjs", "partC.mjs", "partB.mjs"]);

  gateB.resolve();
  assert.equal((await prefA).admitted, true);
  assert.equal((await prefB).admitted, true);
  assert.equal((await prefC).admitted, true);
  assert.equal(rt.getDiagnosticSummary().peakTotalConcurrency, 1);
  assert.equal(rt.getDiagnosticSummary().peakPrefetchConcurrency, 1);
});

test("promoted_demand_survives_epoch_change", async () => {
  resetSharedCompiledCacheForTests();
  const a = makeJsAsset("A");
  const b = makeJsAsset("B");
  const manifest = makeManifest("r29-promoted-survives-epoch", {
    partA: makePartitionSpec("partA", a),
    partB: makePartitionSpec("partB", b),
  });

  const fetcher = makeControlledFetcher({ "partA.mjs": a, "partB.mjs": b });
  const gateA = fetcher.hold("partA.mjs");
  const gateB = fetcher.hold("partB.mjs");

  const rt = createDependencyAwarePrefetchRuntime(manifest, {
    initialLcpSettled: true,
    initialRouteEpoch: 1,
    fetchResource: fetcher.fetchResource,
    budget: { maxConcurrentLoads: 2, maxPrefetchConcurrency: 1, maxPrefetchGzipBytes: 1024 },
  });

  const prefA = rt.schedulePrefetch("partA", { trigger: "intent", routeEpoch: 1 });
  await fetcher.waitStarted("partA.mjs");

  const prefB = rt.schedulePrefetch("partB", { trigger: "intent", routeEpoch: 1 });
  const demandB = rt.instantiatePartition("partB");
  await fetcher.waitStarted("partB.mjs");

  // Advance route epoch while promoted partB is running and unpromoted partA is running.
  rt.advanceRouteEpoch(2);
  gateB.resolve();

  const modB = await demandB;
  assert.equal(modB.exports.tag(), "B");
  assert.equal((await prefB).reason, "aborted_by_route_change");
  assert.equal((await prefA).reason, "aborted_by_route_change");
  assert.deepEqual(fetcher.counts, { "partA.mjs": 1, "partB.mjs": 1 });
});

test("cross_runtime_demand_promotion", async () => {
  resetSharedCompiledCacheForTests();
  const a = makeJsAsset("A");
  const b = makeJsAsset("B");
  const c = makeJsAsset("C");
  const manifest = makeManifest("r29-cross-runtime-promote", {
    partA: makePartitionSpec("partA", a),
    partB: makePartitionSpec("partB", b),
    partC: makePartitionSpec("partC", c),
  });

  const fetcher1 = makeControlledFetcher({ "partA.mjs": a, "partB.mjs": b, "partC.mjs": c });
  const gateA = fetcher1.hold("partA.mjs");
  const gateB = fetcher1.hold("partB.mjs");

  const fetcher2 = makeControlledFetcher({ "partA.mjs": a, "partB.mjs": b, "partC.mjs": c });

  const rt1 = createDependencyAwarePrefetchRuntime(manifest, {
    instanceId: "rt-1",
    initialLcpSettled: true,
    fetchResource: fetcher1.fetchResource,
    budget: { maxConcurrentLoads: 2, maxPrefetchConcurrency: 1, maxPrefetchGzipBytes: 1024 },
  });
  const rt2 = createDependencyAwarePrefetchRuntime(manifest, {
    instanceId: "rt-2",
    initialLcpSettled: true,
    fetchResource: fetcher2.fetchResource,
    budget: { maxConcurrentLoads: 2, maxPrefetchConcurrency: 1, maxPrefetchGzipBytes: 1024 },
  });

  // rt1 occupies its single prefetch slot with partA and queues partB.
  const prefA = rt1.schedulePrefetch("partA", { trigger: "intent" });
  await fetcher1.waitStarted("partA.mjs");
  const prefB = rt1.schedulePrefetch("partB", { trigger: "intent" });
  assert.equal(fetcher1.counts["partB.mjs"] || 0, 0);

  // rt2 requests partB on demand -> joins shared singleflight and promotes partB in rt1's scheduler!
  const demandBFromRt2 = rt2.instantiatePartition("partB");
  await fetcher1.waitStarted("partB.mjs");
  assert.equal(fetcher1.counts["partB.mjs"], 1);
  assert.equal(fetcher2.counts["partB.mjs"] || 0, 0);

  gateB.resolve();
  const modB2 = await demandBFromRt2;
  assert.equal(modB2.exports.bump(), 1);
  assert.equal((await prefB).admitted, true);

  // rt1 instantiating partB gets an isolated instance from shared compiled cache with no extra fetch.
  const modB1 = await rt1.instantiatePartition("partB");
  assert.equal(modB1.exports.bump(), 1);
  assert.equal(modB2.exports.bump(), 2);

  gateA.resolve();
  assert.equal((await prefA).admitted, true);

  // Verify rt1's prefetch slot was accurately accounted and released so partC can prefetch cleanly.
  assert.equal((await rt1.schedulePrefetch("partC", { trigger: "intent" })).admitted, true);
  assert.equal(rt1.getDiagnosticSummary().peakTotalConcurrency, 2);
  assert.equal(rt1.getDiagnosticSummary().peakPrefetchConcurrency, 1);
  assert.equal(rt2.getDiagnosticSummary().peakTotalConcurrency, 0);
  assert.equal(rt2.telemetry.coalescedSingleflightHits, 1);
});
