# RFC-0031: Kova OBS Meta-Architecture — Causal Event Graph, Language-Native eBPF Probes & Unified Exporter Pipeline

- **Status**: Accepted (Q1–Q3 Locked — Ready for Implementation)
- **Target Milestone**: v0.6.2 – v0.7.0 (Post-foundation after RFC-0026, RFC-0027, RFC-0028, RFC-0029 v2)
- **Companion RFC**: **RFC-0030** (`Parametric Memory Envelopes, Scenario Reactions & OBS Closed Loop`)
- **Core Philosophy**: **"Tiny Verified Data Plane + User-Programmable Probes + One Unified Export Pipeline (Zero Privileged Backdoors)"**

---

## 1. Motivation & Three-Layer Extensibility Symmetry

Kova's language philosophy (*"主航道极简，旁路高维建模"*) converges on a symmetric **three-layer extensibility model** across compile time and runtime:

| Layer | Extension Primitive | Compiler-Enforced Sandbox ("Verifier") | Who Writes Domain Logic |
| :--- | :--- | :--- | :--- |
| **Tier-1 Codegen** | `@comptime_derive` + `std.meta` (RFC-0025) | Structured reflection, no token splicing | Stdlib / Users |
| **Tier-2 Static Analysis** | `@comptime_check` + `std.meta.analysis` (RFC-0029 v2) | Read-only, `@pure @no_io`, step budget, zero CGU busting | Stdlib / Users |
| **Tier-3 / Runtime OBS** | **Language-Native eBPF `@obs_probe` + `ObsExporter`** (this RFC) | **Read-only view + `@no_alloc @no_suspend @no_panic @no_io` + `@budget` + `@secret` erasure** | **100% Users (and built-ins dogfood the exact same API)** |

Instead of hardcoding dozens of bespoke observability features (separate log framework, separate tracing SDK, separate metrics registry, separate profiler, separate OTel pipeline), Kova provides **ONE meta-model** and **ONE 5-step meta-loop** that subsumes all of them — analogous to **Linux eBPF**, except Kova's existing compiler effect lattice, `@budget`, and `@secret` *are* the verifier (requiring **zero** separate bytecode VM).

---

## 2. The One Meta-Model (4 Primitives Only)

### 2.1 Entities (2)
- **`Task`** (coroutine / vthread / `TaskEnvelope` causal root)
- **`Domain`** (`Arena` / allocator memory domain)

### 2.2 Atomic Causal Events (4 Fixed-Size Record Kinds)
Every runtime fact — logs, spans, locks, memory pressure, state-machine transitions, `@trusted_premise` checks, and user probes — emits into the **single lock-free `kova_obs_ring`** using only **4 irreducible event classes** (all sharing compiler-assigned symbol IDs and statically scrubbed of `@secret` fields):

1. **`SPAN`** (`enter` / `exit` / `transition`): Function spans, `@state_machine` transitions, PCO fast/slow-path markers, structured log records.
2. **`WAIT / WAKE`**: Which `Task` blocked on which `Lock`/`Channel`/`IO`, and which `Task` woke it (**single source of truth for tail latency, contention, and deadlock blame graphs**).
3. **`MEM`**: Which `Task` allocated, evacuated, or reclaimed `N` bytes in which `Domain` (**single source of truth for memory attribution and arena escape**).
4. **`BOUNDARY`**: External-world crossings (`with(clock/rng/io)`) and verification boundaries (`@trusted_premise`, `@budget` watermarks) (**single source of truth for deterministic replay, assumption drift, and PCO quasi-invariants**).

### 2.3 Unified 3-Axis Control Plane (Applies to Built-in Hooks & User Probes Alike)
Never conflate build switches, runtime sampling, and failure actions. Every hook point is governed by **3 orthogonal axes**:

1. **Compile-Time Instrumentation Axis** (`off` | `on`):
   - `off`: Zero code size, zero branch overhead (Mode-A proved regions are automatically elided).
   - `on`: Emits a compact static `NOP`/gated hook slot + compiler metadata (with `@secret` fields excluded at compile time).
2. **Runtime Sampling & Gating Axis** (hot-configurable at runtime without rebuild, overridable per `probe_id` / `premise_id`):
   - `off` (instant emergency kill-switch)
   - `sample(1/N)` (high-QPS production)
   - `always` (staging / canary / O(1) critical checks)
   - `budget_capped(ns_per_window)` (hard CPU-budget cap so observability never hurts p99)
3. **Action Axis**:
   - `record` (write to `kova_obs_ring` / aggregate in per-worker `ObsMap`)
   - `hindsight_freeze` (freeze the causal window around an anomaly without crashing the process)
   - `signal_pressure` (update `RuntimePressureVector` for self-regulating `@state_machine` degradation)
   - `trap` (debug / test / `SimUniverse` fail-fast)

### 2.4 Lock-Free Data Plane Primitives (2 Only — eBPF RingBuf + Maps)
- **`kova_obs_ring`**: Lock-free per-worker ring buffer storing fixed-size causal event records and supporting instant Hindsight freeze into a **Causal Slice**.
- **`ObsMap[K, V]`**: Lock-free per-worker aggregation maps (counters, histograms, top-K sketches — direct analogue of eBPF `PERCPU_HASH` / `ARRAY` maps) drained asynchronously on the cold path.

---

## 3. Language-Native eBPF: User-Programmable `@obs_probe`

Users write domain-specific observability logic in **normal Kova**, attaching to any of the 4 hook classes (or symbol/annotation/state-machine selectors), while the compiler acts as the **zero-VM static verifier**:

```kova
// User-authored eBPF-style probe (pure Kova, zero runtime kernel changes)
@obs_probe(on: "OrderEngine.match", axis_default: .sample(1024))
@no_alloc @no_suspend @no_panic @no_io
@budget(max_stack_bytes: 256, max_steps: 64)
pub fn watch_large_order_tail(ctx: &ObsProbeCtx, latency_ns: u64, order_cents: i64) {
    // 1. Update lock-free per-worker histogram map (eBPF Map analogue)
    ORDER_LATENCY_HIST.record(latency_ns)

    // 2. User-defined Hindsight freeze condition
    if order_cents > 1_000_000 && latency_ns > 5_000_000 {
        ctx.emit_event("large_order_slow", latency_ns, order_cents)
        ctx.trigger_hindsight_freeze()
    }
}
```

### Hard Compiler Verifier Guarantees (Reusing RFC-0026 / 0028 / 0029)
- **Strictly Read-Only Business View**: Probes can only borrow immutable views of non-secret arguments/context; mutating business state or escaping references is a compile error.
- **Zero Crash / Hang / OOM Guarantee**: Enforced `@no_alloc @no_suspend @no_panic @no_io` + bounded `@budget(max_stack_bytes, max_steps)` — a buggy user probe can **never** OOM, deadlock, block on IO, or panic the host application.
- **Zero Secret Leakage Guarantee**: Any field/type marked `@secret` is stripped from `ObsProbeCtx` and probe signatures at compile time (`E0295`).
- **Native Machine Code Speed**: Compiles directly to native code behind a gated slot — zero interpreter, zero JIT attack surface.

---

## 4. Unified Export Pipeline (`ObsExporter` — Same Route for Logs, OTel, Slices & Custom Sinks)

**Hard Architectural Rule**: Logging, OTel (`x.otel`), metrics snapshots, Hindsight Causal Slices, and user custom telemetry **all ride the exact same off-hot-path export pipeline**. System built-ins have **zero** privileged backdoor — they implement the exact same `ObsExporter` trait available to users.

```mermaid
flowchart LR
    subgraph Hot["Hot Path (Data Plane: @no_alloc @no_suspend @no_panic @no_io)"]
        Hooks["Built-in 4 Hooks\n(SPAN / WAIT / MEM / BOUNDARY)"]
        Probes["User @obs_probe\n(Compiler-Verified eBPF)"]
        Ring["kova_obs_ring\n(Lock-Free Ring)"]
        Maps["Per-Worker ObsMap\n(Histograms / Counters)"]
        Hooks --> Ring
        Probes --> Ring
        Probes --> Maps
    end

    subgraph Cold["Cold Path (Unified Export Plane: ObsExporter Pipeline)"]
        Drain["Async Ring/Map Drainer\n(Batch + Backpressure + Drop Counter)"]
        Ring --> Drain
        Maps --> Drain
        Drain --> LogSink["Built-in LogSink\n(Structured JSON / Pretty Logs)"]
        Drain --> OtelSink["Built-in OtelSink\n(x.otel OTLP Traces/Logs/Metrics)"]
        Drain --> SliceSink["Built-in SliceSink\n(.kova-capsule / Causal Slice)"]
        Drain --> UserSink["User Custom ObsExporter\n(ClickHouse / Kafka / UI DevTools / Custom)"]
    end
```

### `ObsExporter` Trait Contract (Pure Kova, Dogfooded by Built-ins)
```kova
pub trait ObsExporter {
    /// Drain a batch of typed causal records & map snapshots off the hot path.
    fn export_batch(mut self, batch: &ObsBatchView) -> Result[void, ObsExportErr]

    /// Handle a frozen Hindsight Causal Slice (anomaly dump).
    fn export_slice(mut self, slice: &CausalSliceView) -> Result[void, ObsExportErr]

    /// Flush buffered output on graceful shutdown or explicit flush.
    fn flush(mut self) -> Result[void, ObsExportErr]
}
```

### Why One Export Route Wins
- **Logs == Structured `SPAN`/`EVENT` Records**: Writing a log line in Kova (`obs.info(...)`) is literally emitting a typed record into `kova_obs_ring` — zero hot-path string formatting or syscall blocking! `LogSink` formats it off-thread (and `OtelSink` ships the exact same record as an OTLP log correlated with the active `TaskEnvelope` trace ID!).
- **Bounded Backpressure**: If a user's downstream exporter (e.g., Kafka/OTLP collector) stalls, the ring drops newest/oldest deterministically and increments an explicit `obs_dropped_events` counter — **never** backpressuring or stalling the application's hot path.
- **Composable Fan-Out & Filtering**: Users can compose multiple exporters via `with (obs: ObsPipeline.new().add(LogSink).add(OtelSink).add(MyCustomSink))` (including deterministic in-memory `SimLedgerSink` inside `SimUniverse` tests!).

---

## 5. The 5-Step Meta-Loop & 4 Offline Analysis Verbs

Everything fits into ONE closed-loop pipeline:

1. **Compile**: TypedHIR assigns symbol IDs, scrubs `@secret`, elides Mode-A proved regions, verifies `@obs_probe` contracts, emits gated static slots.
2. **Capture**: 3-axis control plane drives built-in hooks & user `@obs_probe` into `kova_obs_ring` + `ObsMap`.
3. **React & Export**:
   - Online: updates `RuntimePressureVector` (for self-regulating `@state_machine`) and triggers Hindsight freezes on anomalies.
   - Off-hot-path: drains batches and frozen Causal Slices through the unified `ObsExporter` pipeline (Logs, OTel, Slice files, user sinks).
4. **Analyze (Single Offline Causal Graph Engine — 4 Verbs Only)**:
   - **`kova obs why`** (`--slow` / `--stuck` / `--mem` / `--format=agent --budget N`): Walks `WAIT/WAKE` and `MEM` edges to produce causal Blame Graphs.
   - **`kova obs diff <base> <head>`**: Graph-level behavioral diff (allocations, arena escapes, lock contention, state-machine distribution, slow-path hits) for CI.
   - **`kova obs profile`**: Exports observed high-water marks & quasi-invariants for **RFC-0030** Z3 drift checks & PCO synthesis.
   - **`kova obs replay`**: Extracts `BOUNDARY` records into a `.kova-capsule` for deterministic `SimUniverse` replay & minimal test shrinking.
5. **Evolve**: Shrunk failure capsules become permanent tests; drift profiles recalibrate RFC-0030 scenarios; verified quasi-invariants promote into PCO facts or guarded fast paths.

---

## 6. Phased Delivery Plan

| Phase | Target | Scope |
| :--- | :--- | :--- |
| **Phase 1: Unified Core & Exporter** | v0.6.2 | Formalize the 4 atomic event records, 3-axis control plane, and unified `ObsExporter` trait; route built-in `LogSink`, `SliceSink`, `SimLedgerSink`, and `x.otel` (`OtelSink`) through the exact same exporter pipeline. |
| **Phase 2: Language-Native `@obs_probe`** | v0.6.3 | Compiler verifier for `@obs_probe` (reusing RFC-0026/0028/0029), per-worker lock-free `ObsMap`, static gated slots, and runtime hot sampling/attach control. |
| **Phase 3: Causal Graph Engine & Closed Loop** | v0.7.0 | Single offline Causal Slice engine (`why` / `diff` / `profile` / `replay`), `--format=agent --budget N`, `.kova-capsule` → `SimUniverse` replay, and RFC-0030 Z3 drift / PCO feedback. |

---

## 7. Design Decisions (Locked)

1. **Q1 — Hot-Attach Scope (`Decided`)**: Phase 2 restricts runtime hot-attach to pre-compiled static `@obs_probe` slots (zero JIT, 100% compile-time verified); signed AOT verified probe bundles remain optional for Phase 3+.
2. **Q2 — Ring Overflow Policy (`Decided`)**: Default drop-oldest for the Hindsight flight recorder ring (preserving crash-time tail context); per-`ObsExporter` channels configurable (drop-newest vs drop-oldest) with mandatory `obs_dropped_events` accounting.
3. **Q3 — `std.log` Unification & Exit/Panic Flush (`Decided`)**: Eliminate any parallel logging subsystem. `std.log` is a thin zero-alloc facade emitting structured `SPAN`/`EVENT` records into the unified `kova_obs_ring` -> `ObsExporter` pipeline (with built-in `LogSink` as default, alongside `OtelSink`, `SliceSink`, `SimLedgerSink`, and arbitrary user sinks such as HTTP/Webhook/ClickHouse/Kafka), backed by a synchronous ring flush on graceful exit and fatal `panic` so terminal error logs are never lost.
