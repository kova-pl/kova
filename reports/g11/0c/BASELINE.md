# G0C baseline: incomplete

The capacity gate remains **unmet**. No sustainable capacity, complete reclaim
cycles, CPU amplification, or telemetry-tier overhead has been measured. The
adjacent `baseline.json` is a blocker record, not a schema-validated
reverse-sizing report; its missing metrics are null.

The approved replacement for `goosedb-kova` is the real `kova-web` server and a
native Kova file-I/O MVCC/compaction workload. The original goosedb candidate
was an in-memory columnar OLAP engine; no background storage compaction debt or
transactional snapshot pinning interface was identified. Its earlier benchmark
also failed to compile with this compiler.

The `kova-web` example at revision `3b3bbf6d0905dac4e37bd35dc57260cf318d75dd`
was copied to a temporary directory in this worktree and built with the preview
compiler, without modifying the original checkout. A local `/healthz` request
returned HTTP 200 and the process exited cleanly on SIGTERM. This is a smoke
check, not a capacity measurement. The HTTP adapter does not yet capture server
connection or memory debt and deliberately cannot select a configuration in
its absence.

The compiler was `/private/tmp/wt-kova-next/preview-all-ready/build-mac-rel/kova`
(SHA-256 `74ac048d51442c178b07478f3711157ac2a6deab5bb0f36385a7d79a55e8d247`),
with `KOVA_STD_DIR=/private/tmp/wt-kova-next/preview-all-ready/std` and compiler
checkout revision `7e2a76e9eb731e2e2ac7f26b011a980047ff010e`. The native
`mvcc_compaction.kova` probe compiles and creates a real `MemLedger` and
`AdmissionMgr`; it does not yet implement file I/O, snapshot pins, background
compaction, or telemetry tiers.

Remaining work: implement and verify the real native workload and per-cycle
debt sampler, instrument the web workload's connection and memory debt, run
fixed-configuration sweeps across all three telemetry tiers, and generate
schema-validated reverse-sizing reports with CPU and overhead measurements.
