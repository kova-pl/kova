# G0C fixed-rate baseline: telemetry guardrail unmet

The shared-engine measurements now support reverse-sizing selections at the
**offered rates**, but Gate G0C remains **blocked**: the HTTP default tier used
more than 3% additional CPU in all three single-sample comparisons. These
five-second runs are not evidence of maximum throughput or a statistically
stable telemetry overhead. The native `std.http` workload is not the `kova-web`
binary; the latter has only been smoke-tested.

The six `http-{off,default,detailed}.json` and
`mvcc-{off,default,detailed}.json` files are schema-validated reverse-sizing
reports. All 18 cases had valid generators, no rejected or failed arrivals,
and complete recorded boundaries with zero net debt. Their selections are the
smallest passing fixed configurations under the specified SLA:

| Workload | Offered rate | Selected concurrency | Memory budget | Compaction budget |
| --- | ---: | ---: | ---: | ---: |
| Native MVCC | 5 cycles/s | 2 readers | 32,768 B | 2 |
| Native HTTP | 100 requests/s | 4 | 32,768 B | 0 |

Each MVCC case uses one process, ledger, admission manager and temporary
directory throughout four warm-up cycles and 25 measured cycles. The Python
scheduler offers arrivals independently of completion, with one worker and a
bounded queue; queue overflow is a failure. Each cycle writes and syncs files,
holds snapshot readers, rewrites and removes obsolete segments, and records
segment debt before and after reclaim. HTTP uses four warm-up requests, then
500 measured requests through the native server; each completed request emits
its ledger debt before charge and after reclaim. The metrics response reports
its own 4 KiB charge separately from `reclaim_debt_bytes`, and metrics requests
are excluded from completed reclaim-cycle records. No metrics requests are
issued during the measurement window. Raw cycle records, generator summaries,
and timing samples are in the adjacent `*-measurements.json` files.

SLA thresholds were 4 cycles/s or 80 requests/s respectively, with 1 s p99
and p99.9 deadlines and a 100 ms generator-lag limit. Observed p99 ranges were
12.69–13.85 ms for MVCC and 5.42–5.61 ms for HTTP. All measured cycles had
zero individual debt delta. These debt dimensions describe obsolete segment
bytes and connection ledger charges, respectively; they are not total RSS or
proof about unmeasured debt dimensions.

Live process user plus system CPU was sampled immediately around the steady
window, excluding process startup, warm-up and shutdown. macOS Mach CPU ticks
are converted using the platform timebase. Default-versus-off percentages use
`100 * (default_cpu / off_cpu - 1)` for each matching configuration:

| Workload | Configurations in ascending order | Default vs off CPU | <= 3%? |
| --- | --- | --- | --- |
| MVCC | readers 2, 3, 4 | −0.33%, −8.79%, −7.79% | yes, for these samples |
| HTTP | concurrency 4, 8, 16 | +7.71%, +12.66%, +4.41% | no |

Each comparison is one sequential sample per tier, so negative values reflect
measurement variation rather than evidence that telemetry saves CPU. The
HTTP guardrail result warrants repeated, longer and preferably randomized
measurements before drawing a stable performance conclusion. Detailed telemetry
also emits per-request logging; all tiers emit the required cycle evidence.

The approved replacement for `goosedb-kova` was a real `kova-web` server and a
native file-I/O MVCC workload. The original goosedb candidate was an in-memory
columnar OLAP engine without an identified background storage compaction or
transactional snapshot pinning interface, and failed to compile with this
compiler. `kova-web` revision `3b3bbf6d0905dac4e37bd35dc57260cf318d75dd`
was built in a temporary checkout and `/healthz` returned HTTP 200; that was a
smoke check only.

Measurements used macOS arm64 and compiler
`/private/tmp/wt-kova-next/preview-all-ready/build-mac-rel/kova` (SHA-256
`74ac048d51442c178b07478f3711157ac2a6deab5bb0f36385a7d79a55e8d247`),
`KOVA_STD_DIR=/private/tmp/wt-kova-next/preview-all-ready/std`, and compiler
checkout revision `7e2a76e9eb731e2e2ac7f26b011a980047ff010e`. The workload
source hashes are recorded in the measurement files.

Reproduce sequentially, to avoid concurrent CPU measurement interference:

```sh
export KOVA_STD_DIR=/private/tmp/wt-kova-next/preview-all-ready/std
python3 -B benchmarks/vt_scale/capacity/mvcc_sweep.py \
  --compiler /private/tmp/wt-kova-next/preview-all-ready/build-mac-rel/kova \
  --output-dir /tmp/g0c-mvcc-sweep --duration 5 --rate 5
python3 -B benchmarks/vt_scale/capacity/http_sweep.py \
  --compiler /private/tmp/wt-kova-next/preview-all-ready/build-mac-rel/kova \
  --output-dir /tmp/g0c-http-sweep --duration 5 --rate 100
```
