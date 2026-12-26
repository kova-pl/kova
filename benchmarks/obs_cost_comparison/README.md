# KOV-304 · OBS Cost Comparison & Safety-Preservation Harness

Reproducible, fixed-toolchain, fixed-workload cost comparison and safety-preservation suite for RFC 0038 / RFC 0031 comparing Kova's three observability operating modes:

1. **`obs_off` (`--obs=off`)** — Zero-capture baseline with OBS runtime hooks stripped at link time, while **100% of safety checks remain active** (verified via explicit positive & negative bounds, borrow-conflict, generational ABA, arena-cap, trap-isolation, and task-cancellation checks).
2. **`obs_always_on_default` (`--obs=lite`)** — Default always-on native flight recorder with worker bound and passive always-on hooks, no active capture window open.
3. **`obs_active_capture` (`--obs=lite`)** — Bound native flight recorder plus live `WatchCaptureController` + `ObsPipeline` active capture window, batch ring drain, and `kova_obs_ring_freeze`.

## Explicit Stress & Edge Sub-Scenarios

- **`slow_exporter_backpressure`**: Slow custom `ObsExporter` behind a bounded `DropNewest` channel + parallel `ObsEventRing` verifying non-blocking hot-path drops, exact drop accounting, and conservation (`produced == consumed + pending + dropped`).
- **`low_sampling_rate`**: Compares `SamplingPolicy.Off` (0%), `SamplingPolicy.Sample(100)` (1% / 10,000 ppm), and `SamplingPolicy.Always` (100%), validating `sampling_rate_ppm`, `sample_denominator`, `drop_denominator`, `admitted_count`, `suppressed_count`, `effective_epoch`, and business checksum parity.
- **`cancellation_storm`**: High-frequency `TaskScope.cancel()` waves across all three OBS modes verifying exact cleanup (`created == dropped`, `double_drops == 0`, `errdefer_hits == created`, `canceled_tasks == created`) and bounded OBS overhead.

## Usage

```bash
# Fast deterministic E2E validation (used by CTest `kova_obs_cost_comparison_harness`)
python3 -B benchmarks/obs_cost_comparison/run.py \
  --kova /path/to/kova \
  --out-dir /tmp/obs-cost-smoke \
  --smoke

# Full paired benchmark pass (6 measured rounds + 1 warmup)
python3 -B benchmarks/obs_cost_comparison/run.py \
  --kova /path/to/kova \
  --out-dir /tmp/obs-cost-full \
  --rounds 6 \
  --warmup 1
```

## Outputs & Honest Noise Detection

The harness writes:
- `obs_cost_ledger.json` (`schema_version = "kova.obs.cost_ledger.v1"`)
- `obs_cost_ledger.md`

Both ledgers report sample size `N`, throughput (ops/sec), tail latency (`p50`, `p99`, `p99.9`), Peak RSS, drop rate, and environment metadata (OS/CPU/commit/compiler SHA-256/build flags). If run-to-run variance (CV) exceeds `--cv-threshold` (default `0.15` for core metrics, `0.35` for tail `p99`), the harness explicitly sets `noise_detected: true` and `needs_retest: true` rather than fabricating pass/fail results.
