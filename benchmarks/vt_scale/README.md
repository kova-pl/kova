# VT scale benchmarks

VT-Next-4 measures the native scheduler, mailbox, admission and persistent
loopback I/O. The [initial Mac report](BASELINE.md) records the selected
preview compiler and the limits of the evidence.

## Run

Use Python 3.10+ on macOS or Linux, a release Kova build with its native
archives, the matching source checkout and a C11 compiler. The Python
harness has no third-party dependencies. From the repository root run

```sh
export KOVA_BIN=/private/tmp/wt-kova-next/preview-all-ready/build-mac-rel/kova
export KOVA_STD_DIR=/private/tmp/wt-kova-next/preview-all-ready/std
cd benchmarks/vt_scale
python3 -B tests/test_vt_scale.py -v
python3 -B run.py --preset smoke -o /tmp/vt-smoke.json
python3 -B run.py --preset medium -o /tmp/vt-medium.json
python3 -B validate.py /tmp/vt-medium.json
```

The defaults resolve to `build/kova` and `std` under the repository root.
Keep the selected build and source checkout fixed during collection. Probes
use headers under the runtime directory beside the selected stdlib. The
runner records both Git revisions, dirty state, tool versions, SHA-256
digests, build flags, worker budgets, memory and descriptor limits. A change
in Kova provenance during compilation fails the build.

| Preset | S1 and S2 tasks | Other operations | W1 workers and M1/M2 producers | I1 and I2 connections |
|---|---:|---:|---|---|
| smoke | 512 | 512 | 1, 2 | 16 |
| medium | 100,000 | 100,000 | 1, 2, 4 | 1,000 |
| full | 100k, 500k, 1M | 100,000 | 1, 2, 4, 8, 16, 32 | 1k, 5k, 10k |

Each run defaults to four workers, zero warmups, one measured round and
four measured requests per connection. Sizes, grids and workload lists are
comma-separated. The first size determines the non-spawn operation count.
C1 uses four trials in smoke and 100 otherwise. L1 controls its own placement.
For targeted runs on a suitably provisioned machine use

```sh
python3 -B run.py --workloads S1,S2 --sizes 100000 --workers 4 -o /tmp/vt-capacity.json
python3 -B run.py --workloads W1,M1,M2 --worker-grid 1,2,4,8 --producer-grid 1,2,4,8 -o /tmp/vt-grid.json
python3 -B run.py --workloads I1,I2 --connections 1000 --requests 16 -o /tmp/vt-echo.json
python3 -B run.py --preset full --warmups 2 --rounds 6 -o /tmp/vt-full.json
```

**Check headroom before full scale.** Increase one step at a time and inspect
RSS and swap. No system limits are changed. Each echo process needs at least
the requested descriptors plus 64, and the client needs enough ephemeral
ports. The conservative memory estimate for S2 and large runs is 16 KiB
per item plus 256 MiB. Echo allows 128 KiB per connection plus 256 MiB.
Linux uses MemAvailable capped by cgroup v2 headroom when exposed at the
root. On Darwin the check requires normal memory pressure and credits free
pages plus one quarter of the smaller of inactive and file-backed pages.
This preflight cannot guarantee future availability on a shared machine.
A million live tasks and 10k connections are opt-in via full or explicit sizes.

## Measurement windows

Each observed process is fresh. Compilations and warmups are outside measured
rounds. Warmups run the same correctness checks. Each child emits a numeric
result line and optional nanosecond samples after timing. A small C launcher
compiled once per run forks each workload and calls `wait4` for **that child's**
process-lifetime high-water RSS and CPU time. This keeps the Python runner's
growing sample buffers out of Linux's pre-exec RSS accounting.
Darwin reports bytes and Linux KiB are multiplied by 1024. RSS includes
runtime startup, buffers, instrumentation and teardown. CPU includes printing
samples. Echo uses server RSS and CPU only. Precise CPU migrations and
publication gaps are unavailable on this ABI and are left unreported.
Affinity is inherited. macOS provides no binding guarantee here.

| ID | Work and verification | Metrics beyond elapsed time, RSS and operations/s |
|---|---|---|
| S1 | Spawn freely, allow immediate retirement, join, then sum one ID per completion outside the timer. | Tasks/s measures submission through join. Peak RSS says nothing about simultaneous task capacity. |
| S2 | Every task signals readiness and awaits release. Kova checks the manager's active count before opening the gate. Same ID reduction as S1. | Total peak bytes divided by live count, plus gate release through join. This is a process footprint per task, including channel storage. |
| L1 | Echo one sequential ID at a time through two capacity-one channels. Check each reply. Use one shared worker or two independent one-worker pools to guarantee distinct carriers. | Raw RTT and nearest-rank P50, P99, P99.9. Zero samples can occur at clock resolution. |
| W1 | One parent fans out locally. Every child performs 512 modular updates and publishes one result. The validator independently composes the affine recurrence. | Delta of runtime stackless steals, steals/s, and median throughput divided by the one-worker median times worker count. Include 1 in the grid for efficiency. |
| M1 | Many native publishers feed one stealable mailbox lane. One consumer verifies every node exactly once. | Per-push latency including contention, enqueue rate through the last publisher, empty polls, and end-to-drain rate. An empty poll cannot identify a publication gap. |
| M2 | One independent, single-worker source manager per producer submits to the target. Release all producers together, join sources and target, and reduce IDs. | Per-spawn admission latency and end-to-end tasks/s, including registration, scheduling and completion. |
| I1 | Length-prefixed TCP with a big-endian 32-bit length and a unique 32-byte payload. | Verified exchanges/s and client RTT. |
| I2 | HTTP/1.1 POST to /echo with a fixed 32-byte body. Check status, length and exact response bytes. | Verified QPS and client RTT. |

Kova explicitly reserves the workload size in the manager, plus the W1 parent
where applicable. Passing zero selects a 65,536-task native admission default
on the baseline. S2 keeps the entire population live in one manager, without
batching. S1/S2 timed work starts after manager and channel setup. The Go
adapter uses goroutines and a WaitGroup. Rust uses the Tokio async executor,
a JoinSet, and a watch channel for S2 release. Retained handles can affect RSS.

M1 directly calls the extracted runtime mailbox functions when the Step-0
header exists. For the earlier inline implementation the probe isolates the
lane-zero critical sections of `kova_ws_submit` and `take_mail` using runtime
mutexes and task links. The result names that model. It excludes manager
admission, wakeups and dispatch. Use M2 for application-level throughput.

The Python load generator runs separately from the server. It opens streams
in batches of 64, verifies an untimed warm-up on **every** stream, then times
a persistent closed-loop workload with one request outstanding per stream.
The server gate after warm-up keeps early connections from monopolizing the
workers. No artificial sleep is injected. The clock includes client scheduling,
encoding and verification for throughput. RTT runs from writing to receipt of
the final body byte. Client saturation can limit throughput. The separate
[B8 delayed C10K workload](../b8_c10k_io/README.md) includes a 5 ms timer and
answers a different question.

## Optional comparisons

Choose one or two profiles. The default is Kova only. Selecting Go or Rust
automatically checks for the tools. The locked Tokio build needs Cargo, rustc
and the crates in Cargo.lock available locally or via Cargo. Use the same host,
CPU mask and power settings throughout collection.

```sh
python3 -B run.py --profiles kova,go --workloads S1,S2,L1,I1 --warmups 1 --rounds 6 -o /tmp/vt-go.json
python3 -B run.py --profiles kova,rust --workloads S1,S2,L1,I1 --warmups 1 --rounds 6 -o /tmp/vt-rust.json
python3 -B compare.py /tmp/vt-go.json -o /tmp/vt-go-ratios.json
```

Kova uses -O3, Go uses its optimized build with GOMAXPROCS set to the worker
budget, and Rust uses release mode with Tokio worker_threads set explicitly.
Only shared-worker L1 has a matched adapter. Go and Tokio do not guarantee
the two independent carriers used by the other Kova placement.
S1/S2 use buffered output of capacity N and the same completion and reduction
boundaries. I1 has the identical client and stream lifecycle.

The runner imports `benchmark_discipline.py` and schedules two profiles in
ABBA order separately for warmups and observations. Compare adjacent pairs
within the same report. The validator checks sequence positions, configuration,
completion counts, checksums, raw sample counts and derived values. Fewer than
six complete pairs, a failed side or an unavailable side yields **Inconclusive**
without ratios. Pass means the sample minimum was met. Ratios are right/left
per pair, summarized by their median. Higher rates and lower times or RSS are
favorable. A sample-count check alone establishes no statistically significant
advantage.

## Feature gates and output

The following scaffolds activate when the corresponding provider source appears
under the selected runtime and is built into the matching archive. They use the
Step-0 ABI. Missing providers or explicit unsupported returns (exit 77) yield
`skipped` with reason `feature_unavailable`. Compilation and execution failures
remain visible. Check these paths again when the providers land.

| Cases | Provider | Scope |
|---|---|---|
| T1 and cross-shard L1 | rt_sched_tpc.c | Matched WS and TPC native callback counts and worker budgets, submit-to-callback latency, and a separate scalar-channel RTT on two shard owners. |
| E1 | rt_sched_policy.c | Owner-local EDF queue saturation with four priorities, deadlines from 0.1 to 3.2 ms, lateness samples, miss ratio and lowest-priority completions. |
| C1 | rt_sched_sysmon.c | One regular worker in a 30 ms blocking syscall, one permitted spare, sentinel latency, observed spare progress and mean time from return to idle. |
| P1 | rt_sched_policy.c | Direct default, custom and batch policy selection hooks, with verified routing and callback counts. |

Reports follow [schema v1](schema.json). Each case has a shared configuration
and one result per selected profile. The schema is also usable with a Draft
2020-12 validator. Native validation uses the schema subset in this directory
and adds semantic checks. Successful rounds contain raw samples in observation
order, normalized metrics, submitted and completed counts, zero failures and a
SHA-256 of the deterministic completion and checksum line. Timing text never
enters the digest. IDs run from 1 through N, with the expected sum N(N+1)/2
except for W1. Echo N is connections times measured requests.

Inspect status as well as validating the file. A valid report can describe
failures. Missing optional tools, unsupported comparisons and preflight limits
produce explicit skips with empty rounds. A timeout, failed build, wrong reply
or checksum mismatch marks the result failed and makes the run exit nonzero.
Builds have a 300 s limit, rounds 240 s. Keep large raw JSON files outside
version control.

## Paired ABBA runner (VT-Next-4)

`abba.py` executes the paired VT-Next-4 comparison in strict `A, B, B, A`
order with one fresh process per sample and `concurrent_benchmarks=1`.
`abba_report.py` validates `abba_schema.json` and writes both
`abba-report.json` and `abba-report.md`. The existing `run.py` workloads,
`schema.json`, and historical `BASELINE.md` remain unchanged.

```sh
python3 -B abba.py \
  --baseline-compiler /path/to/0.5.1/kova \
  --baseline-std /path/to/0.5.1/std \
  --baseline-label 0.5.1-sha \
  --candidate-compiler /path/to/0.5.2/kova \
  --candidate-std /path/to/0.5.2/std \
  --candidate-label 0.5.2-sha \
  --matrix smoke --blocks 2 --order ABBA \
  --output-dir /tmp/vt-abba
python3 -B abba_report.py /tmp/vt-abba/abba-report.json \
  --output-dir /tmp/vt-abba
python3 -B -m unittest benchmarks/vt_scale/test_abba.py -v
```

`--blocks` defaults to 10 for `full`, 4 for `medium`, and 2 for `smoke`.
`--warmups` defaults to 2 per revision. The full matrix has 15 configurations:
S1 and S2 at 100k and 1M tasks; W1 at 1, 2, 4, and 8 workers; M1; M2; L1; T1;
E1; C1; and P1. Smoke uses 512 operations except for E1 (64), C1 (4), and P1
(32768 selections so a 1 µs host clock does not quantize the timed region to
zero).

Every sample records compiler SHA-256, host OS/CPU provenance, checksum
verification, exit status, normalized metrics, and stdout/stderr digests.
Complete ABBA blocks use log-space paired ratios summarized by the median
paired ratio and a deterministic 95% percentile bootstrap interval. Failed
runs and incomplete blocks remain in the report; any failure makes the runner
exit 1, while harness or toolchain setup errors exit 2. The contract requires
10 complete blocks, so a smoke run reports `minimum_met: false`.

T1, E1, C1, and P1 availability is derived from the provider source under
`<std>/../runtime/native`. A revision without the provider is reported as
`feature_unavailable`; the supported revision is still measured and recorded
as `measured`, without inventing a paired ratio. If a provider is present and
the workload fails, or the candidate loses support present in the baseline,
the run fails hard and preserves the failure.

The same report includes a fresh-process S2 marginal footprint audit,

```text
B_marginal = (M(N2) - M(N1)) / (N2 - N1)
```

where `M(N)` is child-lifetime `wait4` peak RSS. Defaults are 10k, 50k, and
100k live tasks; pass `--marginal-sizes 10000,50000,100000,1000000` to opt into
1M. `--marginal-samples` controls fresh process samples per size and revision.
Each sample, adjacent pairwise slope, and OLS slope/intercept is retained so
fixed scheduler and process memory is not attributed to per-task storage.
