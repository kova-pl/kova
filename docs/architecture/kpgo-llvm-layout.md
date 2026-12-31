# Native KPGO lowering and layout

A training executable and its consumer must agree on the semantic target,
including CPU features, runtime ABI and live proof policy. For example, use
the same explicit CPU when changing optimization levels.

```sh
kova build main.kova --cpu=generic --obs=train --pgo-profile=work.kpgo -o train
./train
kova pgo inspect work.kpgo --json
kova build main.kova --cpu=generic -O3 --pgo-use=work.kpgo -o app
```

## One catalog per image

The driver inventories CBPIR after live proof selection. It reindexes the
combined catalog in canonical order, preserving each package's own function
and instruction IDs for lowering. The v2 reader checks the profile before
cache lookup. The matcher joins by semantic identity. Missing, ambiguous and
lost observations cannot supply LLVM weights. Direct Native receives the
matched package plan through its existing native emitter. Training requires
LLVM. Strict direct emission propagates backend errors.

An installed `libkova_rt_core_train.a` or `libkova_rt_core_use.a` requires its
corresponding `kpgo/<mode>/runtime.kpgo`. The independent runtime roots enter
the catalog before counter assignment. The training entry module supplies
the relocated offset constants and merged catalog checksum to the runtime.
Without a variant the normal runtime supports application-only coverage.
Only training pulls in `libkova_train.a`. The explicit profile path takes
precedence over `KOVA_PGO_OUT` and the default is `default.kpgo`.

## Bridge contract

The legacy lowering entry point remains available. The profiled call borrows
a versioned descriptor for one synchronous lowering. Modes 1, 2 and 3 select
training, instrumentation evidence and sample evidence. The shard payload
uses little-endian words.

* The header contains ordinary counter count, ICP cache count, path length,
  catalog length and two 32-bit lengths for summary words and runtime roots.
* A summary contains totals, maxima, counts, partial coverage and cumulative
  cutoff triples in millionths. Each runtime relocation contains a 32-byte
  site key and a counter offset.
* A record contains function ID, local instruction, kind with subsite,
  auxiliary value and payload word count. Only the entry shard carries the
  trailing path and binary catalog.

Training increments worker-local counters inline. Switch slots follow the
inverse permutation from canonical cases to LLVM successor order, default
first. Indirect sites reserve a separate four-target cache with an out-of-line
miss path. Unresolved addresses remain unattributed. Use mode maps eligible
targets to LLVM profile identities, checks call compatibility and runs ICP
before inlining. Promotion keeps the original indirect fallback. Sample
summaries do not introduce exact function entry counts.

## Validation and caching

Live proof consumption requires complete straight-line translation coverage
in every package consuming a fact. The reference checker reconstructs CBPIR
from HIR and the live plan and checks the unoptimized LLVM translation.
The profiled module and actual object shards undergo byte-exact pre-pass
replay, including instrumentation and metadata. Receipts record translation
coverage, plan and module digests, and newly emitted object digests. Replay
detects divergence but cannot independently prove the lowering algorithm
or optimized machine code. Direct objects lack this translation check.

The object identity includes the profile contents, target, catalog, summary,
bridge version, proof receipts and ThinLTO mode. Link identity also includes
archive contents and a digest over layout version, target, linker and exact
order file bytes. Profiled builds bypass the early source-only fast path.

## Placement

The shared CBPIR planner ranks tiers and combines compatible call-affinity
chains up to 64 KiB. Ambiguous and unranked symbols are omitted. The driver
atomically publishes `kpgo-layout/<digest>.order` under the cache root.
Mach-O uses decorated atoms and `-order_file`, ELF LLD uses per-function
sections and `--symbol-ordering-file=`, and lld-link uses `/ORDER:@` for
selectable functions. When available, `nm -n` checks relative addresses of
surviving text symbols. Inlined and dead-stripped definitions may disappear.
