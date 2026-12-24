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

test("abort_before_fetch_refunds_reservation", async () => {
  resetSharedCompiledCacheForTests();
  const a = makeJsAsset("A");
  const b = makeJsAsset("B");
  const c = makeJsAsset("C");
  const manifest = makeManifest("r29-abort-before-fetch", {
    partA: makePartitionSpec("partA", a, { gzipBytes: 100 }),
    partB: makePartitionSpec("partB", b, { gzipBytes: 150 }),
    partC: makePartitionSpec("partC", c, { gzipBytes: 150 }),
  });

  const fetcher = makeControlledFetcher({ "partA.mjs": a, "partB.mjs": b, "partC.mjs": c });
  const gateA = fetcher.hold("partA.mjs");

  const rt = createDependencyAwarePrefetchRuntime(manifest, {
    initialLcpSettled: true,
    initialRouteEpoch: 1,
    fetchResource: fetcher.fetchResource,
    budget: { maxConcurrentLoads: 2, maxPrefetchConcurrency: 1, maxPrefetchGzipBytes: 250 },
  });

  const prefA = rt.schedulePrefetch("partA", { trigger: "intent", routeEpoch: 1 });
  await fetcher.waitStarted("partA.mjs");

  // partB reserves 150B (total 250B) and waits in queue before fetch starts.
  const prefB = rt.schedulePrefetch("partB", { trigger: "intent", routeEpoch: 1 });
  assert.equal(fetcher.counts["partB.mjs"] || 0, 0);
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 250);

  // partC cannot fit while partA + partB hold 250B.
  const rejectedC = await rt.schedulePrefetch("partC", { trigger: "intent", routeEpoch: 1 });
  assert.equal(rejectedC.admitted, false);
  assert.equal(rejectedC.reason, "prefetch_byte_budget_exceeded");

  // Route change aborts both queued partB (before fetch) and in-flight partA.
  rt.advanceRouteEpoch(2);
  assert.equal((await prefB).reason, "aborted_by_route_change");
  assert.equal((await prefA).reason, "aborted_by_route_change");
  assert.equal(fetcher.counts["partB.mjs"] || 0, 0);
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 0);

  // Now partC fits cleanly under budget on epoch 2.
  const admittedC = await rt.schedulePrefetch("partC", { trigger: "intent", routeEpoch: 2 });
  assert.equal(admittedC.admitted, true);
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 150);
  gateA.resolve();
});

test("network_failure_refunds_reservation", async () => {
  resetSharedCompiledCacheForTests();
  const a = makeJsAsset("A");
  const b = makeJsAsset("B");
  const manifest = makeManifest("r29-network-failure-refund", {
    partA: makePartitionSpec("partA", a, { gzipBytes: 200 }),
    partB: makePartitionSpec("partB", b, { gzipBytes: 200 }),
  });

  let attemptsA = 0;
  const rt = createDependencyAwarePrefetchRuntime(manifest, {
    initialLcpSettled: true,
    budget: { maxConcurrentLoads: 2, maxPrefetchConcurrency: 2, maxPrefetchGzipBytes: 200, maxTransientRetries: 1 },
    async fetchResource(relPath) {
      if (relPath === "partA.mjs") {
        attemptsA += 1;
        return { status: 404, contentType: "text/plain", bytes: new Uint8Array() };
      }
      return { status: 200, contentType: "text/javascript", bytes: b.bytes };
    },
  });

  await assert.rejects(
    () => rt.schedulePrefetch("partA", { trigger: "intent" }),
    (err) => err.code === "KW_P2_NOT_FOUND_404" && err.attempts === 2
  );
  assert.equal(attemptsA, 2);
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 0);

  const resB = await rt.schedulePrefetch("partB", { trigger: "intent" });
  assert.equal(resB.admitted, true);
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 200);
});

test("partial_closure_failure_preserves_completed_dependency", async () => {
  resetSharedCompiledCacheForTests();
  const dep = makeJsAsset("DEP");
  const target = makeJsAsset("TARGET");
  const other = makeJsAsset("OTHER");
  const manifest = makeManifest("r29-partial-closure-failure", {
    dep: makePartitionSpec("dep", dep, { gzipBytes: 100 }),
    target: makePartitionSpec("target", target, { gzipBytes: 200, dependsOn: ["dep"] }),
    other: makePartitionSpec("other", other, { gzipBytes: 200 }),
  });

  const rt = createDependencyAwarePrefetchRuntime(manifest, {
    initialLcpSettled: true,
    budget: { maxConcurrentLoads: 2, maxPrefetchConcurrency: 2, maxPrefetchGzipBytes: 300, maxTransientRetries: 0 },
    async fetchResource(relPath) {
      if (relPath === "dep.mjs") {
        return { status: 200, contentType: "text/javascript", bytes: dep.bytes };
      }
      if (relPath === "target.mjs") {
        return { status: 403, contentType: "application/json", bytes: new Uint8Array() };
      }
      return { status: 200, contentType: "text/javascript", bytes: other.bytes };
    },
  });

  await assert.rejects(
    () => rt.schedulePrefetch("target", { trigger: "intent" }),
    (err) => err.code === "KW_P2_AUTH_FORBIDDEN_403"
  );

  // dep (100B) succeeded and must stay accounted; failed target (200B) must be refunded.
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 100);

  // Remaining budget is 200B, so other (200B) fits exactly.
  const resOther = await rt.schedulePrefetch("other", { trigger: "intent" });
  assert.equal(resOther.admitted, true);
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 300);
});

test("shared_dependency_reservation_is_counted_once", async () => {
  resetSharedCompiledCacheForTests();
  const dep = makeJsAsset("DEP");
  const a = makeJsAsset("A");
  const b = makeJsAsset("B");
  const manifest = makeManifest("r29-shared-dep-once", {
    dep: makePartitionSpec("dep", dep, { gzipBytes: 100 }),
    partA: makePartitionSpec("partA", a, { gzipBytes: 120, dependsOn: ["dep"] }),
    partB: makePartitionSpec("partB", b, { gzipBytes: 130, dependsOn: ["dep"] }),
  });

  const depStarted = deferred();
  const depGate = deferred();
  const aStarted = deferred();
  const aGate = deferred();
  const bStarted = deferred();
  const bGate = deferred();
  let failA = true;

  const rt = createDependencyAwarePrefetchRuntime(manifest, {
    initialLcpSettled: true,
    budget: { maxConcurrentLoads: 4, maxPrefetchConcurrency: 4, maxPrefetchGzipBytes: 350, maxTransientRetries: 0 },
    async fetchResource(relPath) {
      if (relPath === "dep.mjs") {
        depStarted.resolve();
        await depGate.promise;
        return { status: 200, contentType: "text/javascript", bytes: dep.bytes };
      }
      if (relPath === "partA.mjs") {
        aStarted.resolve();
        await aGate.promise;
        if (failA) {
          return { status: 403, contentType: "application/json", bytes: new Uint8Array() };
        }
        return { status: 200, contentType: "text/javascript", bytes: a.bytes };
      }
      if (relPath === "partB.mjs") {
        bStarted.resolve();
        await bGate.promise;
        return { status: 200, contentType: "text/javascript", bytes: b.bytes };
      }
      throw new Error(`unexpected asset ${relPath}`);
    },
  });

  // Both closures share dep (100B). Total budget is exactly 100 + 120 + 130 = 350B.
  const prefA = rt.schedulePrefetch("partA", { trigger: "intent" });
  await depStarted.promise;
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 220);

  const prefB = rt.schedulePrefetch("partB", { trigger: "intent" });
  // dep is counted once (100 + 120 + 130 = 350), not twice (450 would exceed 350).
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 350);

  // Release dep -> both partA and partB start; partA fails while partB succeeds.
  depGate.resolve();
  await Promise.all([aStarted.promise, bStarted.promise]);

  aGate.resolve();
  await assert.rejects(() => prefA, (err) => err.code === "KW_P2_AUTH_FORBIDDEN_403");
  // partA (120B) refunded; dep (100B) completed and partB (130B) still reserved -> 230B.
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 230);

  bGate.resolve();
  assert.equal((await prefB).admitted, true);
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 230);

  // Retry partA now that it succeeds -> charges 120B once more -> 350B total.
  failA = false;
  assert.equal((await rt.schedulePrefetch("partA", { trigger: "intent" })).admitted, true);
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 350);
});

test("old_epoch_cleanup_preserves_new_reservation", async () => {
  resetSharedCompiledCacheForTests();
  const p = makeJsAsset("P");
  const q = makeJsAsset("Q");
  const manifest = makeManifest("r29-old-epoch-preserves-new", {
    partP: makePartitionSpec("partP", p, { gzipBytes: 150 }),
    partQ: makePartitionSpec("partQ", q, { gzipBytes: 150 }),
  });

  const firstStarted = deferred();
  const firstReleaseAfterAbort = deferred();
  const secondStarted = deferred();
  const secondRelease = deferred();
  let callNum = 0;

  const rt = createDependencyAwarePrefetchRuntime(manifest, {
    initialLcpSettled: true,
    initialRouteEpoch: 1,
    budget: { maxConcurrentLoads: 2, maxPrefetchConcurrency: 2, maxPrefetchGzipBytes: 200, maxTransientRetries: 0 },
    async fetchResource(relPath, { signal }) {
      if (relPath === "partP.mjs") {
        callNum += 1;
        if (callNum === 1) {
          firstStarted.resolve();
          // Intentionally delay rejection after abort until epoch 2 has already reserved partP.
          await firstReleaseAfterAbort.promise;
          const e = new Error("aborted");
          e.name = "AbortError";
          throw e;
        }
        secondStarted.resolve();
        await secondRelease.promise;
        assert.ok(!signal?.aborted);
        return { status: 200, contentType: "text/javascript", bytes: p.bytes };
      }
      return { status: 200, contentType: "text/javascript", bytes: q.bytes };
    },
  });

  const oldPrefetch = rt.schedulePrefetch("partP", { trigger: "intent", routeEpoch: 1 });
  await firstStarted.promise;
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 150);

  // Switch to epoch 2 and immediately re-request partP BEFORE old epoch cleanup runs.
  rt.advanceRouteEpoch(2);
  const newPrefetch = rt.schedulePrefetch("partP", { trigger: "intent", routeEpoch: 2 });
  await secondStarted.promise;
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 150);

  // Now let the old epoch reject and run its finally cleanup.
  firstReleaseAfterAbort.resolve();
  assert.equal((await oldPrefetch).reason, "aborted_by_route_change");

  // Old epoch cleanup MUST NOT revoke epoch 2's active reservation of 150B!
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 150);

  // Because 150B is still reserved by epoch 2, partQ (150B) must NOT fit inside 200B budget.
  const overBudgetQ = await rt.schedulePrefetch("partQ", { trigger: "intent", routeEpoch: 2 });
  assert.equal(overBudgetQ.admitted, false);
  assert.equal(overBudgetQ.reason, "prefetch_byte_budget_exceeded");

  // Completing epoch 2's prefetch keeps partP permanently accounted at 150B.
  secondRelease.resolve();
  assert.equal((await newPrefetch).admitted, true);
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 150);
});

test("aborted_partition_can_retry", async () => {
  resetSharedCompiledCacheForTests();
  const p = makeJsAsset("P");
  const manifest = makeManifest("r29-aborted-can-retry", {
    partP: makePartitionSpec("partP", p, { gzipBytes: 180 }),
  });

  const fetcher = makeControlledFetcher({ "partP.mjs": p });
  const gate1 = fetcher.hold("partP.mjs");

  const rt = createDependencyAwarePrefetchRuntime(manifest, {
    initialLcpSettled: true,
    initialRouteEpoch: 1,
    fetchResource: fetcher.fetchResource,
    budget: { maxConcurrentLoads: 2, maxPrefetchConcurrency: 2, maxPrefetchGzipBytes: 200 },
  });

  const firstAttempt = rt.schedulePrefetch("partP", { trigger: "intent", routeEpoch: 1 });
  await fetcher.waitStarted("partP.mjs");
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 180);

  rt.advanceRouteEpoch(2);
  assert.equal((await firstAttempt).reason, "aborted_by_route_change");
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 0);

  // Retry on epoch 2 succeeds and accounts 180B accurately.
  gate1.resolve();
  const retryAttempt = await rt.schedulePrefetch("partP", { trigger: "intent", routeEpoch: 2 });
  assert.equal(retryAttempt.admitted, true);
  assert.equal(retryAttempt.deltaGzip, 180);
  assert.equal(rt.getDiagnosticSummary().usedPrefetchGzipBytes, 180);
  assert.equal(fetcher.counts["partP.mjs"], 2);
});

test("shared_singleflight_isolates_route_abort_across_runtimes", async () => {
  resetSharedCompiledCacheForTests();
  const shared = makeJsAsset("SHARED");
  const manifest = makeManifest("r29-shared-abort-iso", {
    pShared: makePartitionSpec("pShared", shared),
  });

  const fetcherA = makeControlledFetcher({ "pShared.mjs": shared });
  const gate = fetcherA.hold("pShared.mjs");
  const fetcherB = makeControlledFetcher({ "pShared.mjs": shared });

  const rtA = createDependencyAwarePrefetchRuntime(manifest, {
    instanceId: "rt-A",
    initialLcpSettled: true,
    initialRouteEpoch: 1,
    fetchResource: fetcherA.fetchResource,
  });
  const rtB = createDependencyAwarePrefetchRuntime(manifest, {
    instanceId: "rt-B",
    initialLcpSettled: true,
    initialRouteEpoch: 1,
    fetchResource: fetcherB.fetchResource,
  });

  const prefA = rtA.schedulePrefetch("pShared", { trigger: "intent", routeEpoch: 1 });
  await fetcherA.waitStarted("pShared.mjs");
  const prefB = rtB.schedulePrefetch("pShared", { trigger: "intent", routeEpoch: 1 });

  // Only rtA navigates: rtA must abort immediately, while rtB continues and completes on the shared fetch.
  rtA.advanceRouteEpoch(2);
  const resA = await prefA;
  assert.equal(resA.admitted, false);
  assert.equal(resA.reason, "aborted_by_route_change");
  assert.equal(rtA.telemetry.abortedPrefetches, 1);

  gate.resolve();
  const resB = await prefB;
  assert.equal(resB.admitted, true);
  assert.equal(rtB.telemetry.abortedPrefetches, 0);
  assert.equal(fetcherA.counts["pShared.mjs"], 1);
  assert.equal(fetcherB.counts["pShared.mjs"] || 0, 0);
});

test("shared_singleflight_aborts_underlying_fetch_when_all_waiters_navigate", async () => {
  resetSharedCompiledCacheForTests();
  const shared = makeJsAsset("SHARED2");
  const manifest = makeManifest("r29-shared-abort-all", {
    pShared: makePartitionSpec("pShared", shared),
  });

  let capturedSignal = null;
  let fetchCount = 0;
  let startedResolve = null;
  const started = new Promise((r) => { startedResolve = r; });

  const fetchResource = async (relPath, opts) => {
    fetchCount += 1;
    capturedSignal = opts.signal;
    startedResolve();
    return new Promise((resolve, reject) => {
      opts.signal.addEventListener("abort", () => {
        const err = new Error("aborted");
        err.name = "AbortError";
        reject(err);
      }, { once: true });
    });
  };

  const rtA = createDependencyAwarePrefetchRuntime(manifest, {
    instanceId: "rt-A",
    initialLcpSettled: true,
    initialRouteEpoch: 1,
    fetchResource,
  });
  const rtB = createDependencyAwarePrefetchRuntime(manifest, {
    instanceId: "rt-B",
    initialLcpSettled: true,
    initialRouteEpoch: 1,
    fetchResource,
  });

  const prefA = rtA.schedulePrefetch("pShared", { trigger: "intent", routeEpoch: 1 });
  await started;
  const prefB = rtB.schedulePrefetch("pShared", { trigger: "intent", routeEpoch: 1 });

  rtA.advanceRouteEpoch(2);
  assert.equal((await prefA).reason, "aborted_by_route_change");
  assert.equal(capturedSignal.aborted, false, "underlying fetch must stay alive while rtB is waiting");

  rtB.advanceRouteEpoch(2);
  assert.equal((await prefB).reason, "aborted_by_route_change");
  assert.equal(capturedSignal.aborted, true, "underlying fetch must abort once last prefetch waiter leaves");
  assert.equal(fetchCount, 1);
  assert.equal(rtA.telemetry.abortedPrefetches, 1);
  assert.equal(rtB.telemetry.abortedPrefetches, 1);
});

test("shared_singleflight_secondary_waiter_abort_leaves_initiator_intact", async () => {
  resetSharedCompiledCacheForTests();
  const shared = makeJsAsset("SHARED3");
  const manifest = makeManifest("r29-shared-abort-secondary", {
    pShared: makePartitionSpec("pShared", shared),
  });

  const fetcher = makeControlledFetcher({ "pShared.mjs": shared });
  const gate = fetcher.hold("pShared.mjs");

  const rtA = createDependencyAwarePrefetchRuntime(manifest, {
    instanceId: "rt-A",
    initialLcpSettled: true,
    initialRouteEpoch: 1,
    fetchResource: fetcher.fetchResource,
  });
  const rtB = createDependencyAwarePrefetchRuntime(manifest, {
    instanceId: "rt-B",
    initialLcpSettled: true,
    initialRouteEpoch: 1,
    fetchResource: fetcher.fetchResource,
  });

  const prefA = rtA.schedulePrefetch("pShared", { trigger: "intent", routeEpoch: 1 });
  await fetcher.waitStarted("pShared.mjs");
  const prefB = rtB.schedulePrefetch("pShared", { trigger: "intent", routeEpoch: 1 });

  rtB.advanceRouteEpoch(2);
  const resB = await prefB;
  assert.equal(resB.admitted, false);
  assert.equal(resB.reason, "aborted_by_route_change");
  assert.equal(rtB.telemetry.abortedPrefetches, 1);

  gate.resolve();
  const resA = await prefA;
  assert.equal(resA.admitted, true);
  assert.equal(rtA.telemetry.abortedPrefetches, 0);
  assert.equal(fetcher.counts["pShared.mjs"], 1);
});

test("shared_singleflight_promoted_demand_blocks_abort_from_other_runtime", async () => {
  resetSharedCompiledCacheForTests();
  const shared = makeJsAsset("SHARED4");
  const manifest = makeManifest("r29-shared-promote-abort", {
    pShared: makePartitionSpec("pShared", shared),
  });

  const fetcher = makeControlledFetcher({ "pShared.mjs": shared });
  const gate = fetcher.hold("pShared.mjs");

  const rtA = createDependencyAwarePrefetchRuntime(manifest, {
    instanceId: "rt-A",
    initialLcpSettled: true,
    initialRouteEpoch: 1,
    fetchResource: fetcher.fetchResource,
  });
  const rtB = createDependencyAwarePrefetchRuntime(manifest, {
    instanceId: "rt-B",
    initialLcpSettled: true,
    initialRouteEpoch: 1,
    fetchResource: fetcher.fetchResource,
  });

  const prefA = rtA.schedulePrefetch("pShared", { trigger: "intent", routeEpoch: 1 });
  await fetcher.waitStarted("pShared.mjs");
  const demandB = rtB.instantiatePartition("pShared");

  rtA.advanceRouteEpoch(2);
  assert.equal((await prefA).reason, "aborted_by_route_change");
  assert.equal(rtA.telemetry.abortedPrefetches, 1);

  gate.resolve();
  const modB = await demandB;
  assert.equal(modB.exports.tag(), "SHARED4");
  assert.equal(rtB.telemetry.abortedPrefetches, 0);
  assert.equal(fetcher.counts["pShared.mjs"], 1);
});
