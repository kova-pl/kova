# KPGO v2 training and recovery

The native training collector lives in `libkova_train.a`. An instrumented
image registers a sealed S1 catalog after domain bootstrap. Each physical
worker writes its own file-backed shard. The shutdown hook and the offline
reader use the same Kova reducer and S1 encoder.

## Build and recover

Use a configured native build directory with the host compiler and runtime.
For example, with an existing Stage-1 executable in `KOVA_BIN` run

```sh
b=/tmp/bld-053-pgo-s2
export KOVA_CGU_JOBS=2
cmake -S . -B "$b" -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DKEEL_PREBUILT_STAGE1_COMPILER="$KOVA_BIN"
cmake --build "$b" --target kova_train kpgo_recover
ctest --test-dir "$b" -R '^wave053_pgo_s2$' --output-on-failure
```

After the writer exits, choose the raw file for **one** run and keep the
original until the recovered output has been inspected.

```sh
"$b/kpgo-recover" --input train.kpgo.raw.0123456789abcdef --out recovered.kpgo
```

The driver API is `stage1.pgo.kpgo_recover.kpgo_recover(input, output)`.
The standalone tool is the S2 entry point. The existing `kova pgo` command
parser has no `merge --recover` dispatch in this slice. The existing
`--obs=train` lowering still uses the v1 registration and hit ABI. Those
symbols remain available for compatibility. Only v2 registration creates KPR2.

## Producer contract

Include `kova/runtime/kpgo.h` in the training image. Use a little-endian
target with 64-bit atomic cells. See `tests/wave053/pgo_s2/app.c` for all six
kinds and `member.c` for the archive entry example.

1. Supply an ordinary v2 wire profile as the catalog. It contains the target,
   build identity, sorted functions and sites, zeroed exact payloads, no runs
   or telemetry, and no prior loss. Retain switch cardinalities and the
   65-bucket histogram header. The S1 decoder validates hashes, shapes, ranges
   and ordering before mapping activation.
2. Use S1 counter offsets. Entry, conditional, switch, indirect, loop and
   allocation rows consume 1, 2, edge count, 1, 3 and 68 words respectively.
   The indirect word preserves the S1 range. The authoritative total is in
   the separate cache indexed by indirect-site rank. Branch words are true
   then false. Producers must apply the switch permutation.
3. Pass relocated nonzero addresses sorted strictly ascending with the
   canonical function indices from this exact image. Set reserved words to
   zero. The header checksum binds the dictionary to the catalog and build.
   Keep raw files private because they contain process addresses.
4. Call `kpgo_start` once before running instrumented code. A false result
   means training could not start. The caller owns the first shard. Call
   `kpgo_worker_enter` once per additional physical worker, including foreign
   threads. Repeated registration on one worker reuses its shard. Provision
   for the total number of worker lifetimes. Retired shards retain evidence
   until shutdown. Exhaustion returns false and marks loss.
5. Hoist a copy of `kpgo_tls` at worker entry. Use `kpgo_increment` for an
   entry or selected edge. Null bases disable probes during bootstrap. The
   producer is responsible for in-range constant offsets. A writer uses
   a relaxed load and release store on its own cells. Checkpoints acquire
   exits before entries. The reducer omits a loop if any shard has more
   exits than entries and marks the profile incomplete. The arm64 C fixture checks
   for an increment and the absence of calls with the base already available.
   Platform TLS resolution can add instructions at base acquisition.
6. Call `kpgo_worker_leave` after the last probe on each additional worker,
   then join workers before explicit `kpgo_finish` or domain shutdown. The owner
   stops registration, disables its probes, joins the periodic writer and
   records final telemetry. The flush hook completes an active run once.
   If workers are still registered, both paths mark the final snapshot
   incomplete and leave the PARTIAL mapping pinned until process exit.
   Discard cached bases at shutdown and across fork. The Unix child hook
   detaches the inherited mapping. Start a fresh run in the child at a safe
   runtime boundary before resuming probes.

The default cap is 256 MiB including both checkpoint slots. Configure
`limit_bytes` up to the 512 MiB decoder limit. Decoding and staging use
additional temporary memory. The default checkpoint interval is 1,000 ms.
Set `interval_ms` to override it. For fast counters, restrict each run to
at most 30 days and each cell to at most 10¹² events per second. Their
product, 2.592 × 10¹⁸, fits in u64 even without a checkpoint. Compile
producer fixtures with `KPGO_CHECKED` to flag saturation in the inline C
probe. A decrease between snapshots poisons the affected word. The reducer
checks addition, omits overflowing sites and marks incomplete and overflow
flags. It never reconstructs missing edge counts by subtraction.

## File and snapshot protocol

The collector creates `<output>.raw.<run-id>` exclusively with Unix mode
0600 or an owner-only Win32 ACL. All integers are little-endian. Offsets
are absolute bytes. The header occupies 192 bytes.

| Byte range | Contents |
| --- | --- |
| 0–7 | KPR2, u16 version 2, endianness 1, width 8 |
| 8–103 | Build, compatibility and sealed catalog checksum, 32 bytes each |
| 104–123 | Five u32 values for workers, counter words, ICP caches, catalog offset and length |
| 124–143 | Five u32 values for dictionary count, shard directory, stride, snapshots and total bytes |
| 144–159 | u64 run ID and immutable checksum |
| 160–191 | Atomic u64 state, latest sequence, allocated shards and loss flags |

The catalog starts at 192. The dictionary starts at the next 8-byte
boundary. Each 16-byte record stores address, function index and reserved
zero. The directory starts at the next 64-byte boundary. A live shard has
three u64 words for owner (index plus one), flags and revision, followed by
counters and 80-byte caches. A bitmap follows, with one bit per 8-byte
data word, rounded up to whole u64 words. Round the stride up to 64 bytes.
Shard flag 3 indicates overflow with this bitmap. Allocation updates mark
their observation count, and ICP updates mark their total. Valid maxima
in other fields survive. Readers also accept legacy strides and flag 1,
where only an allocation observation count can carry its overflow sentinel.

The two snapshots follow the live array. Each contains a 64-byte prefix
(sequence, checksum, loss and five telemetry readings) and a full array of
shards. Only the five observed measurements have known bits set. The
immutable FNV-1a-64 checksum covers bytes [0,152) and [192,directory).
The snapshot checksum covers its sequence and bytes from offset 16 to its
end. These checks detect accidental damage. The embedded S1 catalog also
has its own BLAKE3 checksum.

Registration publishes ownership with release semantics. The reader uses
acquire loads and copies atomic words. Compound updates bracket changes
with odd and even revisions. A busy shard can retain its preceding prefix
with a loss flag. The writer invalidates the other slot before filling it,
then commits its sequence last. Unix uses shared mmap with asynchronous
periodic flush and synchronous final flush. Windows uses a file mapping,
view flush and final handle flush.

The runtime leaves signal dispositions to the application. A signal handler
may call only `kpgo_request_checkpoint` from this API. It sets a lock-free
flag for the timer. Immediate termination can prevent that request from
running. SIGKILL executes no handler. Recovery selects the highest valid
committed sequence. Before the first commit it can salvage OS-preserved
live cells and omit interrupted compound updates. Every recovery uses
source 5 and the recovered and incomplete flags. Unknown loss magnitude
stays unspecified through the quality flags. No guarantee extends to
arbitrary storage failure or the last instructions before termination.

The state progresses from INITIALIZING to ACTIVE, FINALIZING and COMPLETE
or PARTIAL. The reducer verifies a reopened staging file before atomic
publication through `publish_profile`. Failure leaves the raw file available.
A completed raw file and its published profile describe the same run and
must never both contribute to a merge.

## Indirect calls

Each shard retains four address and count pairs per site. A miss fills an
empty slot or decrements all four counts and records one eviction. The
reducer resolves retained addresses by binary search, accumulates by symbol
digest across shards and ranks once by descending count then digest. Only
the top four survive. The full total minus retained mass is `other`,
including unresolved targets. Evictions and truncation set approximation
flag 0x40. Canonical output contains only symbol digests and counts.

## Runtime archives and coverage

The default remains `kova_rt_core`. Configure one application variant at a
time. Supply compatible LLVM `clang` and `llvm-link` binaries through
`KOVA_PGO_CLANG` and `KOVA_PGO_LINK` if discovery needs help.

```sh
cmake -S . -B "$b" -DKOVA_PGO_RUNTIME=train
cmake --build "$b" --target kova_rt_core_train kova_train
# Run the instrumented image with the matching registration table.
cmake -S . -B "$b" -DKOVA_PGO_RUNTIME=use \
  -DKOVA_PGO_RUNTIME_PROFILE="$PWD/train.kpgo"
cmake --build "$b" --target kova_rt_core_use
```

The archive planner takes its v2 target from a map produced by the same
compiler at the default native debug settings. For other deployment settings,
pass `-DKOVA_PGO_TARGET_MAP=/absolute/path/to/app.kpgo.map` to both CMake
configurations. This binds training and use to the same application target,
including its runtime, CPU, calling convention and proof configuration.

Link the application with `kova_rt_selected_core` in the core position.
For manual linkage substitute the selected archive for the normal core.
Only training needs `libkova_train.a`. Stage-1 itself keeps the normal
core. The use archive attaches LLVM function-entry counts only after
target, signature, CFG and shape matching. It rejects incomplete profiles.

Each `kpgo/<mode>/` directory holds `members.txt`, per-root coverage and
catalog fragments, and the canonical `runtime.kpgo`. The training archive
provides default offset constants for that runtime-only catalog. A combined
image must supply all `kpgo_offset_<site-key>` constants for its own sorted
catalog before extracting the archive's fallback table. Also supply
`const unsigned char *kpgo_linked_catalog(void)` returning the combined
catalog's 32 checksum bytes at offset 80. The generated default table
exports this function. Each instrumented member registers the digest in
a constructor with a strong reference to the provider. Missing providers
fail to link. Null, conflicting and mismatched digests prevent mapping
and TLS activation. Set `kpgo_config.application_only` only for images
without instrumented archive members. Bound images reject that opt-out.
`KOVA_PGO_RUNTIME_MODULES` selects a development
subset by member stem.

**Coverage is partial.** Stage-1 exports CBPIR only for the object root.
The archive planner instruments proven root entries, including generic
linkages, and preserves imported modules. It applies no package-wide
`std.*` or `rt.*` exclusion. It skips training, domain boot and telemetry
hooks. Roots containing `@no_pgo`, constant-time or sensitive markers are
conservatively excluded as a unit pending typed compiler metadata. This
slice does not add HIR recognition of new annotations. Imported bodies,
non-entry archive sites, application probe lowering and automatic variant
selection remain compiler integration work. C-only PAL code contributes no
CBPIR coverage. `KOVA_PGO_REQUIRE_RUNTIME=ON` rejects partial variant builds.

## Verification

The native CTest gate builds the C99 client, Kova codec and linked training
application on Unix and Windows. Unix also runs sanitizer fixtures. It exercises
worker exhaustion, fork isolation, zero-trip loops, switch counts, ICP,
allocation histograms, overflow, early exit, torn snapshots and malformed
catalogs. Unix repeats each of SIGKILL, SIGTERM, abnormal exit and interruption
at the production rename 100 times. Windows exercises TerminateProcess
and abnormal exit with the same recovery checks. The harness owns every terminated process.
The test configures both production archive targets for
`sync_wait_core_exports`. It links and runs `member.c` against the train
archive and collector, recovers the raw run with the CMake-built tool,
then builds and runs the use archive with the resulting exact profile.
An offsets-only link must fail with a missing catalog provider.
MinGW cross-checks the Windows sources and links the mapping fixture when
available. Native Windows execution and its crash repetition gate require
a Windows runner.
