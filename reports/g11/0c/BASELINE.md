# G0C baseline: incomplete

The capacity gate remains **unmet**. Preliminary measurements include file
reclaim cycles and telemetry CPU deltas, but do not establish sustained
capacity or shared-engine debt stability. The adjacent `baseline.json` is a
blocker record, not a schema-validated reverse-sizing report; gate-level
metrics remain null.

The approved replacement for `goosedb-kova` is the real `kova-web` server and a
native Kova file-I/O MVCC/compaction workload. The original goosedb candidate
was an in-memory columnar OLAP engine; no background storage compaction debt or
transactional snapshot pinning interface was identified. Its earlier benchmark
also failed to compile with this compiler.

The `kova-web` example at revision `3b3bbf6d0905dac4e37bd35dc57260cf318d75dd`
was copied to a temporary directory in this worktree and built with the preview
compiler, without modifying the original checkout. A local `/healthz` request
returned HTTP 200 and the process exited cleanly on SIGTERM. This is a smoke
check, not a capacity measurement. The separate native `std.http` probe
mirrors the concurrent admission pattern and records connection and ledger
charges; it is not the `kova-web` binary.

The compiler was `/private/tmp/wt-kova-next/preview-all-ready/build-mac-rel/kova`
(SHA-256 `74ac048d51442c178b07478f3711157ac2a6deab5bb0f36385a7d79a55e8d247`),
with `KOVA_STD_DIR=/private/tmp/wt-kova-next/preview-all-ready/std` and compiler
checkout revision `7e2a76e9eb731e2e2ac7f26b011a980047ff010e`. The native
`mvcc_compaction.kova` probe compiles and exercises real file append, fsync,
rewrite and unlink operations, pinned readers with `MemLedger` charges and
`AdmissionMgr` permits, and a background compaction task. It supports a
configurable reader count, ledger budget, compaction budget, cycle count and
telemetry tier, and emits per-cycle debt measurements.

Remaining work: retain a shared native engine across arrivals, add a proper
duration-controlled arrival driver, collect complete HTTP reclaim-cycle
boundaries, and establish sustainable-capacity evidence.

## Preliminary native HTTP sweep (not a G0C baseline)

The instrumented `std.http` server at workload commit `de212367e` was built
with the compiler above. One 2-second run per case used 100 scheduled GETs/s,
three `(concurrency, memory budget)` configurations `(4, 32768)`, `(8, 65536)`,
`(16, 131072)`, a 1-second request deadline, and a 100-ms generator-lag limit.
All nine cases completed 200 on-time operations, with no failed arrivals and a
valid generator. P99 latencies were 2.90–3.15 ms. This offered rate does not
establish maximum throughput.

The observed default-versus-off process CPU deltas were **−1.09%, +8.60%,
and +16.31%**, respectively. These are single samples including server
startup and shutdown, not a statistically reliable telemetry guardrail. All
three tiers have base admission, ledger and completion accounting; default
adds request timing and detailed also emits per-request logs.

The two `/metrics` snapshots per case reported one active connection and
4,096 charged bytes; those values include the metrics request itself. Snapshot
pairs do not prove multi-cycle debt stability. The three `http-*.json` reports
are validated against `report.schema.json` by the bundled validator and have
null selections because complete reclaim-cycle boundary evidence is missing.
`http-measurements.json` is raw sample metadata, not a reverse-sizing report.
The optional `jsonschema` package was unavailable on this host.

Reproduce (the runner rebuilds the HTTP workload):

```sh
KOVA_STD_DIR=/private/tmp/wt-kova-next/preview-all-ready/std \
python3 -B benchmarks/vt_scale/capacity/http_sweep.py \
  --compiler /private/tmp/wt-kova-next/preview-all-ready/build-mac-rel/kova \
  --output-dir /tmp/g0c-http-sweep --duration 2 --rate 100
```

## Preliminary process-isolated file sweep

The native workload at commit `1adfa740f` was measured in nine cases: three
reader/memory/compaction configurations `(2, 32768, 2)`, `(3, 65536, 3)`,
`(4, 131072, 4)` across the three telemetry tiers. Each case scheduled ten
operations at 5/s over a 2-second window, with a 1-second deadline and
100-ms generator-lag limit. Each operation starts a fresh Kova process and
runs three independently created file reclaim cycles; process startup is part
of measured latency and CPU. All 90 operations completed on time and all 270
cycles reported zero end debt. The individual cycle records are in
`mvcc-measurements.json`.

Default-versus-off child CPU deltas were **+2.80%, +4.56%, and +1.35%** for
the three configurations, respectively. These single short samples include
process startup, and do not establish the telemetry guardrail. Since each
operation has an independent ledger and temporary directory, its cycle
boundaries cannot establish stability of one shared engine under continuous
load. The validated `mvcc-*.json` reports therefore have null selections.

Reproduce:

```sh
KOVA_STD_DIR=/private/tmp/wt-kova-next/preview-all-ready/std \
python3 -B benchmarks/vt_scale/capacity/mvcc_sweep.py \
  --compiler /private/tmp/wt-kova-next/preview-all-ready/build-mac-rel/kova \
  --output-dir /tmp/g0c-mvcc-sweep --duration 2 --rate 5
```
