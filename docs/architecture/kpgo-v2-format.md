# Kova structural profiles, version 2

PGO-S1 supplies compiler APIs and fixtures. The existing v1 JSON reader and CLI
remain separate. A v1 key derived from LLVM text cannot identify a v2 site.

## Freezing the catalog

Freeze each validated CBPIR v1 module before profile transformations. The
48-byte function declaration, pod and section directory keep their existing
layouts. Use `cbpir_reachable_catalog` for the partitioner's local reachability
policy or `cbpir_pgo_catalog_view` with the whole-program mask for a package.
`cbpir_pgo_catalog` accepts a blob already restricted to the desired definitions.

The producer supplies a FuncId-indexed map of `PgoDeclaration` overrides.
Supply the canonical generic argument encoding, parent and explicit role for
generated functions. Roles 1 through 7 mean INIT, INIT_IN_PLACE, RAW_INIT,
VINIT, SYNC_THUNK, RESUME and DESTROY. Zero means ordinary. Set `excluded`
for generated training initialization, bootstrap domain entry and audited
no-PGO declarations. The catalog skips declarations without bodies, imports,
externs and the training package `rt.obs.kpgo`. Other runtime, library and
application packages follow the same rules.

Block lists and nested expression trees drive traversal. The catalog numbers
reachable blocks in reverse postorder and definitions in dependency order
within those blocks. Switches visit default first and sort resolved literals
by selector signedness. A flat match with distinct unbound literal arms and
a final unbound default can use a single switch. Other matches keep separate
guard decisions. `permutation_start` indexes the catalog's canonical-to-original
edge vector. Repeated destinations still have separate positions.

All digests are BLAKE3-256. Hash frames start with a raw ASCII domain. Within
a frame, variable strings have a u32 byte length, integers are little-endian
and digests are raw. The domains have the prefix `kova.kpgo.`.

| Domain suffix | Contents |
|---|---|
| fn.v2 | package, declaration or parent, concrete arguments, parameter types and modes, return type, calling flags, effects, role |
| cfg.v2 | canonical blocks, roots, tails, cleanup edges, typed operations, operands, constants and cleanup bindings |
| sym.v2 | canonical linkage symbol |
| shape.v2 | CFG digest, u16 opcode, u16 subsite, u32 edge count, truncated to the first 16 digest bytes |
| site.v2 | package, signature digest, CFG digest, u32 ordinal, u8 kind, 16-byte shape |
| catalog.v2 | site keys in canonical function and ordinal order |
| compat.v2 | anchor version, triple, pointer bytes, ABI, Manager semantics, PCO digest, coroutine semantics, calling convention and target features |
| builds.v2 | sorted unique raw build digests from the run records |

FuncId, local instruction index, CGU, source spans, LLVM version, branch hints
and lowering addresses stay out of persisted site keys. The same catalog
digest can accompany different local coordinates. Use the current artifact's
catalog for matching and partitioning.

## Container

Integers are unsigned little-endian. Text is UTF-8. No alignment or trailing
bytes are allowed. Kova APIs use binary-safe String snapshots, including for
digests. Slice binary fields with raw byte operations.

| Offset | Bytes | Header field |
|---:|---:|---|
| 0 | 4 | ASCII KPGO |
| 4 | 2 | version 2 |
| 6 | 2 | header size 160 |
| 8 | 4 | flags |
| 12 | 2 | anchor version 2 |
| 14 | 1 | endian marker 1 |
| 15 | 1 | pointer bytes, 4 or 8 |
| 16 | 8 | entire file size |
| 24 | 16 | four u32 counts for functions, sites, runs, slow records |
| 40 | 4 | two u16 lengths for triple and runtime ABI |
| 44 | 4 | encoding 1 |
| 48 | 32 | compatibility digest |
| 80 | 32 | BLAKE3 of entire file with this field zero |
| 112 | 32 | build-set digest |
| 144 | 8 | dropped observations |
| 152 | 8 | zero |

Flag bits 0 through 6 indicate exact, sampled, partial recovery, merged,
incomplete attribution, overflow and target approximation. Other bits are
invalid. Evidence sources 1 through 5 mean exact, KOBS, hardware PC, hardware
branch and recovered exact.

After the header come the triple and ABI bytes followed by four dense tables.
All sort keys are strictly increasing. Digest and text comparisons use unsigned
byte order.

1. **Run** stores three 32-byte digests for run, build and workload, u32 weight,
   u8 source, u8 quality, two zero bytes and u64 duration in nanoseconds.
   Sort these 112-byte records by run digest.
2. **Function** stores signature, CFG and symbol digests, u32 first site and
   count, u16 package and symbol lengths, then both strings. The fixed part is
   108 bytes. Sort by package, signature and CFG. Site ranges partition the
   complete site table, including separate channels.
3. **Site** stores u32 function index and ordinal, u8 kind and source, u16
   quality, u32 payload length, 16-byte shape, u64 observed and lost counts,
   then payload. Sort by function, ordinal, kind and source. The fixed part
   is 48 bytes.
4. **Slow** stores u8 scope and source, u16 known mask, u32 function and ordinal,
   four zero bytes and twelve u64 readings. Sort by scope, function, ordinal
   and source. Each record is 112 bytes.

All payload counters are u64.

| Kind | Payload |
|---|---|
| 1 FnEntry | entries |
| 2 CondBranch | true, false |
| 3 SwitchCase | u32 edge count including default, then one count per edge |
| 4 IndirectCall | total, other, u8 k, seven zero bytes, k pairs of 32-byte symbol digest and count |
| 5 LoopHeader | entries including zero trips, iterations, completed exits including break |
| 6 AllocSize | count, sum, peak, u16 bucket count 65, then 65 counts |

ICP retains at most four distinct targets in decreasing count order, breaking
ties by increasing digest. Total equals other plus retained mass. Bucket zero
contains zero sizes. Positive sizes use their bit length as the bucket index.

Slow scopes 0 through 3 represent process, package, function and site. Absent
indices use 0xffffffff. Package records name the first function in the package.
Reading bits in order denote chunk growth, oversized, cold error allocations,
stackless suspends, stackless fallbacks, allocation attempts, error operations,
coroutine invocations, attributed observations, lost observations, peak bytes
and requested bytes. A clear bit requires a zero field and means unknown.

The decoder limits files to 512 MiB, functions to 2 million, sites to 8 million,
runs and switch edges to 65,536 each and individual names to 65,535 bytes.
Use `kpgo_decode_v2(wire, None)` for inspection. Profile use supplies
`Some(target)`. The caller destroys returned profiles, catalogs and reports
once. A report owns its plan. The catalog retains the switch permutation.
Destroy the returned layout vector separately.

## Merge and lowering

`kpgo_merge` accepts weighted wire snapshots with weights 1 through 1,000,000.
It checks exact arithmetic before multiplying, rejects duplicate runs,
remaps function and package indices and keeps incompatible revisions distinct.
Counters and observation losses use weighted sums. Peaks use maxima. Slow
readings stay known only when every contributing record knows them. ICP is
reduced once per channel after aggregation. Intermediate top-four truncation
can lose target identity, so arbitrary multi-level ICP merges are approximate.
Ordinary weighted sums are associative when weights are propagated.

`kpgo_match` returns a typed plan and overall, standard library, runtime and
application summaries. A zero denominator yields None. The warning threshold
is 70 percent for function, edge and exact entry-mass coverage. Strict mode
checks the specified overall function threshold. Pass the absent guard map
keyed by logical site digest. Absent evidence has no counts and cannot restore
a removed guard.

Each evidence range points into a flat u64 vector in payload order without
wire lengths or padding. ICP counts start with total and other. Exact retained
target identities also supply call affinity. Add measured direct edges using
canonical symbol digests. Estimated edges do not supply measured weights.
`cbpir_pgo_layout` returns directed chains bounded by 64 KiB estimated text.
Explicit temperatures take precedence and conflicts are recorded. The
profiled partitioner applies cluster placement before inline expansion and
keeps the entry and vtables in shard zero. Backend FuncIds remain sorted.

## Reproduction

With a built compiler in KOVA_BIN and Python's blake3 package installed, run

```sh
python3 -B -m unittest discover -s tests/wave053/pgo_s1 -v
```

The merge harness emits the hex-encoded golden profile. The independent
reader compares it with `bridge.json`, which describes the logical counter
vectors for bridge consumers. The fixture uses synthetic identities.
