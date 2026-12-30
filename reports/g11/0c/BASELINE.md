# G0C baseline: blocked, no capacity measurement

The gate is **not met**. No sustainable-capacity, cycle debt, CPU amplification,
or telemetry overhead measurement was obtained. `baseline.json` uses `null`
for unavailable metrics; it is a blocker record, not a reverse-sizing report.

On the inspected machine, `/Users/jihuayu/code/goosedb-kova` was clean at
`27f0bb0546a504c138f684e140a80648d7e12244`. Its engine catalog implements
in-memory columnar tables and batch cloning; the observed compaction in the
engine is foreground vector/batch compaction. The inspected engine exposes no
identified background storage-compaction debt queue, complete reclaim-cycle
boundary, or long-lived transactional snapshot pinning interface. It is not
safe to equate row-vector compaction with background storage debt, or batch
clones with proven concurrent transactional isolation.

The existing real benchmark also failed to compile with the requested preview
compiler. Reproduce from the goosedb checkout:

```sh
export KOVA_STD_DIR=/private/tmp/wt-kova-next/preview-all-ready/std
/private/tmp/wt-kova-next/preview-all-ready/build-mac-rel/kova build --release \
  bench/kova_bench_main.kova -o /tmp/g11-0c-goosedb-bench \
  > /tmp/g11-0c-goosedb-build.log 2>&1
tail -n 80 /tmp/g11-0c-goosedb-build.log
```

The compiler SHA-256 was
`74ac048d51442c178b07478f3711157ac2a6deab5bb0f36385a7d79a55e8d247`.
The build returned 1: E0713 at `bench/kova_bench_main.kova:362,385`, E0208
at line 817, and post-split CBPIR backend errors in `x.goose.exec.hash_agg`
and `x.goose.ir.stats.selectivity`. These diagnostics are evidence of a failed
build, not a measurement of database performance.

To complete G0C, first identify a real goosedb implementation exposing the
locked isolation, pinning, and debt-cycle behavior, and a compatible toolchain.
Then implement a fixed-configuration workload adapter and measurement sweep,
collect complete post-warm-up cycles for every debt dimension, measure the
three telemetry tiers against the same frozen baseline, and produce validated
reverse-sizing evidence. A synthetic or unrelated database cannot establish
this gate.
