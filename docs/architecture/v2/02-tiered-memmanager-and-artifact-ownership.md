# SDD-02 — Kova Compiler v2
## Five-Tier `MemManager`, Structural `InternPool`, Immutable Publication, Segmented Builders and Unified Artifact Storage

| Document attribute | Value |
|---|---|
| Specification | SDD-02 |
| Status | Proposed implementation contract |
| Repository pin | `30b0659ada4e5d5712a3aa9e89b92d16df6f14cb` |
| Implementation target | Compiler v2 core and persistent daemon |
| Reference configuration | 8 CPU workers, 384 MiB soft, 512 MiB hard |
| Compatibility policy | Breaking replacement of compiler-internal storage APIs and invalidation of incompatible caches |
| Wire-format decision | Preserve the existing `KSYS1` v2 envelope. Replace its eager consumption model and upgrade embedded export metadata. |
| Inspection mode | Read-only source inspection. No files modified, builds executed, tests executed or commits created. |

The specification distinguishes **existing APIs**, verified against the pinned sources, from **proposed APIs**, which require implementation. Kova declarations below specify the proposed interfaces. Function bodies are omitted where the accompanying algorithm defines their behavior.

All file references are relative to the pinned repository.

---

# 0. Architectural decision

## 0.1 Governing invariant

Every published compiler result must have an immutable owner independent of the worker, request and scratch arena that computed it.

This applies equally to syntax trees, declaration indices, semantic facts, function PIR, diagnostic batches, code-generation summaries and sysroot metadata.

The governing requirements are established in:

- `docs/architecture/compiler-v2-query-mem-blueprint.md:57-74`
- `docs/architecture/compiler-v2-query-mem-blueprint.md:76-92`
- `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:10-16`
- `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:72-93`

## 0.2 Mandatory deletions

The explicit breaking-upgrade mandate supersedes the compatibility-facade recommendation in Part 1, line 74, and the transitional adapter strategy in Part 2, line 138, for the storage subsystems covered by this document.

| Existing implementation | Disposition | Replacement |
|---|---|---|
| `compiler/storage/region.kova` | Delete | `std.mem.scope_arena.ScopeArena`, compiler tier policy |
| `compiler/storage/vec.kova` | Delete | `ArenaVec`, `FixedSlice`, `SegmentedBuilder`, `OwnedVec` |
| `compiler/storage/map.kova` | Delete | Reclaimable `OwnedMap` |
| `compiler/storage/bytes.kova` | Delete | Typed byte builders, `OwnedVec[u8]`, immutable byte leases |
| `compiler/storage/owned.kova` | Delete | Ledger-backed owned containers |
| `compiler/storage/storage.kova` | Delete | Native `std.mem` primitives |
| `HirInternPool` | Delete | Generation-scoped structural `InternPool` |
| `PkgExports.merge_from` | Delete | Indexed direct dependency resolution |
| Export clone/encode/decode detachment | Delete | Direct island construction and freeze |
| Worker-backed daemon query results | Delete | Independently retained frozen artifacts |
| `BuildCas` byte-storage implementation | Consolidate | `ArtifactStore` |
| `FlatCasStore` | Delete | Bounded `ArtifactStore` mirror |
| Independent CAS singleflight tables | Consolidate | Store-owned writer coordination |
| Eager sysroot hydration | Delete | `SysrootBundle` and lazy module leases |

No compatibility aliases such as `type DomainVec[T] = OwnedVec[T]` are permitted in the completed architecture.

## 0.3 Target module topology

The topology follows the L0–L9 dependency direction in `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:54-70`.

```text
L9  CompilerHost / CLI / daemon / LSP
     │
     ├── L8  sysroot / build / workspace services
     │        │
     ├── L3–L7  semantic, PIR and backend providers
     │        │
     ├── L2  QueryRuntime ─────────── ArtifactStore
     │        │                           │
     ├── L1  storage / resource / artifact.api
     │        │
     └── L0  IDs / canonical keys / errors / target contracts
              │
            std.mem
```

Proposed physical layout:

```text
compiler/
  core/
    ids.kova
    stable_keys.kova
    storage_errors.kova

  storage/
    memory_root.kova
    pressure.kova
    charge.kova
    fixed_slice.kova
    arena_vec.kova
    segmented_builder.kova
    owned_vec.kova
    owned_map.kova
    island_builder.kova
    frozen_artifact.kova
    scratch.kova
    worker_memory.kova

  intern/
    intern_pool.kova
    segments.kova
    structural_keys.kova
    generation.kova

  artifact/
    api.kova
    store.kova
    gc_pin.kova
    singleflight.kova
    mirror.kova
    disk.kova
    host_io.kova

  sysroot/
    bundle.kova
    directory.kova
    module_lease.kova
    validator.kova
```

`CompilerMemoryRoot` is a resource owner and policy coordinator. It does not implement `std.mem.MemManager`, whose contract requires `NoDrop` and exposes manager-level allocation and reset operations (`std/mem/mem.kova:510-525`).

---

# 1. Tiered memory hierarchy and pressure control

## 1.1 Verified primitive behavior

| Primitive | Behavior relevant to this design | Evidence |
|---|---|---|
| `MemLedger` | Hierarchical charging with rollback on ancestor rejection | `std/mem/ledger.kova:394-417` |
| `MemLedger.transfer_to` | Transfers exclusively owned charges without charging shared ancestors twice | `std/mem/ledger.kova:437-455,876-881` |
| Ledger pressure | Existing enum has three levels | `std/mem/ledger.kova:79-89` |
| Reclaim hook | Invoked synchronously on hard-limit collision | `std/mem/ledger.kova:91-96,517-550` |
| `LedgerQuota` | Reserves wholesale tickets and returns slack | `std/mem/ledger.kova:1114-1157,1175-1254` |
| `ScopeArena` | Automatically binds the current ledger through `with_policy` | `std/mem/scope_arena.kova:414-435` |
| `ChunkPool` | Idle blocks transfer their charge from the leaf to the root | `std/mem/chunk_pool.kova:95-110` |
| `BudgetArenaMgr` | Allocates independent backing and maintains its own limit | `std/mem/mem.kova:950-985,1025-1059` |
| `MutIsland` | A supplied manager contributes a budget to a separate native arena | `std/mem/mem.kova:290-294,375-415` |
| `EpochDomain` | Its budget excludes transitive payloads | `std/mem/epoch_domain.kova:1-2,128-143` |

These behaviors determine the charging strategy. Charging every allocation through an additional compiler guard would double-account several standard managers.

## 1.2 Reference budgets

All configuration sizes are exact byte counts. One MiB equals `1,048,576` bytes.

| Domain | Soft | High | Hard | Ownership |
|---|---:|---:|---:|---|
| Process root | 384 MiB | 448 MiB | 512 MiB | CompilerHost |
| T0 | 32 MiB | 40 MiB | 48 MiB | Coordination, control structures, leases, snapshot machinery |
| T1 | 64 MiB | 80 MiB | 96 MiB | Intern generations and structural indices |
| T2 | 160 MiB | 192 MiB | 224 MiB | Frozen artifacts, immutable buffers, artifact mirror |
| T3 | 64 MiB | 80 MiB | 96 MiB | Request and per-query execution scratch |
| T4 | 32 MiB | 40 MiB | 48 MiB | Worker-local reusable storage |

The soft and hard limits originate from Part 1, lines 60–68. The intermediate High thresholds are an SDD-02 decision.

The five child hard limits sum to 512 MiB. Their soft limits sum to 352 MiB. The remaining 32 MiB of root soft headroom accommodates root-charged idle chunks and uneven phase demand.

The root hard limit always has final authority.

## 1.3 Exact configuration types

**Proposed — `compiler/storage/memory_root.kova`**

```kova
package kova.storage.memory_root

import std.bytes.bytesize.{ByteSize}
import std.mem.ledger.{MemLedger, LedgerErr}
import std.mem.pinned_buffer.{PinnedBuffer}

pub enum MemoryTier {
    T0,
    T1,
    T2,
    T3,
    T4,
}

pub enum PressureLevel {
    Normal,
    Soft,
    High,
    Hard,
}

@repr(.c)
pub struct TierLimit {
    pub soft: i64,
    pub high: i64,
    pub hard: i64,
}

pub struct TierBudgetConfig {
    pub root: TierLimit,
    pub t0: TierLimit,
    pub t1: TierLimit,
    pub t2: TierLimit,
    pub t3: TierLimit,
    pub t4: TierLimit,

    pub worker_count: u32,
    pub max_query_depth: u32,

    pub worker_scratch_soft: i64,
    pub worker_scratch_hard: i64,
    pub oversized_grant_max: i64,

    pub scratch_first_chunk: i64,
    pub quota_quantum: i64,

    pub intern_segment_bytes: i64,
    pub mirror_soft_bytes: i64,
    pub mirror_hard_bytes: i64,

    pub snapshot_budget_bytes: i64,
    pub cleanup_reserve_bytes: i64,
}
```

Reference defaults:

```kova
pub fn debug_eight_workers() -> TierBudgetConfig {
    return TierBudgetConfig {
        root: TierLimit {
            soft: 402653184,
            high: 469762048,
            hard: 536870912,
        },
        t0: TierLimit {
            soft: 33554432,
            high: 41943040,
            hard: 50331648,
        },
        t1: TierLimit {
            soft: 67108864,
            high: 83886080,
            hard: 100663296,
        },
        t2: TierLimit {
            soft: 167772160,
            high: 201326592,
            hard: 234881024,
        },
        t3: TierLimit {
            soft: 67108864,
            high: 83886080,
            hard: 100663296,
        },
        t4: TierLimit {
            soft: 33554432,
            high: 41943040,
            hard: 50331648,
        },

        worker_count: 8,
        max_query_depth: 64,

        worker_scratch_soft: 8388608,
        worker_scratch_hard: 12582912,
        oversized_grant_max: 33554432,

        scratch_first_chunk: 65536,
        quota_quantum: 262144,

        intern_segment_bytes: 1048576,
        mirror_soft_bytes: 8388608,
        mirror_hard_bytes: 16777216,

        snapshot_budget_bytes: 201326592,
        cleanup_reserve_bytes: 2097152,
    }
}
```

Configuration validation must establish:

1. `0 < soft ≤ high ≤ hard ≤ i64::MAX`.
2. Every tier hard limit is within the root hard limit.
3. All multiplication and addition use checked arithmetic.
4. `worker_count > 0`.
5. `1 ≤ max_query_depth ≤ 64`.
6. Intern segment capacity is one of 1, 2 or 4 MiB.
7. Mirror and snapshot limits are bounded by T2.
8. The cleanup reserve is contained within T0.
9. Configuration cannot disable accounting through zero or negative limits.

The compiler's four-level `PressureLevel` lives in its own module to avoid collision with `std.mem.ledger.PressureLevel`.

## 1.4 Root and domain ownership

```kova
pub enum MemErr {
    InvalidConfig,
    InvalidLayout,
    Overflow,
    BudgetExceeded,
    OutOfMemory,
    CapacityExceeded,
    StaleHandle,
    GenerationMismatch,
    GenerationExhausted,
    InvalidPublication,
    InvalidRange,
    RecursionLimit,
    PressureBlocked,
    Cancelled,
    DeadlineExceeded,
    Busy,
    Closed,
}

@unique
pub struct PressureController {
    signals: PinnedBuffer[u64],
    levels: [6]PressureLevel,
    cooldown: [6]u32,
    checkpoint_seq: u64,
}

@unique
pub struct CompilerMemoryRoot {
    config: TierBudgetConfig,

    process: MemLedger,

    t0: MemLedger,
    t1: MemLedger,
    t2: MemLedger,
    t3: MemLedger,
    t4: MemLedger,

    control: MemLedger,
    mirror: MemLedger,

    cleanup: PinnedBuffer[u8],
    pressure: PressureController,

    admitting: bool,
}

@unique
pub struct WorkspaceMemory {
    id: u64,
    control: MemLedger,
    artifacts: MemLedger,
    scratch: MemLedger,
}

@unique
pub struct RequestMemory {
    id: u64,
    control: MemLedger,
    scratch: MemLedger,
}

impl CompilerMemoryRoot {
    pub fn create(
        config: TierBudgetConfig
    ) -> Result[CompilerMemoryRoot, MemErr]

    pub fn tier(self, tier: MemoryTier) -> MemLedger

    pub fn open_workspace(
        self,
        id: u64
    ) -> Result[WorkspaceMemory, MemErr]

    pub fn pressure_level(
        self,
        tier: MemoryTier
    ) -> PressureLevel

    pub fn close_admission(mut self) -> void

    pub fn shutdown(
        move self
    ) -> Result[void, MemErr]
}

impl WorkspaceMemory {
    pub fn open_request(
        self,
        id: u64
    ) -> Result[RequestMemory, MemErr]
}
```

`CompilerMemoryRoot.tier()` returns `MemLedger.retain()`. Returning a copy of the underlying control address is prohibited.

The existing ownership operations are defined at `std/mem/ledger.kova:779-828`.

### Ledger tree

```text
process
│
├── T0
│   ├── control
│   ├── cleanup reserve
│   ├── host coordinator
│   └── workspace/<id>/control
│       └── request/<id>/control
│
├── T1
│   ├── generation/<g>
│   │   ├── segments
│   │   └── indices
│   └── metadata pages
│
├── T2
│   ├── store/mirror
│   ├── store/read-windows
│   └── workspace/<id>/artifacts
│       ├── source
│       ├── syntax
│       ├── exports
│       ├── facts
│       ├── pir
│       └── snapshot
│
├── T3
│   └── workspace/<id>/scratch
│       └── request/<id>/scratch
│           ├── worker/<id>/ordinary
│           └── grant/<ticket>
│
└── T4
    └── worker/<id>
        ├── object-pools
        ├── reusable-arrays
        └── local-quota
```

A workspace is represented by several ledger branches. A single `MemLedger` node cannot have multiple parents.

Request-owned objects must be charged to the appropriate request branch. Published objects are constructed under their final T2 owner from the beginning.

### Initialization order

1. Validate `TierBudgetConfig`.
2. Construct `MemLedger.root_with_soft`.
3. Construct five children with `child_with_soft`.
4. Construct control and mirror children.
5. Allocate a 2 MiB cleanup buffer under T0 using `PinnedBuffer[u8].try_zeroed_with_ledger`.
6. Allocate stable pressure signal storage.
7. Install reclaim hooks.
8. Initialize worker contexts and store structures.
9. Open admission.

Initialization failure drops completed owners in reverse dependency order.

`MemLedger.root_with_soft` exists at `std/mem/ledger.kova:744-750`. The fallible explicit-ledger buffer constructor exists at `std/mem/pinned_buffer.kova:496-505`.

---

## 1.5 `LedgerChargeGuard`

Explicitly managed backing requires an owning charge.

**Proposed — `compiler/storage/charge.kova`**

```kova
package kova.storage.charge

import std.mem.ledger.{MemLedger, LedgerErr}

@unique
pub struct LedgerChargeGuard {
    ledger: MemLedger,
    bytes: i64,
}

impl LedgerChargeGuard {
    pub fn acquire(
        ledger: MemLedger,
        bytes: i64
    ) -> Result[LedgerChargeGuard, LedgerErr] {
        if bytes < 0 {
            return Err(LedgerErr.InvalidLimit)
        }

        let _ = ledger.try_charge(bytes)?

        return Ok(LedgerChargeGuard {
            ledger: ledger.retain(),
            bytes: bytes,
        })
    }

    @no_alloc
    @no_suspend
    pub fn charged_bytes(self) -> i64 {
        return self.bytes
    }

    @no_alloc
    @no_suspend
    pub fn transfer(
        mut self,
        destination: MemLedger
    ) -> bool {
        if !self.ledger.transfer_to(destination, self.bytes) {
            return false
        }

        self.ledger = destination.retain()
        return true
    }

    @no_alloc
    @no_suspend
    pub fn shrink_to(
        mut self,
        bytes: i64
    ) -> bool {
        if bytes < 0 || bytes > self.bytes {
            return false
        }

        let released = self.bytes - bytes
        self.bytes = bytes

        if released > 0 {
            self.ledger.uncharge(released)
        }

        return true
    }
}

impl Drop for LedgerChargeGuard {
    fn drop(move self) -> void {
        let LedgerChargeGuard {
            ledger: move ledger,
            bytes: bytes,
        } = move self

        if bytes > 0 {
            ledger.uncharge(bytes)
        }
    }
}
```

### Guard invariants

- A guard owns exactly one outstanding charge.
- Every successful acquisition has exactly one corresponding uncharge.
- A failed acquisition creates no guard.
- A guard can move between owners.
- A guard cannot be cloned.
- `transfer()` is valid only under exclusive ownership.
- `shrink_to()` is valid only after the corresponding backing has actually been released.
- The backing owner must release its memory before dropping the guard.
- Retaining immutable data never creates another charge for the same allocation.

A `LedgerQuota.transfer_out()` integration must construct its guard through a private `from_transferred_charge` constructor. Calling `acquire()` afterward would charge the bytes twice.

The existing quota handoff semantics are explicit at `std/mem/ledger.kova:1193-1204`.

---

## 1.6 Accounting matrix

| Allocation | Accounting mechanism | Release mechanism |
|---|---|---|
| `ScopeArena` chunks | Automatic current-ledger charging | Reset, drop, or transfer to idle `ChunkPool` |
| `PinnedBuffer[T]` | Automatic explicit-ledger charging | RAII |
| `ObjectPool[T]` storage | Automatic explicit-ledger charging | RAII |
| `PagePool` slab | Automatic explicit-ledger charging | Last pool/guard owner |
| `BudgetArenaMgr` segment | Explicit `LedgerChargeGuard` | Segment destruction |
| `MutIsland` backing | Explicit pre-admission guard | Builder cancellation or final frozen release |
| `FrozenIsland` backing | Same guard transferred from builder | Final shared external owner |
| `BoundedArena` | Explicit guard or quota ticket | Wrapper destruction |
| `EpochDomain` node | Explicit T0 control accounting | Final node release |
| Epoch transitive data | Independent owning charge | Last transitive payload owner |
| CAS immutable resident bytes | T2 ledger-backed buffer | Last retained byte owner |
| File mapping | Explicit resident-window grant | Unmap, then release guard |
| Ledger and refcount control blocks | T0 control accounting | Corresponding control lifetime |

`PagePool.evict_clean_up_to()` recycles frame slots within a preallocated slab. It leaves the slab's ledger charge unchanged (`std/mem/page_pool.kova:401-416`).

A pressure controller must report the actual released ledger bytes. Counting recycled pages as reclaimed bytes is incorrect.

### Control-plane accounting

Existing standard-library control structures use independent state allocations. Examples include:

- Ledger control allocation of 192 bytes, `std/mem/ledger.kova:51-53,641-651`.
- Frozen slot control allocation of 96 bytes, `std/mem/frozen_version_slot.kova:12-13,155-165`.
- Epoch control allocation of 40 bytes, `std/mem/epoch_domain.kova:45-56`.
- Shared-handle cells, `std/mem/shared_handle.kova:406-432`.

Introduce a T0 control-accounting facility in `std.mem` for these allocation sites. It receives a retained control ledger at host initialization and uses the existing sized allocation/free helpers.

The root ledger's own control block is the single bootstrap exception. Record its 192 bytes separately as `bootstrap_control_bytes`. The remaining ledger hierarchy must be charged after the root exists.

This distinction also applies to RSS verification. Ledger usage measures admitted compiler-managed capacity. Process RSS includes additional runtime, allocator, thread-stack and executable memory.

---

## 1.7 Pressure controller

### Computation

The compiler derives its four pressure levels independently from the standard library's three-level enum.

```kova
@pure
@no_alloc
@no_suspend
pub fn classify_pressure(
    used: i64,
    limit: TierLimit,
    rejected: bool
) -> PressureLevel {
    if rejected || used >= limit.hard {
        return PressureLevel.Hard
    }
    if used >= limit.high {
        return PressureLevel.High
    }
    if used >= limit.soft {
        return PressureLevel.Soft
    }
    return PressureLevel.Normal
}
```

The effective level for an operation is the maximum level of its leaf, tier and process root.

A successful charge reaching the hard limit remains valid. The Hard state blocks subsequent discretionary allocation.

A rejected allocation raises Hard immediately, including when current usage is below the hard limit because the rejected allocation was large.

### Hysteresis

Escalation is immediate. De-escalation requires two consecutive scheduler checkpoints below the applicable threshold minus 5% of the domain hard limit.

The process root and each of the five tiers maintain separate state.

### Synchronous hook

Existing hook registration uses:

```kova
pub type SyncReclaimFn = @no_suspend fn(i64, i64) -> i64
```

Source: `std/mem/ledger.kova:91-96,830-874`.

The proposed compiler callback uses a stable address into a fixed-size T0 `PinnedBuffer[u64]`.

Each signal record occupies 64 bytes.

```kova
@repr(.c)
pub struct PressureSignal {
    pub request_seq: u64,
    pub last_needed_bytes: u64,
    pub reject_count: u64,
    pub pending: u64,
    pub reserved: [4]u64,
}

@no_alloc
@no_suspend
fn compiler_reclaim_hook(
    ctx: i64,
    needed_bytes: i64
) -> i64
```

The callback may perform only:

1. Atomic publication of the allocation shortfall.
2. Atomic increment of the pressure sequence.
3. Setting a pending-reclamation flag.
4. Optional non-blocking release of already-detached idle storage.
5. Returning the number of bytes synchronously released.

The initial implementation is signal-only and returns zero. The failed allocation propagates to a checkpoint where the scheduler can reclaim and retry.

The hook must never:

- Acquire a blocking lock or cooperative mutex.
- Perform disk operations.
- Allocate.
- Call an arbitrary destructor.
- Invoke a query.
- Wait for a worker.
- Replace or clear its own ledger hook.
- Claim speculative reclamation.

The standard ledger already drains the scope pool before invoking user reclamation hooks (`std/mem/ledger.kova:517-545`).

### Scheduler checkpoint interface

```kova
pub struct ReclaimReport {
    pub before_bytes: i64,
    pub after_bytes: i64,

    pub mirror_evictions: u64,
    pub query_evictions: u64,
    pub released_frames: u64,
    pub reclaimed_epochs: u64,
    pub released_slabs: u64,
    pub cancelled_background_jobs: u64,
}

pub trait PressureTarget {
    pub fn checkpoint_reclaim(
        mut self,
        tier: MemoryTier,
        level: PressureLevel,
        target_bytes: i64
    ) -> Result[ReclaimReport, MemErr]
}
```

The host registers typed implementations at composition time. The storage layer does not import `QueryDb`, HIR or backend packages.

### Required actions

| Level | Admission | Reclamation |
|---|---|---|
| Normal | Full configured concurrency | Normal bounded caches |
| Soft | Stop speculative warmup | Flush quota slack, trim idle frame caches, reduce mirror to soft limit |
| High | Reduce background concurrency by 50% | Evict unpinned query results, release idle worker slabs, rotate eligible intern generations, reclaim retired versions |
| Hard | Close discretionary admission | Cancel superseded work, drain pools, release unpinned caches, retry once after measurable progress |

A Hard retry that cannot make progress returns `MemErr.BudgetExceeded` or `MemErr.PressureBlocked`.

Resource pressure must never change semantic results, diagnostic ordering or persistent cache identities.

---

## 1.8 `EpochDomain` accounting

`EpochDomain` is optional for read-mostly metadata with a single publisher. Workspace publication uses `FrozenVersionSlot`.

The current epoch implementation allocates each version node using:

```text
node_bytes = 24 + align_of[T] - 1 + size_of[T]
```

Source: `std/mem/epoch_domain.kova:63-90`.

The existing implementation stores only a version-count budget. SDD-02 adds explicit ledger ownership for the node allocation.

**Proposed standard-library addition**

```kova
impl[T] EpochDomain[T] {
    pub fn with_budget_and_ledger(
        name: String,
        budget: ByteSize,
        move control_ledger: MemLedger,
        move initial: T
    ) -> Result[EpochDomain[T], EpochErr]
}
```

The internal node layout becomes:

| Offset | Type | Field |
|---:|---|---|
| 0 | `u64` | Pin count |
| 8 | `u64` | Version |
| 16 | `i64` | Next node |
| 24 | `i64` | Retained ledger control |
| 32 | `i64` | Charged node bytes |
| 40 onward | Aligned `T` | Payload |

The new allocation size is `40 + align_of[T] - 1 + size_of[T]`.

Final release performs:

1. Drop the stored payload.
2. Free the node through the ledger-sized free helper.
3. Release the retained ledger control.

Transitive payloads remain independently charged.

```kova
@unique
pub struct EpochArtifact[T] {
    payload: FrozenArtifact[T],
}
```

A published `EpochArtifact[T]` owns a retained reference to backing already charged to T2. Its epoch node belongs to T0.

Epoch node retirement must preserve charges while a reader still holds `EpochLease[T]`. The current implementation already distinguishes retirement and final release at `std/mem/epoch_domain.kova:93-113,193-220,240-253`.

---

# 2. Container and builder architecture

## 2.1 Root cause of geometric retention

`DomainVec.try_push()` doubles capacity when full (`compiler/storage/vec.kova:106-118`).

The native runtime independently applies geometric growth:

```c
if (buffer->cap <= max_cap / 2 && capacity < buffer->cap * 2)
    capacity = buffer->cap * 2;
```

It then allocates new storage, copies the old prefix and conditionally frees the old allocation only for heap-backed storage.

Evidence:

- `runtime/native/rt_collections.c:139-161`
- `runtime/native/rt_collections.c:174-180`
- `compiler/storage/storage.kova:48-58`
- `compiler/storage/map.kova:137-153,179-206`

For capacities `8, 16, 32, …, C`, the arena retains approximately:

```text
retained capacity = 2C − 8
```

At `C / 2 + 1` live elements, retained capacity approaches four times the live payload.

The replacement prohibits reallocating containers inside bump arenas.

## 2.2 Three container families

| Family | Growth | Storage | Ownership | Typical use |
|---|---|---|---|---|
| `FixedSlice[T]`, `ArenaVec[T]` | None | One `ScopeArena` allocation | Frame | Known-length worklists, adjacency arrays |
| `SegmentedBuilder[T]` | Append chunks | `ScopeArena` | Frame | AST rows, instructions, export tables |
| `OwnedVec[T]`, `OwnedMap[K,V]` | Reclaimable | `PinnedBuffer` | RAII | Hash indices, caches, mutable state |

Compiler-managed POD containers require `BitwiseCopy`.

Raw binary reinterpretation additionally requires `AnyBitPattern` and `NoPadding`, whose meanings are defined in `std/mem/witness.kova:4-15`.

Resource-owning elements use typed `ObjectPool[T]` storage. Growable POD collections store their generation-checked handles.

---

## 2.3 Minimal `ScopeArena` extension

The existing API supports:

```kova
alloc_pod[T: BitwiseCopy](mut self, value: T)
alloc_slice_copy[T: BitwiseCopy](mut self, src: []T)
get_at[T: BitwiseCopy](self, item: ScopeSlice[T], index: i64)
copy_to[T: BitwiseCopy](self, item: ScopeSlice[T], start: i64, dst: []mut T)
```

See `std/mem/scope_arena.kova:501-529,617-640`.

It lacks an efficient initialized-prefix builder over reserved typed storage.

Add one opaque typed block abstraction.

**Proposed — `std/mem/scope_arena.kova`**

```kova
@repr(.c)
@derive(BitwiseCopy)
pub struct ScopeBlock[T] {
    address: i64,
    generation: u64,
}

@repr(.c)
struct ScopeBlockHeader {
    next: i64,
    initialized: u32,
    capacity: u32,
}

impl ScopeArena {
    pub fn alloc_block[T: BitwiseCopy](
        mut self,
        capacity: u32
    ) -> Result[ScopeBlock[T], ArenaErr]

    pub fn block_push[T: BitwiseCopy](
        mut self,
        block: ScopeBlock[T],
        value: T
    ) -> Result[void, ArenaErr]

    pub fn block_append[T: BitwiseCopy](
        mut self,
        block: ScopeBlock[T],
        values: []T
    ) -> Result[void, ArenaErr]

    pub fn block_set[T: BitwiseCopy](
        mut self,
        block: ScopeBlock[T],
        index: u32,
        value: T
    ) -> Result[void, ArenaErr]

    pub fn block_get[T: BitwiseCopy](
        self,
        block: ScopeBlock[T],
        index: u32
    ) -> Result[T, ArenaErr]

    pub fn block_len[T](
        self,
        block: ScopeBlock[T]
    ) -> Result[u32, ArenaErr]

    pub fn block_link[T](
        mut self,
        previous: ScopeBlock[T],
        next: ScopeBlock[T]
    ) -> Result[void, ArenaErr]

    pub fn block_next[T](
        self,
        block: ScopeBlock[T]
    ) -> Result[Option[ScopeBlock[T]], ArenaErr]

    pub fn block_visit[T: BitwiseCopy, R](
        self,
        block: ScopeBlock[T],
        visitor: @no_suspend fn([]T) -> R
    ) -> Result[R, ArenaErr]
}
```

### Block layout

```text
allocation start
   │
   ├── ScopeBlockHeader       16 bytes
   ├── alignment padding      0..align_of[T]-1
   └── T[capacity]            uninitialized suffix
```

```text
data_offset = align_up(16, align_of[T])
data_bytes  = capacity × size_of[T]
block_bytes = data_offset + data_bytes
alignment   = max(8, align_of[T])
```

All calculations use checked operations.

The block abstraction is implemented directly against the existing `scope_state_bump` machinery at `std/mem/scope_arena.kova:212-232`.

Rules:

- Handle generation must equal the arena's current generation.
- `initialized ≤ capacity`.
- `block_push` increments `initialized` only after writing the element.
- Bulk append validates the entire write before copying.
- `block_set` can modify only initialized elements.
- `block_visit` exposes only the initialized prefix.
- `block_link` requires a full previous block, an unlinked tail and a newly allocated empty next block.
- Linking is performed once.
- A linked block cannot be detached or inserted into another chain.
- Reset invalidates all handles.
- Zero-size element types are rejected in compiler containers.

No public raw allocation address or independently usable mutable slice escapes the block API.

### Constructor decision

A new `ScopeArena.with_policy_and_ledger` constructor is unnecessary for the initial implementation.

The existing `MemLedger.with_scope()` plus `ScopeArena.with_policy()` establishes the exact required policy and ledger association.

See `std/mem/ledger.kova:1005-1013` and `std/mem/scope_arena.kova:418-420`.

---

## 2.4 Family A — `FixedSlice[T]` and `ArenaVec[T]`

```kova
@unique
pub struct ArenaVec[T] {
    block: Option[ScopeBlock[T]],
    length: u32,
    capacity: u32,
}

@unique
pub struct FixedSlice[T] {
    block: Option[ScopeBlock[T]],
    length: u32,
}

impl[T: BitwiseCopy] ArenaVec[T] {
    pub fn with_capacity(
        mut arena: ScopeArena,
        capacity: u32
    ) -> Result[ArenaVec[T], MemErr]

    pub fn try_push(
        mut self,
        mut arena: ScopeArena,
        value: T
    ) -> Result[void, MemErr]

    pub fn append(
        mut self,
        mut arena: ScopeArena,
        values: []T
    ) -> Result[void, MemErr]

    pub fn get(
        self,
        arena: ScopeArena,
        index: u32
    ) -> Result[T, MemErr]

    pub fn set(
        mut self,
        mut arena: ScopeArena,
        index: u32,
        value: T
    ) -> Result[void, MemErr]

    pub fn len(self) -> u32

    pub fn capacity(self) -> u32

    pub fn finish(move self) -> FixedSlice[T]
}

impl[T: BitwiseCopy] FixedSlice[T] {
    pub fn len(self) -> u32

    pub fn get(
        self,
        arena: ScopeArena,
        index: u32
    ) -> Result[T, MemErr]

    pub fn visit[R](
        self,
        arena: ScopeArena,
        visitor: @no_suspend fn([]T) -> R
    ) -> Result[R, MemErr]
}
```

### Construction and failure behavior

`with_capacity(0)` produces an empty descriptor without backing.

For positive capacity, construction allocates one block.

```text
try_push:
    require length < capacity
    validate block generation
    initialize one element
    increment length
```

Capacity exhaustion returns `MemErr.CapacityExceeded`. The operation has no growth path.

`finish()` consumes the mutable builder and exposes the initialized prefix as a `FixedSlice`.

Neither type owns arena memory. Their move-only status prevents accidental duplication of mutable builder state.

### Required uses

- Known file counts.
- Precomputed dependency edge counts.
- Dense bitsets and per-function block arrays.
- Exact-sized ABI tables.
- Precomputed string-table directories.
- Module directory construction.

A fixed-size collection that exceeds capacity represents a sizing error or a restartable provider operation. It cannot silently switch to geometric growth.

---

## 2.5 Family B — `SegmentedBuilder[T]`

```kova
@unique
pub struct SegmentedBuilder[T] {
    head: Option[ScopeBlock[T]],
    tail: Option[ScopeBlock[T]],

    length: u32,
    chunk_capacity: u32,
    chunk_count: u32,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct IslandSpan[T] {
    pub byte_offset: u32,
    pub count: u32,
}

impl[T: BitwiseCopy] SegmentedBuilder[T] {
    pub fn new(
        target_chunk_bytes: u32
    ) -> Result[SegmentedBuilder[T], MemErr]

    pub fn try_push(
        mut self,
        mut arena: ScopeArena,
        value: T
    ) -> Result[void, MemErr]

    pub fn append(
        mut self,
        mut arena: ScopeArena,
        values: []T
    ) -> Result[void, MemErr]

    pub fn len(self) -> u32

    pub fn chunk_count(self) -> u32

    pub fn visit_chunks(
        self,
        arena: ScopeArena,
        visitor: @no_suspend fn([]T) -> Result[void, MemErr]
    ) -> Result[void, MemErr]

    pub fn freeze_into_island[R: Copy](
        move self,
        arena: ScopeArena,
        mut destination: IslandBuilder[R]
    ) -> Result[IslandSpan[T], MemErr]
}
```

### Chunk sizing

Default target allocation sizes:

| Element size | Target allocation |
|---|---:|
| 1–8 bytes | 16 KiB |
| 9–64 bytes | 32 KiB |
| 65–256 bytes | 64 KiB |
| Above 256 bytes | 64 KiB minimum, at least one element |

```text
header   = align_up(16, align_of[T])
capacity = max(1, floor((target_bytes − header) / size_of[T]))
```

Large elements require checked enlargement of the block allocation.

Individual builder chunks are allocated within `ScopeArena`. The arena obtains physical backing through `ChunkPool` where size classes match.

The existing pool recognizes 64 KiB, 256 KiB and 1 MiB payloads with 16-byte headers (`std/mem/chunk_pool.kova:51-57`).

The builder does not directly call `__pool_acquire` or `__pool_release`.

### Append algorithm

```text
1. Check total length overflow.
2. If the tail has capacity, append directly.
3. Otherwise allocate one new block.
4. Link it after the current tail.
5. Install the new tail.
6. Initialize the new value.
7. Increment the logical length.
```

All previous elements retain their original addresses.

No operation copies the accumulated prefix to grow the builder.

For bulk append, the implementation copies as much as possible into the current tail, then fills additional blocks. A partial append failure marks the builder failed and prevents publication.

### Freeze algorithm

```text
1. Compute destination alignment and total byte length.
2. Reserve exactly one contiguous destination range.
3. Walk blocks in append order.
4. Copy each initialized prefix directly into its final position.
5. Verify the total initialized count.
6. Return IslandSpan[T].
7. Invalidate the consumed builder.
```

For `N` elements of size `S`:

```text
growth relocation bytes = 0
freeze payload bytes     = N × S
freeze destination count = 1
```

The count of memory-copy calls may equal the number of source chunks. Every payload byte is copied into its final compact representation once.

The freeze operation never creates a temporary contiguous vector.

### Complexity

| Operation | Complexity |
|---|---|
| Append | Amortized O(1) |
| Chunk iteration | O(chunks) |
| Freeze | O(N) |
| Growth relocation | 0 bytes |
| Builder descriptor storage | O(1) |
| Unused element capacity | Less than one tail block |

A `SegmentedBuilder` is append-oriented. Algorithms requiring repeated random indexing should use a pre-sized `ArenaVec` or an owned vector.

---

## 2.6 Family C — `OwnedVec[T]`

`std.mem.pinned_buffer.PinnedBuffer[T]` already implements the required reclaimable allocation machinery.

Its verified behavior includes:

- Explicit ledger binding, `std/mem/pinned_buffer.kova:274-300`.
- Fallible growth, `std/mem/pinned_buffer.kova:338-387`.
- Old allocation release after copying, `std/mem/pinned_buffer.kova:360-374`.
- Native slice borrowing, `std/mem/pinned_buffer.kova:193-208`.
- Deterministic final release, `std/mem/pinned_buffer.kova:612-627`.

Use this implementation directly.

```kova
@unique
pub struct OwnedVec[T] {
    storage: PinnedBuffer[T],
}

impl[T: BitwiseCopy] OwnedVec[T] {
    pub fn create(
        ledger: MemLedger,
        initial_capacity: i64,
        max_capacity: i64
    ) -> Result[OwnedVec[T], MemErr]

    pub fn len(self) -> i64

    pub fn capacity(self) -> i64

    pub fn try_reserve(
        mut self,
        additional: i64
    ) -> Result[void, MemErr]

    pub fn try_push(
        mut self,
        value: T
    ) -> Result[void, MemErr]

    pub fn append(
        mut self,
        values: []T
    ) -> Result[void, MemErr]

    pub fn get(self, index: i64) -> Option[T]

    pub fn set(
        mut self,
        index: i64,
        value: T
    ) -> Result[void, MemErr]

    pub fn resize(
        mut self,
        length: i64,
        fill: T
    ) -> Result[void, MemErr]

    pub fn clear(mut self) -> void

    pub fn as_slice(self) -> []T

    pub fn as_mut_slice(mut self) -> []mut T
}
```

### Layout

The underlying `PinnedBuffer` contains seven `i64` fields (`std/mem/pinned_buffer.kova:124-133`).

| Field | Meaning |
|---|---|
| `raw_addr` | Original allocation |
| `data_addr` | Aligned element base |
| `len` | Initialized elements |
| `cap` | Allocated capacity |
| `max_cap` | Hard element limit |
| `align` | Allocation alignment |
| `ledger` | Retained ledger control |

The logical descriptor contains 56 bytes of fields on a 64-bit target.

There is no additional compiler-owned buffer header or separate charge guard.

### Rules

- `max_capacity` must be positive.
- `initial_capacity ≤ max_capacity`.
- `try_reserve` accepts an additional element count.
- Borrowed slices become invalid when a capacity-changing operation begins.
- Append from overlapping source storage uses an explicitly validated self-range operation.
- Growth peak accounting includes both old and new allocations until the old buffer is freed.

The final rule prevents optimistic accounting during reallocation.

---

## 2.7 `OwnedMap[K,V]`

The implementation uses open addressing with separate control, key and value arrays.

```kova
@unique
pub struct OwnedMap[K, V] {
    ledger: MemLedger,

    control: PinnedBuffer[u8],
    keys: PinnedBuffer[K],
    values: PinnedBuffer[V],

    length: u32,
    occupied: u32,
    capacity: u32,
    max_capacity: u32,

    seed: u64,

    hash_key: @no_suspend fn(K, u64) -> u64,
    equal_key: @no_suspend fn(K, K) -> bool,
}
```

```kova
impl[
    K: BitwiseCopy + AnyBitPattern,
    V: BitwiseCopy + AnyBitPattern
] OwnedMap[K, V] {
    pub fn create(
        ledger: MemLedger,
        initial_capacity: u32,
        max_capacity: u32,
        seed: u64,
        hash_key: @no_suspend fn(K, u64) -> u64,
        equal_key: @no_suspend fn(K, K) -> bool
    ) -> Result[OwnedMap[K, V], MemErr]

    pub fn len(self) -> u32

    pub fn get(self, key: K) -> Option[V]

    pub fn contains(self, key: K) -> bool

    pub fn try_insert(
        mut self,
        key: K,
        value: V
    ) -> Result[Option[V], MemErr]

    pub fn remove(
        mut self,
        key: K
    ) -> Option[V]

    pub fn try_reserve(
        mut self,
        additional: u32
    ) -> Result[void, MemErr]

    pub fn clear(mut self) -> void

    pub fn shrink_to_fit(
        mut self
    ) -> Result[void, MemErr]
}
```

### Bucket layout

| Control value | Meaning |
|---:|---|
| `0` | Empty |
| `1` | Deleted |
| `2–255` | Occupied with folded hash fingerprint |

The arrays have equal power-of-two capacities.

```text
minimum_capacity = 16
maximum_load     = 75%
bucket           = hash & (capacity − 1)
next_bucket      = (bucket + 1) & (capacity − 1)
fingerprint      = 2 + ((hash >> 56) % 254)
```

A hash fingerprint match must be followed by `equal_key`.

`occupied` includes tombstones. `length` excludes tombstones.

All arrays are initialized through `PinnedBuffer.try_zeroed_with_ledger`. Empty keys and values are ignored.

### Transactional rehash

1. Compute the new capacity with checked arithmetic.
2. Allocate all three replacement buffers.
3. Reinsert live entries.
4. Validate replacement counts.
5. Exchange the complete table.
6. Drop the previous buffers.

Any failure before step 5 leaves the original map usable.

If tombstone accumulation causes the load threshold to be exceeded while live occupancy remains low, rebuild at the same capacity.

### Resource-bearing values

Resource-bearing values are placed in an `ObjectPool[V]`.

```kova
@unique
pub struct OwnedObjectMap[K, V] {
    index: OwnedMap[K, u64],
    objects: ObjectPool[V],
}
```

The index value is the packed `PoolHandle[V]`.

Removal first invalidates the map entry, then removes and drops the object. Insertion must roll back the pool allocation if index insertion fails.

No owning object is relocated using untyped copying.

---

## 2.8 Byte storage

```kova
pub type OwnedBytes = OwnedVec[u8]

pub type ByteBuilder = SegmentedBuilder[u8]

pub type FixedBytes = FixedSlice[u8]
```

Add a checked byte-writing interface.

```kova
pub trait ByteSink {
    pub fn append_bytes(
        mut self,
        bytes: []u8
    ) -> Result[void, MemErr]

    pub fn write_u16_le(
        mut self,
        value: u16
    ) -> Result[void, MemErr]

    pub fn write_u32_le(
        mut self,
        value: u32
    ) -> Result[void, MemErr]

    pub fn write_u64_le(
        mut self,
        value: u64
    ) -> Result[void, MemErr]
}
```

Integer writers form stack-resident little-endian byte arrays and issue one checked bulk append.

The existing per-byte sysroot writers at `compiler/kova_std_sysroot.kova:109-146` must migrate to this interface.

---

# 3. T1 — Global structural `InternPool`

## 3.1 Existing implementation to remove

The pinned pool contains:

```kova
sym_index: DomainMap[String, u32]
type_index: DomainMap[String, u32]
```

It also stores inference counters, semantic masks and manager evidence alongside interned rows.

Evidence:

- `compiler/kova_hir_pool.kova:428-457`
- `compiler/kova_hir_pool.kova:552-591`
- `compiler/kova_hir_pool.kova:917-933`
- `compiler/kova_hir_pool.kova:970-1078`
- `compiler/kova_hir_pool.kova:1161-1173`
- `compiler/kova_hir_pool.kova:1319-1338`
- `compiler/kova_hir_pool.kova:1358-1385`
- `compiler/kova_hir_pool.kova:2116-2200`

For example, pointer and array types are identified by formatted decimal IDs concatenated with strings.

The replacement uses binary structural identity throughout interning and persistent key calculation.

## 3.2 Two identity spaces

### Session-local dense IDs

**Proposed — `compiler/core/ids.kova`**

```kova
@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct SymId {
    pub raw: u32,
}

@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct TypeId {
    pub raw: u32,
}

@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct ConstId {
    pub raw: u32,
}

@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct LayoutId {
    pub raw: u32,
}

@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct DefId {
    pub raw: u32,
}

@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct InternGenerationId {
    pub raw: u64,
}
```

Each dense ID occupies four bytes.

`0xffffffff` is reserved for absence. Zero is valid.

Preserve primitive type slots `0..22` during generation initialization, matching the existing primitive table at `compiler/kova_hir_pool.kova:303-326`.

The primitive slot numbers are an internal optimization. Wire encodings use stable tags.

### Persistent identities

```kova
@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct StablePkgKey {
    pub bytes: [16]u8,
}

@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct StableDefKey {
    pub bytes: [16]u8,
}

@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct StableTypeKey {
    pub bytes: [16]u8,
}

@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct StableConstKey {
    pub bytes: [16]u8,
}

@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct InstanceKey {
    pub bytes: [16]u8,
}

@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct Digest256 {
    pub bytes: [32]u8,
}
```

A persistent identity is the first 16 bytes of the BLAKE3 digest of a canonical, domain-separated binary input.

A content digest retains all 32 bytes.

### Identity invariants

| Value | Lifetime | Valid on disk |
|---|---|---|
| `SymId` | Intern generation | No |
| `TypeId` | Intern generation | No |
| `ConstId` | Intern generation | No |
| `LayoutId` | Intern generation and target context | No |
| `DefId` | Compilation identity table | No |
| `StablePkgKey` | Canonical package identity | Yes |
| `StableDefKey` | Canonical definition identity | Yes |
| `StableTypeKey` | Canonical structural type | Yes |
| `StableConstKey` | Canonical typed constant | Yes |
| `InstanceKey` | Canonical specialization identity | Yes |
| `Digest256` | Exact content or dependency projection | Yes |

Every artifact containing a dense intern ID carries a live generation pin.

Raw dense IDs may cross a function boundary only within the same explicitly selected generation.

---

## 3.3 Stable canonical encoding

Use `std.hash.blake3.Blake3Hasher`, whose streaming interface is verified at `std/hash/blake3.kova:679-699,746-784`.

```kova
@unique
pub struct CanonicalHasher {
    hasher: Blake3Hasher,
    encoded_bytes: u64,
}

impl CanonicalHasher {
    pub fn begin(domain: u16) -> CanonicalHasher

    pub fn put_u8(mut self, value: u8) -> void

    pub fn put_u16(mut self, value: u16) -> void

    pub fn put_u32(mut self, value: u32) -> void

    pub fn put_u64(mut self, value: u64) -> void

    pub fn put_bytes(
        mut self,
        value: []u8
    ) -> Result[void, MemErr]

    pub fn put_key128(
        mut self,
        value: [16]u8
    ) -> void

    pub fn finish128(move self) -> [16]u8

    pub fn finish256(move self) -> Digest256
}
```

### Canonical prefix

| Bytes | Encoding |
|---|---|
| 0–7 | ASCII `KOVAKEY2` |
| 8–9 | Domain tag, little-endian `u16` |
| 10–11 | Canonical schema version `2`, little-endian `u16` |
| 12 onward | Domain-specific fields |

Variable-length byte strings are encoded as `u32 length` followed by exactly that many bytes.

Sequences are encoded as `u32 count` followed by canonical elements.

Enums use explicitly assigned numeric tags. Serialization cannot use implementation-dependent enum representations, host endianness, padding bytes or pointer values.

| Domain | Tag |
|---|---:|
| Package | 1 |
| Definition | 2 |
| Type | 3 |
| Constant | 4 |
| Instance | 5 |
| Layout | 6 |
| Query projection | 7 |
| Artifact action | 8 |
| Sysroot identity | 9 |

### Exact stable-key APIs

```kova
pub fn stable_pkg_key(
    source_kind: u8,
    canonical_source: []u8,
    package_name: []u8,
    package_version: []u8,
    package_instance: []u8
) -> Result[StablePkgKey, MemErr]

pub fn stable_def_key(
    package: StablePkgKey,
    namespace: u8,
    declaration_path: []u8,
    declaration_kind: u16,
    disambiguator: u32
) -> Result[StableDefKey, MemErr]

pub fn stable_type_key(
    pool: InternGeneration,
    id: TypeId
) -> Result[StableTypeKey, MemErr]

pub fn stable_const_key(
    pool: InternGeneration,
    id: ConstId
) -> Result[StableConstKey, MemErr]

pub fn instance_key(
    definition: StableDefKey,
    type_args: []StableTypeKey,
    const_args: []StableConstKey,
    effect_args: []u64,
    impl_evidence: []StableDefKey
) -> Result[InstanceKey, MemErr]
```

`declaration_path` is a binary path of length-framed namespace components. A generated declaration uses its stable generating definition and expansion-local ordinal.

The disambiguator is determined by the language's declaration identity rules. Source byte offsets and traversal order are excluded.

### Body independence

`StableDefKey` identifies a declaration independently of its implementation body.

`InstanceKey` identifies a specialization independently of the current template body.

Changes to template bodies, selected implementation facts, effects, ABI, layout and proof consumption enter independently tracked query projections and artifact action keys.

This preserves the thirteen projections required by `docs/architecture/compiler-v2-query-mem-blueprint.md:80-88`.

### Persistent collision handling

Store the full 256-bit canonical digest alongside durable identity-table entries.

If two distinct canonical descriptions produce the same 128-bit identity:

1. Reject ambiguous lookup.
2. Invalidate the affected reusable identity table.
3. Emit a deterministic identity-collision diagnostic.
4. Never bind one definition or type to the other.

Persistent keys are independent of the process-local hash seed.

---

## 3.4 Structural row layout

All records below use native-endian POD representation in memory. Persistent encoders write each field explicitly in canonical little-endian order.

```kova
@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct IndexRange {
    pub start: u32,
    pub count: u32,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct SymbolRow {
    pub hash: u64,
    pub bytes: IndexRange,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct TypeKey {
    pub nominal: StableDefKey,

    pub kind: u8,
    pub flags: u8,
    pub qualifier: u16,

    pub a: u32,
    pub b: u32,
    pub c: u32,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct TypeArg {
    pub role: u8,
    pub mode: u8,
    pub flags: u16,
    pub lo: u32,
    pub hi: u32,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct TypeRow {
    pub key: TypeKey,
    pub args: IndexRange,
    pub stable: StableTypeKey,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct ConstKey {
    pub ty: TypeId,
    pub kind: u16,
    pub flags: u16,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct ConstRow {
    pub key: ConstKey,
    pub payload: IndexRange,
    pub stable: StableConstKey,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct LayoutKey {
    pub ty: TypeId,
    pub repr_flags: u32,
    pub target_abi: [16]u8,
    pub layout_inputs: [16]u8,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct LayoutRow {
    pub key: LayoutKey,
    pub size: u64,
    pub alignment: u32,
    pub abi_class: u32,
    pub fields: IndexRange,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct FieldLayout {
    pub offset: u64,
    pub size: u64,
    pub alignment: u32,
    pub field_index: u32,
}
```

### Required layout assertions

| Type | Size | Alignment |
|---|---:|---:|
| `IndexRange` | 8 | 4 |
| `SymbolRow` | 16 | 8 |
| `TypeKey` | 32 | 4 |
| `TypeArg` | 12 | 4 |
| `TypeRow` | 56 | 4 |
| `ConstKey` | 8 | 4 |
| `ConstRow` | 32 | 4 |
| `LayoutKey` | 40 | 4 |
| `LayoutRow` | 64 | 8 |
| `FieldLayout` | 24 | 8 |
| Stable keys | 16 | 1 |

These are required native 64-bit layout assertions. The bootstrap qualification lane must verify them.

### Type-key field contract

Reuse existing `HIR_TY_*` kind values where applicable. The existing kind table is at `compiler/kova_hir_pool.kova:177-224`.

| Kind | `nominal` | `a` | `b` | `c` | Extra arguments |
|---|---|---|---|---|---|
| Primitive | Zero | 0 | 0 | 0 | Empty |
| Pointer/slice | Zero | Element `TypeId` | 0 | 0 | Empty |
| Reference | Zero | Element `TypeId` | 0 | 0 | Empty |
| Array | Zero | Element `TypeId` | Length `ConstId` | 0 | Empty |
| Option | Zero | Inner `TypeId` | 0 | 0 | Empty |
| Result | Zero | Success `TypeId` | Error `TypeId` | 0 | Empty |
| Tuple | Zero | 0 | 0 | 0 | Ordered element types |
| Function | Zero | Return `TypeId` | Calling convention | 0 | Parameter types, modes, declared effects |
| Nominal | Definition key | 0 | 0 | 0 | Generic arguments |
| Type parameter | Binder definition | Parameter ordinal | Parameter category | 0 | Empty |
| Trait projection | Associated definition | Receiver `TypeId` | 0 | 0 | Trait arguments |
| Closure | Stable closure definition | Signature `TypeId` | 0 | 0 | Capture type and mode structure |
| Generic instance | Generic definition | Base `TypeId` | 0 | 0 | Typed generic arguments |

`qualifier` carries existing reference kinds and callable-kind bits where applicable. `flags` carries structural attributes such as owned callable representation.

New internal tags are allocated for generic instances and associated projections after the existing HIR-only range. They never appear directly in CBPIR.

`TypeArg.role` uses explicit values:

| Value | Meaning |
|---:|---|
| 1 | Type ID |
| 2 | Constant ID |
| 3 | Declared effect argument |
| 4 | Parameter mode and type |
| 5 | Capture mode and type |
| 6 | Generic binder argument |

A structural type cannot contain inferred effect results, query revisions, mutable ownership conclusions, source offsets or proof authority.

Unused fields must be zero.

### Recursive types

Nominal types reference their `StableDefKey`.

Their fields and method declarations belong to declaration and layout providers. Interning a recursive nominal therefore terminates without recursively constructing its entire field graph.

Function, tuple and generic structural arguments must refer to already interned types.

Recursive inference terms remain local to the inference engine.

---

## 3.5 Immutable segment storage

### Segment ownership

`BudgetArenaMgr` currently provides a fast slab for limits up to 16 MiB and separate quota backing (`std/mem/mem.kova:958-985`).

For compiler segments, require a fallible single-slab constructor.

**Proposed standard-library additions**

```kova
pub enum SegmentArenaErr {
    InvalidCapacity,
    OutOfMemory,
    CapacityExceeded,
}

impl BudgetArenaMgr {
    pub fn segment_backing_bytes(
        capacity: ByteSize
    ) -> Result[i64, SegmentArenaErr]

    pub fn try_segment(
        capacity: ByteSize
    ) -> Result[BudgetArenaMgr, SegmentArenaErr]

    pub fn try_alloc_in_segment(
        self,
        size: i64,
        alignment: i64
    ) -> Result[i64, SegmentArenaErr]
}
```

`try_segment` must allocate the fast slab and associated state successfully or release all partial allocations.

`try_alloc_in_segment` has no slow backing path. A full segment returns `CapacityExceeded`.

The exact admitted backing for the pinned native representation is:

```text
capacity
+ 64 bytes of slab alignment allowance
+ size_of[BudgetArenaState]
+ size_of[QuotaState]
```

The standard-library helper calculates the control sizes internally.

The existing `BudgetArenaMgr.new()` and `QuotaArenaMgr.new()` contain asserting allocation paths at `std/mem/mem.kova:611-621,958-985`, which cannot serve as fallible compiler admission APIs.

### Compiler-owned segment descriptors

```kova
@unique
pub struct InternSegment {
    manager: BudgetArenaMgr,
    charge: LedgerChargeGuard,

    base: i64,
    capacity_bytes: u32,
    initialized_bytes: u32,
    sealed: bool,
}

@unique
pub struct SegmentColumn[T] {
    segments: ObjectPool[InternSegment],
    order: OwnedVec[u64],

    length: u32,
    rows_per_segment: u32,
    segment_bytes: u32,
}

@unique
pub struct StructuralIndex {
    heads: OwnedMap[u64, u32],
    next: OwnedVec[u32],
}

@unique
pub struct InternGeneration {
    id: InternGenerationId,

    segment_ledger: MemLedger,
    index_ledger: MemLedger,

    bytes: SegmentColumn[u8],
    symbols: SegmentColumn[SymbolRow],
    types: SegmentColumn[TypeRow],
    args: SegmentColumn[TypeArg],
    constants: SegmentColumn[ConstRow],
    layouts: SegmentColumn[LayoutRow],
    fields: SegmentColumn[FieldLayout],

    symbol_index: StructuralIndex,
    type_index: StructuralIndex,
    constant_index: StructuralIndex,
    layout_index: StructuralIndex,

    lifetime: SharedHandle[GenerationIdentity],

    accepting: bool,
}

pub struct GenerationIdentity {
    pub id: InternGenerationId,
}

@unique
pub struct GenerationPin {
    id: InternGenerationId,
    lifetime: SharedHandle[GenerationIdentity],
}

@unique
pub struct InternPool {
    ledger: MemLedger,
    active: InternGeneration,
    retiring: Option[InternGeneration],
    metadata: Option[PagePool],
    next_generation: u64,
}
```

### Segment allocation algorithm

1. Obtain the required backing size from `segment_backing_bytes`.
2. Acquire its guard under `T1/generation/<g>/segments`.
3. Construct `BudgetArenaMgr.try_segment`.
4. Reserve one aligned span covering the segment capacity.
5. Install the segment into the object pool.
6. Append its packed handle to the column directory.
7. Publish the segment to readers only after successful initialization.

The directory contains POD handles and may resize independently of the immutable segment data.

A row at dense ID `i` resides at:

```text
segment_index = i / rows_per_segment
row_index     = i % rows_per_segment
byte_offset   = row_index × size_of[T]
```

```text
rows_per_segment = floor(segment_bytes / size_of[T])
```

Rows never straddle segment boundaries.

Variable-size byte sequences may span byte segments. Equality, hashing and serialization consume segment ranges without concatenating them into strings.

### Segment immutability

- An initialized row is never modified.
- Only the unpublished suffix of the active segment is writable.
- Sealed segments permit no further allocation.
- A generation has one serialized mutation authority.
- Reader-facing APIs return copied fixed-width rows or scoped byte visitors.
- No mutable manager handle escapes the intern implementation.
- Generation destruction destroys each manager, then releases its charge.

Segment destruction must explicitly invoke `BudgetArenaMgr.destroy()`, because the existing manager is a non-RAII manager (`std/mem/mem.kova:1025-1031`).

---

## 3.6 Structural hash-consing

```kova
impl InternGeneration {
    pub fn pin(self) -> GenerationPin

    pub fn intern_symbol(
        mut self,
        utf8: []u8
    ) -> Result[SymId, MemErr]

    pub fn find_symbol(
        self,
        utf8: []u8
    ) -> Option[SymId]

    pub fn intern_type(
        mut self,
        key: TypeKey,
        args: []TypeArg
    ) -> Result[TypeId, MemErr]

    pub fn intern_const(
        mut self,
        key: ConstKey,
        canonical_payload: []u8
    ) -> Result[ConstId, MemErr]

    pub fn intern_layout(
        mut self,
        key: LayoutKey,
        size: u64,
        alignment: u32,
        abi_class: u32,
        fields: []FieldLayout
    ) -> Result[LayoutId, MemErr]

    pub fn type_row(
        self,
        id: TypeId
    ) -> Result[TypeRow, MemErr]

    pub fn const_row(
        self,
        id: ConstId
    ) -> Result[ConstRow, MemErr]

    pub fn layout_row(
        self,
        id: LayoutId
    ) -> Result[LayoutRow, MemErr]
}
```

Each `StructuralIndex` maps a 64-bit structural hash to the head of an external collision chain.

```text
heads[hash] ──► row 17 ──► row 42 ──► row 91 ──► NONE
                     next[]     next[]     next[]
```

Collision links are stored in `OwnedVec[u32]`. They never mutate the immutable row segments.

### Type interning algorithm

```text
intern_type(key, args):

    validate all type and constant references
    reject inference-only type kinds
    validate unused fields and structural flags

    hash = hash_structural_type(key, args)

    candidate = type_index.heads.get(hash)

    while candidate exists:
        read candidate TypeRow

        if fixed fields equal
           and argument counts equal
           and every TypeArg equal:
               return existing TypeId

        candidate = type_index.next[candidate]

    reserve all mutable index capacity
    reserve all required segment space
    precompute persistent structural digest

    append argument rows
    append immutable TypeRow
    append collision link
    publish bucket head

    return new TypeId
```

The local hash is computed over explicit binary fields in a prescribed order. Use a process-seeded 64-bit non-cryptographic hash with wrapping arithmetic.

Structural equality remains mandatory for every candidate collision.

Stable type-key generation recursively substitutes stable type, constant and definition identities wherever the local structural key contains a dense ID.

The fixed local hash, stable type digest and persistent artifact action digest serve separate purposes.

### Publication atomicity

The index head update is the linearization point.

All fallible allocations occur before it. A failed insertion restores the previous initialized lengths of unpublished segment tails and the collision-link array.

Compiled providers may batch interning operations. The initial implementation uses one writer lock per generation, held only for lookup, reservation and publication. Readers access immutable rows through a generation read guard.

No query execution, blocking I/O or scheduler suspension is permitted while the generation lock is held.

---

## 3.7 Inference and manager evidence exclusion

The following fields of the current pool must move out of T1.

| Existing field | Destination |
|---|---|
| `infer_counter` | T3 inference frame |
| `tparam_value_masks` | T2 definition ownership facts |
| `tparam_send_direct_masks` | T2 concurrency facts |
| `tparam_send_via_sync_masks` | T2 concurrency facts |
| `manager_traits` | Request-local verified manager environment |
| `manager_impls` | Request-local proof environment |
| Mutable `sema_flags` | Versioned semantic projections |

Existing locations are `compiler/kova_hir_pool.kova:443-456,552-581,864-917,1319-1338`.

```kova
@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct InferVarId {
    pub raw: u32,
}

pub enum LocalType {
    Interned(TypeId),
    Variable(InferVarId),
    Error,
}

@unique
pub struct InferenceFrame {
    parent: ArenaVec[u32],
    rank: ArenaVec[u8],
    bindings: ArenaVec[u32],
    next_variable: u32,
}

@unique
pub struct ManagerEvidenceContext {
    request_id: u64,
    environment_digest: Digest256,
    verified_providers: OwnedMap[StablePkgKey, u32],
    live_proofs: ObjectPool[ManagerProofBinding],
}

pub struct ManagerProofBinding {
    pub operation: StableDefKey,
    pub obligation: Digest256,
    pub environment: Digest256,
    pub execution_generation: u64,
}
```

`ManagerProofBinding` is a request-local association with live proof authority. A decoded record with identical fields cannot construct an authoritative binding.

Inference variables are resolved before promotion to globally interned structural types.

A manager-sensitive type may be interned structurally. The evidence authorizing an optimization involving that type remains outside the pool.

---

## 3.8 Daemon generation rotation

### State machine

```text
Building
    │
    ▼
Active ───────────────► Retiring
    │                      │
    │                      ▼
    │                  Quiescent
    │                      │
    │                      ▼
    └────────────────── Released
```

Only one active and one retiring generation may exist simultaneously.

### Rotation triggers

- T1 reaches its soft limit.
- The active generation approaches dense-ID exhaustion.
- The generation's structural schema changes.
- A workspace diagnostic identifies persistent growth exceeding the configured retention policy.
- Explicit daemon memory compaction.

### Rotation protocol

1. Close mutation admission to the old generation at a checkpoint.
2. Determine whether the existing retiring generation can be reclaimed.
3. Evict unpinned query and artifact entries retaining obsolete generation IDs.
4. Admit a new generation under the same T1 parent.
5. Initialize canonical primitives.
6. Reconstruct needed structural identities from reachable stable keys, lazily where possible.
7. Atomically switch the generation selected for new queries.
8. Move the previous active generation into `retiring`.
9. Permit already-pinned readers to finish.
10. Destroy the retiring generation after its final external pin is released.

`GenerationPin` retains the generation identity control block. The generation supervisor owns the actual `InternGeneration` until all pins have drained.

Generation admission closes before checking the final strong count. No weak-handle upgrades are allowed for generation identities.

Existing shared-handle operations provide atomic retention and deterministic final destruction (`std/mem/shared_handle.kova:445-457,617-638`).

### Rotation under pressure

A replacement generation must fit alongside all still-live old backing.

If it does not fit:

- Evict unpinned T2 artifacts retaining the old generation.
- Cancel superseded background requests.
- Wait for bounded progress.
- Return pressure backpressure if readers remain pinned.

A third generation is prohibited.

No reference into the old generation may be translated by simply reusing its numeric ID. Translation requires stable identity resolution.

### Generation invariants

```text
live_generation_count ≤ 2
active_generation_count = 1 while admitting
generation IDs are monotonically increasing
generation IDs never wrap
generation-owned bytes = 0 after final generation release
```

An optional T1 `PagePool` holds reconstructible metadata pages. Interned structural rows themselves remain generation-owned immutable segments.

---

# 4. T2 — `MutIsland → FrozenIsland` publication

## 4.1 Verified destruction constraint

The standard library explicitly establishes that mutable and frozen island destruction reclaim arena storage without invoking `Root::drop`.

Evidence:

- `std/mem/mem.kova:348-354`
- `std/mem/mem.kova:389-415`
- `std/mem/mem.kova:421-425`
- `std/mem/mem.kova:463-468`
- `std/mem/mem.kova:488-502`

The existing `MutIsland.freeze(move self)` consumes its mutable owner. `FrozenIsland.retain()` independently retains native ownership (`std/mem/mem.kova:436-439,483-485`).

Consequently, all published island roots and reachable island rows must be dropless values.

Forbidden inside an island root or its rows:

- `MemLedger`
- `LedgerChargeGuard`
- `OwnedVec`
- `OwnedMap`
- `ObjectPool`
- `SharedHandle`
- `ArtifactLease`
- File handles
- `String` objects owning external storage
- `ScopeRef`, `ScopeSlice`, `ScopeBlock`
- Worker-owned pointers
- Mutable managers
- Any type requiring a destructor

Use offsets, counts, dense IDs, stable keys and inline POD values.

## 4.2 Native backing accounting

`MutIsland.try_create_with_mgr` reads the manager budget and creates a separate arena (`std/mem/mem.kova:375-415`).

Creating a charged `BudgetArenaMgr` and passing it to `MutIsland` therefore leaves a second backing allocation outside the manager's charge.

The native implementation also allocates an initial 64 KiB chunk:

- `runtime/mem/arena_layout.kova:4-9`
- `runtime/mem/arena_core.kova:159-193`
- `runtime/mem/island.kova:100-111`

The native allocator uses a 64-byte chunk header, 16-byte byte alignment and a 61,440-byte large-allocation threshold (`runtime/mem/arena_core.kova:66-68,622-648,673-708`).

Even a tiny island has substantial minimum backing. Publishing one native island per tiny semantic fact would introduce severe fragmentation.

### SDD-02 allocation unit

Use one packed native allocation per artifact or publication batch.

Small immutable facts are batched by package, provider and revision into compact tables. Queries retain an artifact owner plus an element index.

Large functions and independently evictable backend blobs may have their own artifact.

---

## 4.3 Required packed-image extension

The current generic island API has no public fallible operation for allocating arbitrary payload rows into the island's private manager.

Add a sealed packed-image interface inside `std.mem`. It reuses the existing native island creation, allocation and freeze primitives.

```kova
pub struct IslandImagePlan {
    pub root_bytes: i64,
    pub payload_offset: i64,
    pub payload_bytes: i64,
    pub allocation_bytes: i64,
    pub arena_budget_bytes: i64,
    pub backing_bytes: i64,
    pub control_bytes: i64,
}

@unique
pub struct MutImage[R] {
    island: MutIsland[R],
    payload_addr: i64,
    capacity: u32,
    initialized: u32,
}

@unique
pub struct FrozenImage[R] {
    island: FrozenIsland[R],
    payload_addr: i64,
    length: u32,
}
```

```kova
impl[R: Copy] MutImage[R] {
    pub fn plan(
        payload_bytes: u32
    ) -> Result[IslandImagePlan, IslandCreateErr]

    pub fn try_create(
        plan: IslandImagePlan,
        initial_root: R
    ) -> Result[MutImage[R], IslandCreateErr]

    pub fn append_pod[T: BitwiseCopy + NoPadding](
        mut self,
        values: []T
    ) -> Result[u32, IslandCreateErr]

    pub fn append_zero_padding(
        mut self,
        count: u32
    ) -> Result[void, IslandCreateErr]

    pub fn initialized_bytes(self) -> u32

    pub fn set_root(
        mut self,
        root: R
    ) -> void

    pub fn inspect[T](
        self,
        visitor: @no_suspend fn(R, []u8) -> T
    ) -> T

    pub fn freeze(
        move self
    ) -> FrozenImage[R]
}

impl[R: Copy] FrozenImage[R] {
    pub fn retain(self) -> FrozenImage[R]

    pub fn root(self) -> R

    pub fn payload_bytes(self) -> u32

    pub fn visit_range[
        T: BitwiseCopy + AnyBitPattern + NoPadding,
        V
    ](
        self,
        byte_offset: u32,
        count: u32,
        visitor: @no_suspend fn([]T) -> V
    ) -> Result[V, ArenaErr]
}
```

`MutImage` and `FrozenImage` are implementation extensions. They contain the actual `MutIsland` and `FrozenIsland` owners.

The native allocation address remains private to `std.mem`.

### Exact allocation plan

For native targets using the pinned arena layout:

```text
R = size_of[Root]
P = payload_bytes

payload_offset   = align_up(R, 16)
allocation_bytes = payload_offset + P

rounded          = align_up(max(allocation_bytes, 1), 16)

oversized        = allocation_bytes > 61440

arena_budget     = 64 + rounded
                  + (64 if oversized else 0)

chunk_backing    = 65536
                  + (align_up(64 + rounded, 65536)
                     if oversized else 0)
```

This formula assumes one aligned native allocation containing the root and tail. The constructor must allocate them together.

The standard library must obtain the exact native control allocation sizes from a runtime planning helper, including island, manager and chunk-record storage.

Required new runtime planning interface:

```kova
extern "C" fn kova_island_image_plan(
    allocation_bytes: usize,
    alignment: usize,
    out_budget_bytes: *mut i64,
    out_chunk_bytes: *mut i64,
    out_control_bytes: *mut i64
) -> i32
```

The helper is authoritative for each target. The compiler must never hardcode the native chunk formula into its portable implementation.

`backing_bytes` represents the complete admitted physical capacity even when the native allocator obtains a recycled chunk.

The planner must use the same layout logic as the allocator. A backend unable to provide a consistent plan cannot enable packed-image publication until qualified.

### Allocation procedure

```text
plan = MutImage[Root].plan(payload_bytes)

acquire T2 guard for plan.backing_bytes
acquire T0 guard for plan.control_bytes

construct image using plan.arena_budget_bytes

on failure:
    destroy partial native ownership
    release both guards
    return typed failure
```

`IslandBackingStats.used_bytes` is useful telemetry. Its logical usage must never replace the planned physical backing charge.

---

## 4.4 `IslandBuilder[Root]`

```kova
pub enum ArtifactKind {
    Source,
    Syntax,
    PackageExports,
    DefinitionFacts,
    BorrowFacts,
    EffectSummary,
    FunctionPir,
    CguSummary,
    Diagnostics,
    WorkspaceSnapshot,
    SysrootDirectory,
}

pub enum BuilderState {
    Building,
    Validating,
    Failed,
    Frozen,
}

pub struct ArtifactIdentity {
    pub kind: ArtifactKind,
    pub revision: u64,
    pub intern_generation: u64,
    pub schema: u32,
}

@unique
pub struct IslandBuilder[Root] {
    image: MutImage[Root],

    backing_charge: LedgerChargeGuard,
    control_charge: LedgerChargeGuard,

    generation: Option[GenerationPin],
    source_lease: Option[ArtifactLease],

    identity: ArtifactIdentity,
    planned_bytes: u32,
    state: BuilderState,
}

impl[Root: Copy] IslandBuilder[Root] {
    pub fn create(
        artifact_ledger: MemLedger,
        control_ledger: MemLedger,
        identity: ArtifactIdentity,
        initial_root: Root,
        payload_bytes: u32,
        move generation: Option[GenerationPin]
    ) -> Result[IslandBuilder[Root], MemErr]

    pub fn attach_source(
        mut self,
        move lease: ArtifactLease
    ) -> Result[void, MemErr]

    pub fn append_rows[T: BitwiseCopy + NoPadding](
        mut self,
        rows: []T
    ) -> Result[IslandSpan[T], MemErr]

    pub fn append_bytes(
        mut self,
        bytes: []u8
    ) -> Result[IslandSpan[u8], MemErr]

    pub fn set_root(
        mut self,
        root: Root
    ) -> Result[void, MemErr]

    pub fn publish(
        move self,
        validator: @no_suspend fn(
            Root,
            []u8,
            ArtifactIdentity
        ) -> Result[void, MemErr]
    ) -> Result[FrozenArtifact[Root], MemErr]
}
```

The implementation also contains a private segmented-copy operation used by `SegmentedBuilder.freeze_into_island`.

It reserves the final range once, maintains an initialized-prefix cursor and writes each source block into that range.

The public `append_rows` API handles already contiguous inputs.

### Alignment and range invariants

The maximum row alignment supported by this packed-image format is 16 bytes.

For every span:

```text
byte_offset % align_of[T] = 0

byte_offset ≤ initialized_bytes

count ≤
    (initialized_bytes − byte_offset) / size_of[T]
```

All validation is performed before converting a byte range into a typed slice.

Every padding byte is initialized to zero.

Any invalid range, partial row, unknown enum tag, uninitialized payload suffix or foreign generation reference prevents publication.

---

## 4.5 External resource ownership

External resources must have an independently destructible owner.

```kova
@unique
pub struct ExternalResourceOwner {
    backing_charge: LedgerChargeGuard,
    control_charge: LedgerChargeGuard,

    generation: Option[GenerationPin],
    source_lease: Option[ArtifactLease],

    additional_leases: ObjectPool[ArtifactLease],
    external_files: ObjectPool[HostFile],
}

@unique
pub struct FrozenArtifact[Root] {
    image: FrozenImage[Root],

    resources: SharedHandle[ExternalResourceOwner],

    identity: ArtifactIdentity,

    backing_bytes: i64,
    retained_bytes: i64,
}
```

```kova
impl[Root: Copy] FrozenArtifact[Root] {
    pub fn retain(self) -> FrozenArtifact[Root]

    pub fn root(self) -> Root

    pub fn identity(self) -> ArtifactIdentity

    pub fn backing_bytes(self) -> i64

    pub fn retained_bytes(self) -> i64

    pub fn visit[
        T: BitwiseCopy + AnyBitPattern + NoPadding,
        V
    ](
        self,
        span: IslandSpan[T],
        visitor: @no_suspend fn([]T) -> V
    ) -> Result[V, MemErr]
}
```

The `SharedHandle` is private. Callers have no access to its mutation or explicit close operations.

The existing shared handle provides an atomic retain operation and final-owner payload destruction (`std/mem/shared_handle.kova:394-432,445-457,617-638`).

### Paired ownership invariant

Each `FrozenArtifact` instance owns:

```text
1 native FrozenImage reference
1 external resource owner reference
```

Retention duplicates both references.

Destruction must release the image before releasing the external resource owner.

```kova
impl[Root] Drop for FrozenArtifact[Root] {
    fn drop(move self) -> void {
        let FrozenArtifact {
            image: move image,
            resources: move resources,
            identity: _identity,
            backing_bytes: _backing,
            retained_bytes: _retained,
        } = move self

        drop(move image)
        drop(move resources)
    }
}
```

`ExternalResourceOwner` implements ordered destruction:

1. Release external files and dependent artifact leases.
2. Release the generation pin.
3. Release the native backing charge.
4. Release the control charge.

Some additional resource pools may be empty with zero initial capacity.

Never expose an independently retained `FrozenIsland` from this wrapper. Doing so could allow the native backing to outlive its accounting guard.

`try_thaw`, island adoption and frozen import are prohibited in compiler-published artifacts. A changed query constructs a new immutable result.

---

## 4.6 Freeze-on-publish transaction

```text
T3 computation
      │
      ▼
Known final dimensions
      │
      ▼
T2 charge admission
      │
      ▼
MutImage / MutIsland
      │
      ├── append compact symbol and payload references
      ├── copy final row columns once
      ├── initialize root
      └── attach external owners
      │
      ▼
Validate
      │
      ├── failure ──► destroy candidate and release charges
      │
      ▼
Freeze native owner
      │
      ▼
FrozenArtifact
      │
      ▼
QueryDb publication transaction
```

Required ordering:

1. Compute exact payload dimensions.
2. Admit all required backing.
3. Construct the mutable island.
4. Write final representation.
5. Validate ranges, row counts, ownership and generation bindings.
6. Validate semantic producer-specific constraints.
7. Construct the shared external owner through a fallible allocation.
8. Freeze the mutable island.
9. Construct the frozen artifact.
10. Verify the query revision is still current.
11. Publish dependency metadata and value as one transaction.

The builder is consumed regardless of outcome.

A failed final revision check releases the frozen candidate. No stale candidate becomes visible to a new request.

---

## 4.7 Concrete `PkgExportIndex`

```kova
@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct ExportNameEntry {
    pub symbol: u32,
    pub declaration: u32,
    pub namespace: u16,
    pub flags: u16,
    pub reserved: u32,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct ExportDeclRow {
    pub definition: StableDefKey,

    pub name: u32,
    pub kind: u16,
    pub visibility: u16,

    pub generic_start: u32,
    pub generic_count: u32,

    pub reference_start: u32,
    pub reference_count: u32,

    pub semantic_element: u32,
    pub flags: u32,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct ExportReference {
    pub target_package: StablePkgKey,
    pub target_definition: StableDefKey,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct PkgExportIndex {
    pub package: StablePkgKey,

    pub names: IslandSpan[ExportNameEntry],
    pub declarations: IslandSpan[ExportDeclRow],
    pub generic_args: IslandSpan[TypeArg],
    pub references: IslandSpan[ExportReference],

    pub name_set_digest: [16]u8,
    pub declaration_digest: [16]u8,
}
```

The implementation must retain an associated `GenerationPin` whenever `symbol` or `generic_args` contains local IDs.

The first-stage index publishes:

- Names.
- Namespaces.
- Visibility.
- Declared shapes.
- Generic binders and bounds.
- Unresolved references.
- Stable definition identities.
- Lazy semantic element identifiers.

Later queries produce independent semantic records.

```kova
pub fn lookup_export(
    index: FrozenArtifact[PkgExportIndex],
    symbol: SymId,
    namespace: u16
) -> Result[Option[ExportDeclRow], MemErr]

pub fn resolve_export_reference(
    index: FrozenArtifact[PkgExportIndex],
    reference_index: u32
) -> Result[ExportReference, MemErr]
```

### Existing execution paths to delete

`compiler/kova_query_dag.kova:1300-1336` creates package-count-sized local HIR vectors and merges transitive dependencies.

`compiler/kova_hir_pool.kova:2635-2722` performs deep row copying and index relocation.

`compiler/kova_query_dag.kova:1395-1426` clones exports, encodes them, creates a new arena and decodes the bytes for detachment.

Replace the entire publication path with:

```kova
pub fn publish_package_exports(
    move builder: IslandBuilder[PkgExportIndex]
) -> Result[FrozenArtifact[PkgExportIndex], MemErr]
```

The package query result retains the frozen index.

A downstream provider obtains direct dependency references through the requested package and stable declaration key.

No transitive `PkgExports` materialization is permitted.

Disk encoding remains a separate persistence operation over an already published immutable index.

---

## 4.8 Workspace snapshot publication

### Snapshot data model

```kova
@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct SnapshotPackage {
    pub package: StablePkgKey,
    pub artifact_slot: u32,
    pub flags: u32,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct WorkspaceRoot {
    pub revision: u64,
    pub generation: u64,
    pub packages: IslandSpan[SnapshotPackage],
    pub graph_digest: [32]u8,
}

@unique
pub struct SnapshotOwners {
    packages: ObjectPool[FrozenArtifact[PkgExportIndex]],
    generation: GenerationPin,
}

@unique
pub struct WorkspaceVersion {
    root: FrozenArtifact[WorkspaceRoot],
    owners: SharedHandle[SnapshotOwners],
    revision: u64,
    retained_bytes: i64,
}

@unique
pub struct WorkspacePublisher {
    slot: FrozenVersionSlot[WorkspaceVersion],

    published_revision: u64,
    pending_revision: u64,

    publication_budget: i64,
    progress_seq: u64,

    closed: bool,
}

@unique
pub struct WorkspaceReadLease {
    slot_lease: FrozenLease[WorkspaceVersion],
    version: WorkspaceVersion,
}
```

Implement the existing slot value trait:

```kova
impl VersionSlotValue for WorkspaceVersion {
    pub fn retain_version(self) -> WorkspaceVersion {
        return WorkspaceVersion {
            root: self.root.retain(),
            owners: self.owners.retain(),
            revision: self.revision,
            retained_bytes: self.retained_bytes,
        }
    }

    pub fn release_version(move self) -> void {
        drop(move self)
    }
}
```

The standard trait is defined at `std/mem/frozen_version_slot.kova:25-45`.

### Reader protocol

1. Acquire `FrozenLease[WorkspaceVersion]`.
2. Call `get()` exactly once for the request's root reference.
3. Keep both the slot lease and retained version alive.
4. Resolve every query against that revision.
5. Release all child artifacts and dependent jobs.
6. Drop the retained version.
7. Drop the slot lease.

`FrozenLease.get()` returns an independently retained value (`std/mem/frozen_version_slot.kova:374-379`).

A compiler request cannot obtain an untracked workspace version, release its slot lease and continue using the retained version. That would invalidate retired-generation accounting.

### Candidate sizing

`candidate_bytes` is the checked sum of backing owned or kept alive by the candidate's snapshot graph.

Within a candidate, deduplicate shared artifact owners by a process-local owner identity.

The slot's retained-byte budget is a publication admission policy. Its accounting may conservatively count backing shared between different snapshot generations. The actual process ledger charges each backing exactly once.

### Verified backpressure behavior

The current slot supports one current generation and one retired leased generation.

`prepare_box()` rejects a candidate when:

```text
retired_leases > 0 AND current_leases > 0
```

or when:

```text
candidate_bytes >
    budget − retained_current_bytes − live_retired_bytes
```

Source: `std/mem/frozen_version_slot.kova:262-284`.

Most importantly, `publish()` consumes the candidate on every rejection (`std/mem/frozen_version_slot.kova:287-315`).

### Publication outcomes

```kova
pub enum PublishOutcome {
    Published(u64),
    Superseded,
    Deferred,
    Cancelled,
    Closed,
}

impl WorkspacePublisher {
    pub fn acquire(
        self
    ) -> Result[WorkspaceReadLease, MemErr]

    pub fn try_publish(
        mut self,
        candidate: WorkspaceVersion,
        requested_revision: u64
    ) -> Result[PublishOutcome, MemErr]

    pub fn close(
        mut self
    ) -> Result[void, MemErr]
}
```

`try_publish()` borrows the caller-owned candidate. Each slot attempt passes an independently retained version.

```kova
let attempt = candidate.retain_version()

let result = self.slot.publish(
    move attempt,
    ByteSize.b(
        builtin.lossy_to[u64](candidate.retained_bytes)
    ),
)
```

### Backpressure algorithm

| Step | Required action |
|---|---|
| 1 | Retain only the newest pending revision |
| 2 | Drop obsolete unpublished candidates |
| 3 | Reject a candidate permanently exceeding the slot budget |
| 4 | Attempt publication through a retained candidate |
| 5 | On `BudgetBackpressure`, cancel superseded background analysis |
| 6 | Release publisher-owned unnecessary leases |
| 7 | Wait outside all locks for reader-release progress |
| 8 | Recheck cancellation, revision and deadline |
| 9 | Retry with a fresh retained candidate |
| 10 | On bounded-wait exhaustion, return `Deferred` and retain only the newest work description |

Proposed wait sequence:

```text
1 ms → 2 ms → 4 ms → 8 ms → 16 ms → 16 ms
```

Total wait is bounded by the earlier of 47 ms and the request deadline.

A deferred publication stores the revision and immutable input identity. A full unpublished candidate may be retained only when independently admitted by T2 and pressure remains below High.

### Error disposition

| `VersionSlotErr` | Handling |
|---|---|
| `BudgetBackpressure` | Coalesce, cancel, bounded wait, retry |
| `ConcurrentPublishRejected` | Route through the single publisher coordinator |
| `Cancelled` | Drop candidate and stop |
| `SlotClosed` | Stop publication |
| `AlreadyClosed` | Idempotent shutdown handling |
| `InvalidCandidateBytes` | Internal sizing error |
| `OutOfMemory` | Pressure checkpoint and typed resource failure |

Publication does not force the destruction of an active reader.

---

# 5. T3 and T4 — Scratch frames and worker-local state

## 5.1 Existing worker retention problem

The daemon currently documents that joined DAG work installs worker-backed AST, HIR and exports into `QueryDb`.

Consequently, worker arenas remain live until the database retires.

Evidence: `compiler/driver_daemon_query.kova:59-96`.

The new architecture removes this ownership relationship.

Every worker can reclaim its query scratch immediately after completing publication and reaching quiescence.

---

## 5.2 Work records and handles

```kova
@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct WorkCell {
    pub index: u32,
    pub next: u32,
    pub flags: u32,
    pub auxiliary: u32,
}

pub struct WorkerObjectHandle {
    pub worker_id: u32,
    pub pool_incarnation: u64,
    pub handle: GenHandle,
}

pub enum WorkerState {
    Free,
    Reserved,
    Running,
    Draining,
    Retired,
}
```

The existing generation handle has a `u32` slot and `u32` generation. Generation zero is reserved (`std/mem/gen_handle.kova:16-63`).

`PoolHandle[T]` uses the same packed ordering:

```text
packed = (generation << 32) | slot
```

Source: `std/mem/object_pool.kova:59-110`.

The conversion is explicit.

```kova
pub fn to_gen_handle[T](
    handle: PoolHandle[T]
) -> GenHandle {
    return GenHandle.new(
        handle.slot_index(),
        handle.generation_id(),
    )
}

pub fn to_pool_handle[T](
    handle: GenHandle
) -> PoolHandle[T] {
    return PoolHandle[T].from_raw(handle.pack_u64())
}
```

A handle is valid only when its worker ID, pool incarnation, index, occupancy and generation all match.

The existing pool permanently retires slots on generation exhaustion (`std/mem/object_pool.kova:488-501`).

Pool replacement also increments `pool_incarnation`, preventing an old handle from accidentally matching a newly constructed pool.

---

## 5.3 `WorkerMemoryContext`

```kova
@unique
pub struct WorkerMemoryContext {
    worker_id: u32,
    incarnation: u64,

    state: WorkerState,

    ledger: MemLedger,
    quota: LedgerQuota,

    work_cells: ObjectPool[WorkCell],

    bitset_words: OwnedVec[u64],
    dense_indices: OwnedVec[u32],
    reusable_bytes: OwnedVec[u8],

    active_request: u64,
    active_depth: u32,

    next_frame_id: u64,

    pressure_seq: u64,
    completed_queries: u64,
}

impl WorkerMemoryContext {
    pub fn create(
        worker_id: u32,
        ledger: MemLedger,
        config: TierBudgetConfig
    ) -> Result[WorkerMemoryContext, MemErr]

    pub fn begin_request(
        mut self,
        request: RequestMemory
    ) -> Result[WorkerScratchLane, MemErr]

    pub fn insert_cell(
        mut self,
        value: WorkCell
    ) -> Result[WorkerObjectHandle, MemErr]

    pub fn remove_cell(
        mut self,
        handle: WorkerObjectHandle
    ) -> Result[WorkCell, MemErr]

    pub fn pressure_checkpoint(
        mut self,
        level: PressureLevel
    ) -> Result[i64, MemErr]

    pub fn finish_request(
        mut self,
        move lane: WorkerScratchLane
    ) -> Result[void, MemErr]
}
```

Reference T4 per-worker boundaries are 4 MiB soft and 6 MiB hard for eight workers.

Create the object pool with:

```kova
ObjectPool[WorkCell].with_budget_and_ledger(
    "compiler.worker.cells",
    256,
    65536,
    worker_ledger.retain(),
)
```

The existing explicit-ledger constructor is verified at `std/mem/object_pool.kova:309-319`.

Create the local quota using:

```kova
worker_ledger.quota_with_quantum(
    ByteSize.b(262144)
)
```

Allocate reusable typed arrays through `OwnedVec.create()` under the same T4 worker ledger.

The quota is reserved for independent allocations that do not already charge the worker ledger automatically.

---

## 5.4 Scratch frame model

```kova
pub enum ScratchKind {
    Parse,
    Resolve,
    TypeCheck,
    BorrowCheck,
    EffectScc,
    PirLower,
    DirectLower,
    Verify,
    Comptime,
    Serialization,
}

@unique
pub struct WorkerScratchLane {
    request_id: u64,
    worker_id: u32,

    ledger: MemLedger,

    cached_arenas: ObjectPool[ScopeArena],
    cached_handles: [8]u64,

    stack: [64]u64,
    depth: u32,
    next_frame_id: u64,

    admitted_bytes: i64,
}

@unique
pub struct ScratchFrame {
    frame_id: u64,
    request_id: u64,
    worker_id: u32,

    depth: u32,
    kind: ScratchKind,

    arena: ScopeArena,

    bounded: Option[BoundedScratch],
    oversized: Option[OversizedGrant],

    active: bool,
}

@unique
pub struct BoundedScratch {
    arena: BoundedArena,
    charge: LedgerChargeGuard,
    scrub_on_exit: bool,
}

@unique
pub struct OversizedGrant {
    ticket_id: u64,
    request_id: u64,
    limit_bytes: i64,

    ledger: MemLedger,
    admission: SharedHandle[GrantAdmission],
}

pub struct GrantAdmission {
    pub ticket_id: u64,
    pub reserved_bytes: i64,
    pub worker_id: u32,
}
```

Only the worker's active request owns `WorkerScratchLane`.

The cached arenas are request-scoped T3 resources.

The worker context and its reusable independent arrays are T4 resources.

### Scratch API

```kova
impl WorkerScratchLane {
    pub fn enter(
        mut self,
        kind: ScratchKind,
        requested_bytes: i64
    ) -> Result[ScratchFrame, MemErr]

    pub fn leave(
        mut self,
        move frame: ScratchFrame,
        pressure: PressureLevel
    ) -> Result[void, MemErr]

    pub fn depth(self) -> u32

    pub fn drain(mut self) -> Result[void, MemErr]
}

impl ScratchFrame {
    pub fn id(self) -> u64

    pub fn depth(self) -> u32

    pub fn bytes_used(self) -> i64

    pub fn retained_bytes(self) -> i64

    pub fn run[R](
        mut self,
        body: @no_suspend fn(mut ScopeArena) -> Result[R, MemErr]
    ) -> Result[R, MemErr]
}
```

`run` is compiler-internal. Its return type must be restricted through the publication boundary to scalars, owned values and frozen artifact handles.

A frame cannot return an arena-backed descriptor or borrowed slice.

### Nested query discipline

```text
worker 2 / request 93

depth 0    TypeCheck(A)     arena A
               │
depth 1        └─ Layout(B) arena B
                      │
depth 2               └─ Resolve(C) arena C
```

Mandatory invariants:

1. Every active depth owns a distinct `ScopeArena`.
2. `enter` increments depth only after successfully acquiring the child arena.
3. The top stack entry records the child frame ID.
4. `leave` requires the completing frame to equal the top stack entry.
5. Only the completing frame can be reset.
6. Parent arena generation, cursor and initialized contents remain unchanged.
7. Frames must not survive a suspension unless all scratch storage has first been released.
8. Depth overflow returns `MemErr.RecursionLimit`.

A child operation may read a parent-owned immutable input for the dynamic extent of a synchronous call. It cannot retain the parent address in a published object or in asynchronous work.

---

## 5.5 Explicit `FirstChunkOnly` policy

The existing `ScopeArena.new` resolves through `with_bounds` and selects Adaptive retention (`std/mem/scope_arena.kova:395-419`).

The explicit `with_initial_and_ledger` constructor also selects Adaptive (`std/mem/scope_arena.kova:427-435`).

Use the following construction path.

```kova
import std.bytes.bytesize.{ByteSize}
import std.mem.{RetainPolicy}
import std.mem.ledger.{MemLedger, LedgerRef}
import std.mem.scope_arena.{ScopeArena, ArenaErr}

pub fn create_query_arena(
    ledger: MemLedger,
    first_chunk: ByteSize,
    maximum: ByteSize
) -> Result[ScopeArena, ArenaErr] {
    return ledger.with_scope(
        |_current: LedgerRef| -> Result[ScopeArena, ArenaErr] {
            return ScopeArena.with_policy(
                "compiler.query",
                first_chunk,
                maximum,
                RetainPolicy.FirstChunkOnly,
            )
        }
    )
}
```

Initial payload capacity is 65,536 bytes.

The first physical charge is 65,552 bytes including the standard chunk header (`std/mem/scope_arena.kova:354-365`).

This distinction matters when calculating admission close to the hard limit.

### Reset semantics

The existing frame reset:

- Invalidates previous-generation handles.
- Executes registered destructors.
- Trims excess chunks.
- Rewinds the first chunk.

Evidence: `std/mem/scope_arena.kova:309-329,704-725`.

The ordinary POD-only, single-chunk reset is O(1).

A frame with extra chunks or registered destructors requires work proportional to released chunks and destructors. SDD-02 does not claim unconditional O(1) reset.

### `step` usage

The existing `ScopeArena.step()` accepts `fn() -> R`, binds the ambient manager, and registers an unwind reset guard (`std/mem/scope_arena.kova:454-463,818-830`).

Use it for providers using ambient allocation.

For explicit typed block builders, implement the following sibling API in `std.mem`:

```kova
impl ScopeArena {
    pub fn step_with[R](
        mut self,
        body: @no_suspend fn(mut ScopeArena) -> R
    ) -> R
}
```

It uses the same owned unwind guard and reset protocol as the existing `step`.

`ScratchFrame.run` delegates to `step_with`. `WorkerScratchLane.leave` returns the already-reset arena to the appropriate idle slot without performing a second reset.

---

## 5.6 Ordinary scratch admission

The T3 scheduler maintains commitment accounting independently of actual ledger usage.

For eight workers:

```text
base execution commitment = 8 MiB per active worker lane
ordinary lane hard limit  = 12 MiB
aggregate T3 hard limit   = 96 MiB
```

The initial commitment is a scheduler reservation.

Physical allocations are charged by the arena's ledger.

A nested frame requests capacity from its existing lane. It cannot independently obtain another full 12 MiB allowance.

The worker lane ledger therefore bounds the aggregate memory of all nested ordinary frames for that worker and request.

The remaining T3 capacity is available for additional ordinary demand or oversized functions, subject to root pressure.

Scheduling commitments must be checked under serialized admission, while `MemLedger` remains the final allocation authority.

---

## 5.7 Oversized-function grants

A large function requiring more than the ordinary 12 MiB lane limit receives a separate admitted temporary child.

```kova
pub struct ScratchGrantRequest {
    pub request_id: u64,
    pub worker_id: u32,
    pub predicted_bytes: i64,
    pub deadline_ns: u64,
}

pub enum GrantDecision {
    Granted(OversizedGrant),
    Queue,
    ReduceParallelism,
    Rejected,
}

pub trait ScratchGovernor {
    pub fn admit_oversized(
        mut self,
        request: ScratchGrantRequest
    ) -> Result[GrantDecision, MemErr]

    pub fn release_oversized(
        mut self,
        ticket_id: u64
    ) -> Result[void, MemErr]
}
```

### Grant sizing

```text
required = align_up(predicted_bytes + allocation_overhead, 1 MiB)

normal maximum     = 12 MiB
oversized maximum  = 32 MiB
```

Conditions for admission:

```text
required ≤ oversized_grant_max

existing_T3_commitments + required ≤ T3.hard

projected_root_usage ≤ process.hard

cleanup reserve remains available
```

Existing worker commitments that are replaced by the oversized grant are released through the scheduler before performing the aggregate check.

A grant is charged through one of two routes.

| Grant backing | Charge |
|---|---|
| `ScopeArena` | Automatic charge to grant child ledger |
| `BoundedArena` | Explicit `LedgerChargeGuard` for slab capacity |

The governor's commitment counter is never independently passed to `MemLedger.try_charge()` when the grant already uses automatically charged backing.

### Release protocol

1. Finish all asynchronous or external users of the scratch memory.
2. Promote final outputs to T2.
3. Destroy temporary bounded or scope arenas.
4. Verify `grant.ledger.used_bytes() == 0`.
5. Release the scheduler commitment exactly once.
6. Return the worker lane to ordinary operation.

Oversized arenas are never placed into the reusable frame cache.

An oversized function exceeding 32 MiB must use a provider-specific partitioned algorithm or fail deterministically with a resource diagnostic. The compiler cannot silently create an unbounded arena.

---

## 5.8 `BoundedArena` wrapper

The pinned `BoundedArena` directly allocates its capacity using `__alloc_state()` and exposes a manual `drop(mut self)` operation.

Evidence: `std/mem/bounded_arena.kova:37-69,139-165`.

It provides `reset(zero_scrub: bool)`. There is no `reset_scrubbed()` method in the inspected implementation.

```kova
impl BoundedScratch {
    pub fn create(
        ledger: MemLedger,
        capacity: i64,
        scrub_on_exit: bool
    ) -> Result[BoundedScratch, MemErr]

    pub fn try_alloc(
        mut self,
        size: i64,
        alignment: i64
    ) -> Result[i64, MemErr]

    pub fn reset(mut self) -> void

    pub fn reset_scrubbed(mut self) -> void
}
```

The compiler wrapper's `reset_scrubbed()` delegates to `arena.reset(true)`.

```kova
impl Drop for BoundedScratch {
    fn drop(move self) -> void {
        let BoundedScratch {
            arena: mut arena,
            charge: move charge,
            scrub_on_exit: scrub,
        } = move self

        if scrub {
            arena.reset(true)
        }

        arena.drop()
        drop(move charge)
    }
}
```

All exposed offsets must pass `is_allocated_range`, which checks the initialized allocation prefix (`std/mem/bounded_arena.kova:130-137`).

`is_valid_range` checks capacity only and is insufficient when validating a reference to allocated data.

Use scrubbed resets for compile-time execution and other cross-invocation isolation boundaries.

---

## 5.9 T4 retention and quiescence

| Level | Reusable arrays | Object pools | Quota |
|---|---|---|---|
| Normal | Retain bounded capacity | Reuse vacant slots | Normal quantum |
| Soft | Release oversized idle arrays | Stop speculative pool growth | `flush_unused()` |
| High | Replace idle arrays with small defaults | Destroy fully idle oversized pools | Flush all unused slack |
| Hard | Release nonessential idle arrays | Release all quiescent idle pools | Release unused tickets |

`ObjectPool.clear()` keeps its allocation capacity (`std/mem/object_pool.kova:744-747`).

Actual pressure reclamation requires dropping or rebuilding the pool.

### Worker state machine

```text
Free(g)
   │ reserve
   ▼
Reserved(g)
   │ dispatch
   ▼
Running(g)
   │ completed / cancelled
   ▼
Draining(g)
   │ all users stopped
   │ all leases released
   │ all frames reclaimed
   ▼
Free(g+1)
```

A failed reservation releases reservation ownership without creating a running job.

A dispatch failure drains any already-started children before recycling the worker.

A timeout never establishes quiescence. An unresponsive external operation leaves its worker in `Draining` or transitions it to `Retired`.

This follows `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:74-79,93`.

---

# 6. Unified `ArtifactStore`

## 6.1 Existing storage boundaries

The relevant implementations currently provide overlapping functionality.

| Existing component | Verified behavior |
|---|---|
| `build_cas.kova:35-66` | Shared GC pin acquired during cache opening |
| `build_cas.kova:227-273` | BLAKE3-addressed blobs, 256 MiB bound, corrupt blobs treated as misses |
| `build_cas.kova:282-305` | Action keys incorporating upstream semantic facts |
| `build_cas.kova:580-608` | Checksummed action record framing |
| `build_cas.kova:663-725` | Exact and early-cutoff action lookup |
| `build_cas.kova:757-765,801-814` | Native filesystem publication and locking interfaces |
| `daemon_flat_cas.kova:142-160` | Heap copy on every mirror hit |
| `daemon_flat_cas.kova:178-221` | Heap copy on insertion and eviction by byte size |
| `daemon_flat_cas.kova:244-271` | Disabled global operations and disk fallback copying |
| `dev_cache/cas_singleflight.kova:19-31` | Lookup, acquire, recheck, publish coordination |
| `dev_cache/cas_singleflight.kova:80-167` | Leader, follower and takeover states |
| `dev_cache/cas_singleflight.kova:173-233` | Lease renewal and generation-fenced publication |

The replacement consolidates all physical byte ownership, persistence, GC pinning, writer coordination and mirror management.

Domain-specific interpretation remains outside the store.

---

## 6.2 Identity model

```kova
@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct ContentDigest {
    pub bytes: [32]u8,
}

@repr(.c)
@derive(Eq, Hash, BitwiseCopy, AnyBitPattern, NoPadding)
pub struct ActionKey {
    pub bytes: [32]u8,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct BlobRef {
    pub digest: ContentDigest,
    pub size: u64,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct RecordStamp {
    pub bytes: [16]u8,
}
```

```kova
pub enum ArtifactDomain {
    PackageExports,
    DefinitionFacts,
    Pir,
    Cbpir,
    CguSummary,
    Object,
    FinalBinary,
    BuildMetadata,
    Sysroot,
    ComptimeResult,
    VerificationReport,
}
```

```text
ContentDigest = BLAKE3(exact payload bytes)

ActionKey = BLAKE3(
    canonical action domain,
    schema,
    compiler identity,
    target and ABI,
    relevant options,
    source identities,
    ordered dependency projections,
    external input identities
)
```

A domain validator supplies the canonical action ingredients.

Worker IDs, timestamps used only for scheduling, memory limits and local intern IDs cannot enter the action key.

The physical content address stops at the byte representation. Semantic compatibility is established separately.

---

## 6.3 Store errors and operation contracts

```kova
pub enum StoreErr {
    InvalidKey,
    InvalidLength,
    InvalidRange,
    InvalidRecord,
    UnsupportedSchema,
    CorruptBlob,
    CorruptRecord,
    DigestMismatch,
    BudgetExceeded,
    OutOfMemory,
    Io,
    Busy,
    NestedWriter,
    StaleWriter,
    Cancelled,
    DeadlineExceeded,
    Closed,
}

pub enum InvalidateReason {
    CorruptRecord,
    CorruptBlob,
    SchemaMismatch,
    StaleDependencies,
    InvalidSemantics,
    ProvenanceMismatch,
    ExplicitEviction,
}

pub struct StoreConfig {
    pub maximum_blob_bytes: u64,
    pub maximum_record_bytes: u64,

    pub mirror_soft_bytes: i64,
    pub mirror_hard_bytes: i64,
    pub maximum_mirror_entry_bytes: i64,

    pub maximum_live_readers: u32,
    pub maximum_writers: u32,
    pub maximum_staging_bytes: u64,

    pub writer_lease_ms: u64,
    pub maximum_wait_ms: u64,
}
```

Proposed defaults:

| Limit | Value |
|---|---:|
| Blob | 256 MiB |
| Action record | 1 MiB |
| Mirror soft | 8 MiB |
| Mirror hard | 16 MiB |
| Single mirror entry | 4 MiB |
| Live read tickets | 4,096 |
| Active writers | 64 |
| Total disk staging | 512 MiB |
| Writer lease | 5,000 ms |
| Follower wait | Bounded by request deadline, maximum 5,000 ms per attempt |

The first two limits preserve existing bounds at `compiler/build_cas.kova:240-242,563-564`.

The former 128 MiB default flat-mirror setting (`compiler/daemon_flat_cas.kova:46-63`) is replaced by the T2-managed mirror budget.

---

## 6.4 Artifact leases

```kova
@unique
pub struct HostFile {
    handle: i64,
}

@unique
pub struct HostLock {
    handle: i64,
}

@unique
pub struct HostMapping {
    address: i64,
    mapped_bytes: u64,
    charge: LedgerChargeGuard,
}

@unique
pub struct ResidentBytes {
    bytes: OwnedVec[u8],
}

pub enum ByteBacking {
    Resident(SharedHandle[ResidentBytes]),
    File(HostFile),
}

@unique
pub struct LeaseBody {
    backing: ByteBacking,
    pin: GcLease,

    digest: ContentDigest,
    length: u64,

    dependencies: OwnedVec[BlobRef],
}

@unique
pub struct ArtifactLease {
    body: SharedHandle[LeaseBody],

    digest: ContentDigest,
    length: u64,

    action: Option[ActionKey],
    record_stamp: Option[RecordStamp],
}

@unique
pub struct ArtifactSliceLease {
    parent: ArtifactLease,
    mapping: Option[HostMapping],

    address: i64,
    offset: u64,
    length: u64,
}
```

`HostFile`, `HostLock` and `HostMapping` implement platform-specific RAII destruction in `artifact/host_io.kova`.

```kova
impl ArtifactLease {
    pub fn retain(self) -> ArtifactLease

    pub fn digest(self) -> ContentDigest

    pub fn len(self) -> u64

    pub fn read_at(
        self,
        offset: u64,
        destination: []mut u8
    ) -> Result[void, StoreErr]

    pub fn slice(
        self,
        offset: u64,
        length: u64,
        window_ledger: MemLedger
    ) -> Result[ArtifactSliceLease, StoreErr]
}

impl ArtifactSliceLease {
    pub fn len(self) -> u64

    pub fn visit[R](
        self,
        visitor: @no_suspend fn([]u8) -> R
    ) -> R
}
```

### Lease semantics

- `ArtifactLease` pins immutable content.
- Retention duplicates the lifetime reference without copying payload bytes.
- Resident storage exposes a borrowed byte range.
- File-backed storage obtains an immutable, page-aligned mapping for the selected range.
- The mapping owns its explicit T2 window charge.
- Slice destruction unmaps the window before releasing its parent.
- `read_at` supports bounded streaming with caller-provided storage.
- A zero-length blob is valid.
- Invalid ranges are rejected through checked subtraction.

All byte visitors are nonescaping. No returned view may outlive its `ArtifactSliceLease`.

A mapped range whose physical charge cannot be admitted uses a bounded streaming decoder or propagates resource backpressure.

---

## 6.5 `GcPinTable`

The pinned `BuildCas` holds a process-wide shared GC lock during its lifetime. An indefinitely retained sysroot lease would make that strategy unsuitable for a persistent daemon.

Replace it with short-lived root coordination and content-level lifetime pins.

```kova
@unique
pub struct GcPinTable {
    counters: PinnedBuffer[u64],
    stripe_count: u32,
    incarnation: u64,
}

@unique
pub struct GcPinTicket {
    table: SharedHandle[GcPinTable],

    counter_address: usize,
    stripe: u32,

    process_lock: HostLock,
    digest: ContentDigest,
}

@unique
pub struct GcLease {
    ticket: SharedHandle[GcPinTicket],
}

impl GcLease {
    pub fn retain(self) -> GcLease

    pub fn digest(self) -> ContentDigest
}
```

Use 4,096 fixed pin stripes initially.

```text
stripe = first_12_bits(ContentDigest)
```

The counter buffer is allocated once and never resized.

A stripe is a conservative pin. Two unrelated digests sharing a stripe may temporarily delay each other's collection. They cannot cause premature deletion.

### Acquire protocol

1. Acquire a shared root coordination lock.
2. Resolve and validate the selected content identity.
3. Acquire the corresponding shared cross-process stripe lock.
4. Increment the process-local atomic stripe counter.
5. Open the immutable content file.
6. Install the `GcPinTicket`.
7. Release the root coordination lock.

The ticket retains stable counter storage and the OS-level lock.

Partial acquisition failure rolls back every completed step.

### Release protocol

The final retained ticket:

1. Releases readers and mappings.
2. Decrements the process-local counter atomically.
3. Releases its OS stripe lock.
4. Releases pin-table ownership.

### GC protocol

1. Obtain exclusive root coordination.
2. Snapshot valid action records and their referenced content.
3. Compute the unreferenced candidate set.
4. Attempt an exclusive, non-blocking lock for each candidate stripe.
5. Skip any pinned stripe.
6. Recheck reachability before deletion.
7. Delete eligible content and synchronize its parent directory.
8. Release locks and emit reclamation counters.

GC must never wait indefinitely for a pinned content stripe.

The store's mirror, active writers, leases, pending publication candidates and sysroot handles all participate in the pinning protocol.

---

## 6.6 Writer coordination

```kova
pub enum FlightState {
    InFlight,
    Published,
    Failed,
    Cancelled,
}

pub struct WriterFence {
    pub owner_pid: u64,
    pub boot_epoch: u64,
    pub generation: u64,
}

@unique
pub struct FlightEntry {
    key: ActionKey,
    fence: WriterFence,

    state: FlightState,

    lease_deadline_ms: u64,
    followers: u32,

    result: Option[BlobRef],
}

@unique
pub struct SingleflightTable {
    slots: ObjectPool[FlightEntry],
    index: OwnedMap[ActionKey, u64],
    next_generation: u64,
}

pub struct WaitTicket {
    pub action: ActionKey,
    pub generation: u64,
    pub retry_after_us: u64,
}

@unique
pub struct ArtifactWriter {
    action: ActionKey,
    domain: ArtifactDomain,

    fence: WriterFence,

    staging: HostFile,
    staging_id: [16]u8,

    action_lock: HostLock,

    hasher: Blake3Hasher,
    bytes_written: u64,
    maximum_bytes: u64,

    committed: bool,
}

pub enum WriteStart {
    Hit(ArtifactLease),
    Leader(ArtifactWriter),
    Follower(WaitTicket),
}

impl ArtifactWriter {
    pub fn append(
        mut self,
        bytes: []u8
    ) -> Result[void, StoreErr]

    pub fn bytes_written(self) -> u64
}
```

### Leader selection

The singleflight key is the full 256-bit `ActionKey`.

1. Execute optimistic lookup.
2. On a miss, check the in-process flight table.
3. Return a follower ticket if a leader exists.
4. Otherwise reserve a generation-fenced leader slot.
5. Acquire the cross-process action lock.
6. Recheck the action record while holding the lock.
7. Return a hit if another process already published.
8. Otherwise establish staging ownership.

This retains the useful second-lookup discipline of `compiler/dev_cache/cas_singleflight.kova:19-31`.

### Locking rules

- At most one action-writer lock may be held by an operation.
- A writer must not recursively request another writer.
- All dependencies must be resolved before acquiring a writer lock.
- The store's in-memory coordination lock is never held across filesystem operations, provider execution or waits.
- Content stripe locks are acquired in ascending stripe order when several are required.
- GC uses non-blocking stripe acquisition.
- A file lock cannot be replaced by a timeout-based assumption of ownership.

### Cancellation and takeover

A follower cancellation releases only that follower's wait registration.

A live leader remains responsible for publishing or aborting its own operation.

An expired writer lease initiates a liveness check. It does not authorize a competing writer to overwrite a still-locked file.

A takeover requires:

- Confirmed predecessor exit or relinquishment.
- Successful acquisition of the OS action lock.
- A fresh writer generation.
- A second action lookup.
- A final ownership fence immediately before action publication.

The existing expected-generation check at `compiler/dev_cache/cas_singleflight.kova:203-233` must be extended to the actual persistent publication boundary.

Backoff starts at 200 microseconds and doubles to a 12,800-microsecond cap, consistent with the existing coordinator's backoff range at lines 54–61.

---

## 6.7 `ArtifactStore` API

```kova
pub trait ArtifactStore {
    pub fn get(
        self,
        digest: ContentDigest
    ) -> Result[Option[ArtifactLease], StoreErr]

    pub fn lookup(
        self,
        action: ActionKey
    ) -> Result[Option[ArtifactLease], StoreErr]

    pub fn begin_write(
        self,
        action: ActionKey,
        domain: ArtifactDomain,
        maximum_bytes: u64
    ) -> Result[WriteStart, StoreErr]

    pub fn commit(
        self,
        move writer: ArtifactWriter,
        dependencies: []BlobRef
    ) -> Result[ArtifactLease, StoreErr]

    pub fn acquire_gc_lease(
        self,
        digest: ContentDigest
    ) -> Result[GcLease, StoreErr]

    pub fn invalidate(
        self,
        action: ActionKey,
        expected: RecordStamp,
        reason: InvalidateReason
    ) -> Result[bool, StoreErr]
}
```

Concrete service:

```kova
@unique
pub struct ArtifactStoreState {
    mirror: ArtifactMirror,
    flights: SingleflightTable,

    active_readers: u32,
    active_writers: u32,
    staging_bytes: u64,

    closing: bool,
}

@unique
pub struct NativeArtifactStore {
    config: StoreConfig,

    root: HostFile,

    state: SharedHandle[ArtifactStoreState],
    pins: SharedHandle[GcPinTable],

    control_ledger: MemLedger,
    mirror_ledger: MemLedger,
    window_ledger: MemLedger,
}

impl ArtifactStore for NativeArtifactStore {
    pub fn get(
        self,
        digest: ContentDigest
    ) -> Result[Option[ArtifactLease], StoreErr]

    pub fn lookup(
        self,
        action: ActionKey
    ) -> Result[Option[ArtifactLease], StoreErr]

    pub fn begin_write(
        self,
        action: ActionKey,
        domain: ArtifactDomain,
        maximum_bytes: u64
    ) -> Result[WriteStart, StoreErr]

    pub fn commit(
        self,
        move writer: ArtifactWriter,
        dependencies: []BlobRef
    ) -> Result[ArtifactLease, StoreErr]

    pub fn acquire_gc_lease(
        self,
        digest: ContentDigest
    ) -> Result[GcLease, StoreErr]

    pub fn invalidate(
        self,
        action: ActionKey,
        expected: RecordStamp,
        reason: InvalidateReason
    ) -> Result[bool, StoreErr]
}
```

The concrete service owns mutable coordination through bounded synchronized state.

Private writer/drop cleanup records retain the relevant service control ownership until leader completion. Asynchronous host cleanup is recorded in a bounded drain queue before the writer is released.

The host must drain that queue before store teardown.

---

## 6.8 Persistent storage layout

Use a new cache namespace. Old action records and legacy flat-cache keys cannot enter the new reader.

```text
cache/v2/
  blobs/
    ab/
      <64 hex content digest>

  actions/
    cd/
      <64 hex action key>

  locks/
    gc.active
    actions/
      <64 hex action key>
    pins/
      <3 hex stripe>

  staging/
    <writer nonce>.blob
    <writer nonce>.record

  quarantine/
    blobs/
    actions/
```

Blob files contain raw bytes.

A blob's filename is the complete lowercase BLAKE3 digest of its file contents.

### Action record format `KAC2`

All numeric fields are little-endian.

| Offset | Width | Field |
|---:|---:|---|
| 0 | 4 | ASCII `KAC2` |
| 4 | 2 | Record version `2` |
| 6 | 2 | Artifact domain tag |
| 8 | 32 | Full `ActionKey` |
| 40 | 16 | `RecordStamp` |
| 56 | 4 | Blob reference count |
| 60 | 4 | Flags, initially zero |
| 64 | `40 × N` | Ordered `BlobRef` records |
| `64 + 40N` | 32 | Record checksum |

Each `BlobRef` contains 32 digest bytes followed by a little-endian 64-bit length.

```text
record_bytes = 96 + 40 × N
```

Constraints:

```text
1 ≤ N ≤ 1024
record_bytes ≤ maximum_record_bytes
flags = 0
```

Reference zero is the primary artifact. Further references represent explicitly retained dependencies such as build metadata.

The trailing checksum is BLAKE3-256 over the canonical action-record domain, expected action key and all preceding record bytes.

The filename key must equal the encoded key.

`RecordStamp` distinguishes successive publications for compare-and-invalidate operations.

---

## 6.9 Atomic publication protocol

The existing cache filesystem exposes publication and parent synchronization interfaces at `compiler/build_cas.kova:757-765,801-814`.

The new host implementation must verify the following stronger transactional contract on each supported platform.

```text
begin_write
   │
   ▼
Create exclusive staging file on destination filesystem
   │
   ▼
Stream bytes and compute BLAKE3
   │
   ▼
Validate length and finalize digest
   │
   ▼
Flush and fsync staging blob
   │
   ▼
Publish immutable content path
   │
   ▼
Synchronize blob parent directory
   │
   ▼
Write canonical KAC2 staging record
   │
   ▼
Flush and fsync staging record
   │
   ▼
Verify leader fence
   │
   ▼
Atomically replace action record
   │
   ▼
Synchronize action parent directory
   │
   ▼
Mark flight published
```

### Blob publication rules

- Two concurrent writers may produce identical content.
- If a valid existing blob matches the computed content digest, discard the redundant staging file.
- If an existing blob fails integrity validation, acquire exclusive repair authority and quarantine it.
- Existing leased content remains valid until the relevant lease is released.
- Publication must occur on the same filesystem as staging.
- Every referenced blob is durable before the action record becomes visible.
- A failed action publication can leave an unreachable durable blob. GC reclaims it later.
- A partial staging file cannot produce a cache hit.

### Failure handling

An uncommitted `ArtifactWriter` must arrange:

1. Staging descriptor closure.
2. Staging file cleanup.
3. Release of action and transient GC locks.
4. Flight transition to failed or cancelled.
5. Release of staging admission.
6. Follower notification.

Cleanup that requires blocking filesystem operations runs through the host's bounded cleanup service.

A store shutdown with unresolved writer cleanup remains in `Draining`.

---

## 6.10 Corruption and quarantine

| Condition | Store response | Domain response |
|---|---|---|
| Missing action | Miss | Recompute |
| Invalid action checksum | Quarantine record | Recompute |
| Missing referenced blob | Invalidate matching action | Recompute |
| Blob digest mismatch | Quarantine blob and invalidate matching records | Recompute |
| Unsupported schema | Ignore incompatible record | Rebuild compatible representation |
| Structurally valid but stale metadata | Preserve content unless otherwise invalid | Reject semantic reuse |
| Provenance mismatch | Reject authoritative reuse | Verify current inputs or recompute |
| Invalid caller key | Typed error | Caller correction |

Quarantine must compare the observed record stamp or file identity before modifying the namespace.

A reader reporting an old corrupt entry cannot remove a concurrently repaired entry.

Quarantine is bounded by count and disk bytes. The proposed defaults are 256 entries and 64 MiB, with oldest-first removal during GC.

---

## 6.11 Bounded in-memory mirror

```kova
@unique
pub struct MirrorEntry {
    digest: ContentDigest,
    bytes: SharedHandle[ResidentBytes],

    capacity_bytes: i64,
    last_used: u64,
}

@unique
pub struct ArtifactMirror {
    ledger: MemLedger,

    index: OwnedMap[ContentDigest, u64],
    entries: ObjectPool[MirrorEntry],

    clock: u64,
    soft_limit: i64,
    hard_limit: i64,
    max_entry_bytes: i64,

    hits: u64,
    misses: u64,
    evictions: u64,
}
```

Mirror lookup uses the full content digest.

### Required behavior

- A hit retains the immutable resident-byte owner.
- No per-hit payload copy occurs.
- The mirror never retains an independently mutable byte buffer.
- Large entries bypass the mirror.
- Mirror capacity includes allocation capacity, indices, control ownership and entries.
- Entries currently retained by active leases remain charged after index eviction.
- A mirror insertion that cannot fit after bounded eviction bypasses caching.
- The mirror can drop its own reference without invalidating existing readers.
- Mirror eviction must not erase semantic validation requirements.

The current copy-on-hit and copy-on-put logic at `compiler/daemon_flat_cas.kova:142-160,178-221` is removed.

The proposed mirror hard limit of 16 MiB is enforced by its own T2 child ledger.

---

## 6.12 Domain-specific validators

**Artifact retrieval grants access to verified bytes only.**

```kova
pub enum ValidationErr {
    InvalidFormat,
    UnsupportedSchema,
    WrongDomain,
    WrongPackage,
    WrongTarget,
    WrongCompiler,
    StaleDependency,
    InvalidRelocation,
    InvalidOwnershipFacts,
    InvalidAbi,
    MissingProvenance,
    MissingLiveAuthority,
    ResourceFailure,
}

pub struct ArtifactExpectation {
    pub domain: ArtifactDomain,
    pub action: ActionKey,

    pub compiler: Digest256,
    pub target_abi: Digest256,
    pub policy: Digest256,

    pub schema: u32,
}

pub trait ArtifactValidator[T] {
    pub fn validate(
        self,
        expected: ArtifactExpectation,
        move bytes: ArtifactLease
    ) -> Result[T, ValidationErr]
}
```

Validators are owned by their respective semantic domains.

| Validator | Required checks |
|---|---|
| Package exports | Package identity, KQEX schema, range tables, relocations, semantic digests |
| CBPIR | Version, target, structural bounds, opcode and type references |
| CGU summary | Compiler identity, ABI fingerprints, reachability summary schema |
| Object | Target object format, architecture, code-generation identity |
| Final binary | Toolchain, link inputs, target and executable integrity |
| Comptime | Inputs, positive and negative read sets, policy and fuel model |
| Verification report | Solver and obligation environment, report integrity |
| Sysroot | KSYS1 envelope, module directory, configured source identity |

### Provenance boundary

The pinned query cache already reconstructs source provenance from current inputs rather than trusting the sidecar (`compiler/kova_query_cache.kova:1156-1161`).

`QueryDb.verified_manager_package()` validates manager source contents against an installed or compiler-associated source root (`compiler/kova_query_graph.kova:401-439`).

Preserve this authority boundary.

A serialized artifact cannot self-declare:

- `verified_std_mem`.
- A trusted manager implementation.
- Live Manager-PCO authority.
- Permission to omit a runtime check.
- Validity of the active solver environment.
- Equivalence to the configured standard-library distribution.

Cached proof reports remain observations. Live operation-bound authority must be independently established.

### Early-cutoff preservation

The existing exact and early action lookup paths are separate at `compiler/build_cas.kova:683-725`.

Maintain independent candidate evaluation above `ArtifactStore`.

A corrupt exact candidate may still permit a valid early-cutoff candidate. The semantic validator must independently establish that the early candidate's recorded projections and dependencies remain valid.

---

# 7. Lazy `KSYS1` sysroot bundle

## 7.1 Verified wire format

The existing sysroot uses `KSYS1` version 2.

Source: `compiler/kova_std_sysroot.kova:31-78`.

```kova
pub const KSYS_MAGIC_U64: u64 = 0x000000315359534b

pub const KSYS_VERSION: u32 = 2

pub const KSYS_FLAG_HAS_BLAKE3: u32 = 1

pub const KSYS_HEADER_SIZE: i64 = 152

pub const KSYS_MOD_ENTRY_SIZE: i64 = 80

pub const KSYS_DEP_ENTRY_SIZE: i64 = 4

pub const KSYS_MAX_BUNDLE_BYTES: u64 = 268435456
```

The existing writer comment at line 815 says 72 bytes. The actual writer emits 80 bytes including `experimental` at offset 72 (`compiler/kova_std_sysroot.kova:819-830`).

The 80-byte layout is authoritative.

## 7.2 Header layout

| Offset | Width | Field |
|---:|---:|---|
| 0 | 8 | `KSYS1\0\0\0` |
| 8 | 4 | Version |
| 12 | 4 | Flags |
| 16 | 8 | Standard source digest |
| 24 | 8 | Manifest FNV64 digest |
| 32 | 4 | Module count |
| 36 | 4 | Dependency edge count |
| 40 | 8 | String-table offset |
| 48 | 8 | String-table length |
| 56 | 8 | Module-index offset |
| 64 | 8 | Module-index length |
| 72 | 8 | Dependency-edge offset |
| 80 | 8 | Dependency-edge length |
| 88 | 8 | Export section offset |
| 96 | 8 | Export section length |
| 104 | 8 | CBPIR section offset |
| 112 | 8 | CBPIR section length |
| 120 | 32 | Manifest BLAKE3 digest |

Total header size is 152 bytes.

The corresponding current reader is at `compiler/kova_std_sysroot.kova:300-331`.

## 7.3 Module layout

```kova
@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct SysrootModuleRow {
    pub name_offset: u32,
    pub name_length: u32,

    pub dependency_start: u32,
    pub dependency_count: u32,

    pub exports_digest: u64,
    pub hir_digest: u64,
    pub cbpir_digest: u64,

    pub exports_offset: u64,
    pub exports_length: u64,

    pub cbpir_offset: u64,
    pub cbpir_length: u64,

    pub experimental: u64,
}
```

| Offset | Width | Field |
|---:|---:|---|
| 0 | 4 | Module-name offset relative to string table |
| 4 | 4 | Module-name byte length |
| 8 | 4 | Dependency start index |
| 12 | 4 | Dependency count |
| 16 | 8 | Export digest |
| 24 | 8 | HIR digest |
| 32 | 8 | CBPIR digest |
| 40 | 8 | Absolute export offset |
| 48 | 8 | Export length |
| 56 | 8 | Absolute CBPIR offset |
| 64 | 8 | CBPIR length |
| 72 | 8 | Experimental flag |

Total module row size is 80 bytes.

The wire flag is an explicitly validated `u64` with allowed values zero and one. The current logical `SysrootModuleEntry.experimental: bool` cannot be directly reinterpreted as the wire struct.

Source: `compiler/kova_std_sysroot.kova:271-286`.

---

## 7.4 `SysrootBundle` ownership

```kova
@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct SysrootNameIndex {
    pub name_hash: u64,
    pub module_index: u32,
    pub reserved: u32,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct SysrootDirectory {
    pub source_digest: u64,
    pub manifest_digest: u64,

    pub manifest_blake3: [32]u8,

    pub modules: IslandSpan[SysrootModuleRow],
    pub dependencies: IslandSpan[u32],
    pub names: IslandSpan[u8],
    pub by_name: IslandSpan[SysrootNameIndex],
}

@unique
pub struct SysrootBundle {
    source: ArtifactLease,

    directory: FrozenArtifact[SysrootDirectory],

    content_digest: ContentDigest,
    configured_identity: Digest256,

    schema: u32,
    module_count: u32,
}

@unique
pub struct SysrootModuleLease {
    bundle_bytes: ArtifactLease,
    directory: FrozenArtifact[SysrootDirectory],

    module_index: u32,
    row: SysrootModuleRow,
}

@unique
pub struct SysrootExportsLease {
    bytes: ArtifactSliceLease,
    module: SysrootModuleLease,
}

@unique
pub struct SysrootCbpirLease {
    bytes: ArtifactSliceLease,
    module: SysrootModuleLease,
}

pub struct SysrootExpectation {
    pub compiler: Digest256,
    pub target_abi: Digest256,
    pub configured_source: Digest256,
    pub expected_bundle: Option[ContentDigest],
    pub require_manifest_blake3: bool,
}
```

### Bundle API

```kova
impl SysrootBundle {
    pub fn open(
        move source: ArtifactLease,
        expected: SysrootExpectation,
        artifact_ledger: MemLedger,
        control_ledger: MemLedger,
        mut scratch: ScopeArena
    ) -> Result[SysrootBundle, ValidationErr]

    pub fn module_count(self) -> u32

    pub fn find_module(
        self,
        name: []u8
    ) -> Result[Option[u32], ValidationErr]

    pub fn module(
        self,
        index: u32
    ) -> Result[SysrootModuleLease, ValidationErr]

    pub fn content_digest(self) -> ContentDigest
}

impl SysrootModuleLease {
    pub fn dependency_count(self) -> u32

    pub fn dependency(
        self,
        index: u32
    ) -> Result[u32, ValidationErr]

    pub fn exports(
        self,
        window_ledger: MemLedger
    ) -> Result[SysrootExportsLease, StoreErr]

    pub fn cbpir(
        self,
        window_ledger: MemLedger
    ) -> Result[SysrootCbpirLease, StoreErr]
}
```

`SysrootBundle` is a unique validated handle.

Its frozen directory holds module metadata and dependency edges. The bundle file remains owned by a retained artifact lease.

A module lease can survive the outer bundle handle because it independently retains the directory and content.

---

## 7.5 Opening and validation algorithm

### Stage A — Physical validation

1. Check the store-level content digest.
2. Require `152 ≤ length ≤ 268435456`.
3. Read the fixed header.
4. Validate magic, version and known flags.
5. Validate monotonic, non-overlapping section ranges.
6. Require eight-byte-aligned section offsets.
7. Validate `module_index_length == module_count × 80`.
8. Validate `dependency_length == dependency_count × 4`.
9. Verify all checked conversions from `u64` to native indexing types.

Use subtraction-based range validation:

```kova
@pure
@no_alloc
@no_suspend
pub fn valid_range(
    offset: u64,
    length: u64,
    total: u64
) -> bool {
    return offset <= total && length <= total - offset
}
```

The existing validator already checks the principal section constraints at `compiler/kova_std_sysroot.kova:264-269,333-341`.

### Stage B — Integrity validation

Preserve both existing v2 checksum calculations.

#### Full-bundle FNV64

The current algorithm:

- Uses initial value `0xcbf29ce484222325`.
- Mixes the total byte length through `qdb_fnv_mix_u64`.
- Processes ranges `[0,24)` and `[32,total)`.
- Processes eight-byte words using XOR and wrapping multiplication.
- Processes remaining bytes individually.
- Normalizes a zero result to one.

Evidence:

- `compiler/kova_std_sysroot.kova:161-187`
- `compiler/kova_query_model.kova:49-61`

A streaming reader must preserve the original word boundaries. Naively switching this calculation to byte-wise FNV would change the wire checksum.

#### Manifest BLAKE3

When the BLAKE3 flag is present, verify:

```text
BLAKE3(bundle[152 .. exports_section_offset])
```

The existing range is established at `compiler/kova_std_sysroot.kova:346-355,859-865`.

This digest covers the manifest tables. The store-level content digest independently covers all bundle bytes.

The proposed trusted distribution policy requires the BLAKE3 flag and an expected bundle identity from the configured installation or build manifest.

### Stage C — Directory validation

For each module:

- Validate the name range within the string table.
- Validate UTF-8 and nonempty names.
- Reject duplicate canonical package names.
- Validate the dependency range.
- Require every dependency target to be smaller than the current module index.
- Validate `experimental ∈ {0,1}`.
- Require nonzero export and CBPIR digests.
- Require eight-byte-aligned payload offsets.
- Require export length of at least 48 bytes.
- Require CBPIR length of at least 64 bytes.
- Validate module payload ranges against their respective containing sections.
- Reject overlapping module payloads unless an explicitly defined future sharing flag permits them.

The existing topological and payload checks occur at `compiler/kova_std_sysroot.kova:369-399`.

### Stage D — Freeze directory

Construct:

```text
module rows
dependency rows
validated module-name bytes
sorted name-hash index
```

Freeze the resulting `SysrootDirectory`.

The name index is ordered by `(hash, canonical name bytes)`. Hash collisions require full byte equality.

At this point:

```text
decoded_export_modules = 0
decoded_export_elements = 0
materialized_cbpir_modules = 0
owned_cbpir_payload_bytes = 0
```

Integrity validation can stream across the entire file. It must not materialize semantic payloads during that scan.

### Workspace registration

Register one immutable sysroot identity containing:

- Store content digest.
- Configured installation/source identity.
- Compiler and target compatibility identities.
- KSYS version.
- Embedded export schema.

Create lightweight module-provider registrations holding module indices.

The registration stage must not mark every semantic package result green before its requested projection has been validated.

---

## 7.6 Lazy export consumption

The current hydration implementation calls `decode_pkg_exports_sidecar_range()` for each module and materializes `PkgExports` (`compiler/kova_std_sysroot.kova:1053-1070`).

The current sidecar decoder constructs export tables eagerly (`compiler/kova_query_cache.kova:408-450`).

Replace these operations with an indexed export reader.

### Embedded KQEX decision

The inspected source uses KQEX version 15 and epoch 33 (`compiler/kova_query_cache.kova:18-32`).

SDD-02 proposes:

```text
KQEX_VERSION = 16
KQEX_EPOCH   = 34
```

Preserve the KSYS1 v2 envelope. Require the embedded export format to be compatible with the new indexed reader.

Incompatible v15 bundles must be rebuilt. Do not introduce an eager compatibility path into the new daemon.

### Indexed export envelope

```kova
@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct ExportSection {
    pub kind: u16,
    pub flags: u16,
    pub element_count: u32,

    pub data_offset: u64,
    pub data_length: u64,

    pub ends_offset: u64,
    pub relocations_offset: u64,
    pub relocation_count: u32,
    pub reserved: u32,
}

@repr(.c)
@derive(BitwiseCopy, AnyBitPattern, NoPadding)
pub struct ExportRelocation {
    pub element_index: u32,
    pub byte_offset: u32,
    pub target_section: u16,
    pub kind: u16,
    pub target_index: u32,
}

@unique
pub struct IndexedExports {
    source: SysrootExportsLease,

    sections: OwnedVec[ExportSection],

    package: StablePkgKey,
    declaration_digest: Digest256,
    ownership_digest: Digest256,
}
```

Each export section has a relative `u32` end-offset table.

For element `i`:

```text
start = 0 if i == 0 else ends[i − 1]
end   = ends[i]
```

Require:

```text
start ≤ end ≤ section.data_length
```

Section-relative offsets are validated against the enclosing module export lease.

Relocations contain section and element identifiers. No address or process-local dense ID enters the encoded payload.

```kova
impl IndexedExports {
    pub fn open(
        move source: SysrootExportsLease,
        meta_ledger: MemLedger
    ) -> Result[IndexedExports, ValidationErr]

    pub fn lookup_name(
        self,
        name: []u8,
        namespace: u16
    ) -> Result[Option[u32], ValidationErr]

    pub fn declaration(
        self,
        index: u32,
        mut generation: InternGeneration
    ) -> Result[ExportDeclRow, ValidationErr]

    pub fn visit_element[R](
        self,
        section: u16,
        index: u32,
        visitor: @no_suspend fn([]u8) -> R
    ) -> Result[R, ValidationErr]
}
```

Opening an indexed export validates the section directory, name index and structural bounds.

Semantic element decoding is demand-driven.

Repeated requests reuse validated immutable element results under the ordinary T2 query cache policy.

---

## 7.7 Lazy CBPIR consumption

The existing loader slices a complete owned CBPIR blob for every module and validates it before installing the package (`compiler/kova_std_sysroot.kova:1071-1083,1109-1111`).

Replace that path with borrowed validation.

```kova
pub struct CbpirDirectoryView {
    pub version: u32,
    pub section_count: u32,
    pub total_bytes: u64,
}

@unique
pub struct ValidatedCbpirLease {
    source: SysrootCbpirLease,
    directory: CbpirDirectoryView,
}

pub fn validate_sysroot_cbpir(
    move source: SysrootCbpirLease,
    expected_target: Digest256
) -> Result[ValidatedCbpirLease, ValidationErr]
```

The CBPIR validator must accept borrowed byte ranges.

Its validation sequence includes:

1. Structural header and version.
2. Checked table offsets.
3. Section sizes.
4. Type and instruction bounds.
5. Required target and ABI compatibility.
6. Module-level digest equality.
7. Cross-reference validation required by the consuming operation.

The module-level current CBPIR digest uses `query_hash_bytes_fnv64` at `compiler/kova_std_sysroot.kova:968` and `compiler/kova_query_model.kova:75-90`.

That digest is byte-wise after length mixing. It differs from the KSYS full-bundle word-mixing checksum.

CBPIR materialization is permitted only for a consumer that explicitly requires a detached representation.

A cache-hit-only backend planning operation must consume summaries without opening CBPIR payloads.

---

# 8. Migration and deletion sequence

The following sequence describes independently reviewable implementation checkpoints. The delivered architecture contains no legacy storage compatibility layer.

## 8.1 Checkpoint plan

| Checkpoint | Scope | Required completion condition |
|---|---|---|
| 01 | Ledger hierarchy, guards, pressure controller | Balanced charges and typed failure paths |
| 02 | `ScopeBlock`, `step_with`, fallible segment and image primitives | Qualified standard-library APIs |
| 03 | Fixed and segmented containers | Zero growth relocation in arena builders |
| 04 | Reclaimable containers | Ledger-accounted vector and map reallocation |
| 05 | Structural intern model | Dense IDs, stable keys, collision checking |
| 06 | Intern generation lifecycle | Bounded two-generation rotation |
| 07 | Island publication | Independent immutable owners and external resource release |
| 08 | Export provider conversion | No in-process serialization detachment or transitive merging |
| 09 | Worker scratch conversion | No worker-backed published results |
| 10 | Physical artifact storage | Atomic bytes, GC pins and bounded mirror |
| 11 | Singleflight and validator integration | Fenced writing and domain-separated authority |
| 12 | Lazy sysroot | Frozen directory and demand-driven element loading |
| 13 | Final legacy deletion | Removed old types, files, imports and FFI routes |
| 14 | Hygiene and stress gates | All acceptance conditions enforced |

Each checkpoint should have a narrow Conventional Commit and include its own targeted verification in the implementation worktree.

A breaking storage migration may require a coordinated integration branch for source-level cutover. No production build may continue selecting the old implementation after the cutover checkpoint.

## 8.2 File-by-file disposition

### `compiler/storage/region.kova`

Delete:

- Duplicate `ScopeArena`.
- `RegionKind` allocator selection.
- Package/pass/request default global-sized arena constants.
- `mgr()` and `arena()` raw manager exposure.
- `into_raw()`.
- Region census implementation tied to the legacy manager.

The existing duplicate arena, raw manager construction and ownership escape occur at lines `76-104,164-171,229-264`.

Replace classification with `MemoryTier` and `ScratchKind`.

Move valid telemetry into ledger and standard arena statistics.

### `compiler/storage/vec.kova`

Delete the stable-handle vector and the entire growing scoped-buffer path.

Migrate each consumer according to observed use.

| Existing usage | Replacement |
|---|---|
| `with_capacity(n)` with provable bound | `ArenaVec.with_capacity` |
| Unknown-size append | `SegmentedBuilder` |
| Random indexed mutable rows | Pre-sized `ArenaVec` or `OwnedVec` |
| Long-lived process table | `OwnedVec` |
| Published read-only rows | `IslandSpan` plus frozen owner |
| Resource objects | `ObjectPool` |

### `compiler/storage/map.kova`

Delete `DomainMap`, `DomainSet`, dense-entry headers and arena-backed bucket resizing.

Replace ordinary sets with `OwnedMap[K,u8]`.

Replace `DomainMap[String,u32]` type and symbol interning with structural indices.

### `compiler/storage/bytes.kova`

Delete all copyable owning byte handles and explicit detached `drop()` conventions.

Replace:

- `slice_owned` for reading with a borrowed lease.
- General accumulation with `ByteBuilder`.
- Reclaimable I/O buffers with `OwnedBytes`.
- Persistent writes with `ArtifactWriter`.

### `compiler/storage/owned.kova`

Delete `OwnedDomainVec` and `OwnedDomainBytes`.

Their existing detached runtime ownership is verified at `compiler/storage/owned.kova:57-95,373-400,544-551`.

The new T2 and T4 containers use ledger-backed `PinnedBuffer`.

### `compiler/storage/storage.kova`

Delete the private duplicated typed-buffer ABI declarations at lines `6-29`.

The compiler must no longer invoke `keel_typed_buf_create`, `keel_typed_buf_reserve` or their owned variants.

The general-purpose runtime collection ABI remains available to unrelated language and standard-library consumers.

### Remaining files under `compiler/storage/`

| File | Destination |
|---|---|
| `artifact.kova` | Consolidate filesystem operations into `artifact/host_io.kova` |
| `manifest.kova` | Workspace/package model using frozen rows and explicit owned collections |
| `command.kova` | Host command adapter using borrowed argument slices |
| `text.kova` | Borrowed text-range utilities |
| `supply_chain_caps.kova` | Package policy model with immutable grants |

These remaining modules currently depend on `DomainVec`, including `manifest.kova:62-90`, `command.kova:5-8`, `text.kova:5-9` and `supply_chain_caps.kova:5-17`.

No legacy `stage1.storage.*` imports remain after migration.

### HIR and query providers

`compiler/kova_hir_pool.kova` is split into:

- L0 identity and canonical key types.
- T1 interning and generation management.
- L3 immutable HIR facts.
- L4 semantic and inference providers.
- Indexed package export publication.

The old string-building identity routines, mutable global semantic flags and `HirInternPool.destroy` ownership graph are deleted.

`compiler/kova_query_dag.kova` deletes all worker arena ownership transfer and sidecar detachment.

`compiler/driver_daemon_query.kova` stops retaining worker arenas for the lifetime of `QueryDb`.

### CAS and sysroot implementations

- `compiler/build_cas.kova` retains domain-specific action input normalization and early-cutoff policy in the build layer. Its independent physical byte-store implementation is deleted.
- `compiler/daemon_flat_cas.kova` is deleted.
- `compiler/dev_cache/cas_singleflight.kova` is replaced by store-owned singleflight coordination.
- `compiler/kova_std_sysroot.kova` is split into producer, wire validator, bundle owner and lazy module readers.

---

# 9. Exact verification and stress-test suite

The following are required acceptance tests. They have not been executed during this read-only design task.

## 9.1 Accounting verification instrumentation

```kova
pub struct MemoryVerificationSnapshot {
    pub process_used: i64,
    pub process_peak: i64,

    pub tier_used: [5]i64,
    pub tier_peak: [5]i64,

    pub active_requests: u64,
    pub active_frames: u64,
    pub active_workers: u64,
    pub draining_workers: u64,

    pub active_snapshot_leases: u64,
    pub active_artifact_leases: u64,
    pub active_gc_tickets: u64,
    pub active_writer_tickets: u64,

    pub active_generation_pins: u64,
    pub live_generations: u32,

    pub frozen_backing_bytes: i64,
    pub mutable_backing_bytes: i64,
    pub intern_segment_bytes: i64,

    pub quota_reserved_bytes: i64,
    pub quota_used_bytes: i64,
    pub idle_scope_pool_bytes: i64,

    pub oversized_grants: u64,
    pub oversized_grant_bytes: i64,

    pub growth_relocation_bytes: u64,
    pub freeze_copy_bytes: u64,

    pub export_detach_encodes: u64,
    pub export_detach_decodes: u64,
    pub export_merge_calls: u64,

    pub sysroot_exports_decoded: u64,
    pub sysroot_cbpir_materialized: u64,
}
```

Standard `MemLedger` exposes `used_bytes`, `peak_bytes`, limits and statistics at `std/mem/ledger.kova:1050-1105`.

Compiler-level `live_bytes` is defined as the ledger's `used_bytes()` for the retiring ownership domain.

Do not equate `ScopeArena.bytes_used()` with physical ledger usage.

---

## 9.2 Ledger balance tests

### MEM-001 — Hierarchy rollback

Construct:

```text
root hard = 1 MiB
child A hard = 768 KiB
child B hard = 768 KiB
```

Operations:

1. Charge A with 640 KiB.
2. Charge B with 512 KiB.
3. Require rejection by the root.
4. Verify A remains at 640 KiB.
5. Verify B returns to zero.
6. Release A.

Required final state:

```text
A.used_bytes() == 0
B.used_bytes() == 0
root.used_bytes() == 0
```

Reference: `std/mem/ledger.kova:399-416`.

### MEM-002 — Guard ownership

Exercise:

- Normal scope exit.
- Early return.
- Result error propagation.
- Builder construction failure.
- Ownership transfer.
- Failed destination transfer.
- Guard shrinking.
- Cancellation before publication.

For every operation:

```text
successful_charge_count == final_uncharge_count
```

### MEM-003 — Request teardown

After every request has established quiescence:

```text
request.control.used_bytes() == 0
request.scratch.used_bytes() == 0

active_request_frames == 0
active_request_artifact_leases == 0
active_request_grants == 0
```

Published T2 artifacts may remain alive under their workspace owner.

### MEM-004 — Workspace teardown

Sequence:

1. Close workspace admission.
2. Cancel and join request children.
3. Release reader leases.
4. Close the workspace publication slot.
5. Release the query cache.
6. Release the workspace's T2 artifacts.
7. Reclaim retired epochs.
8. Release workspace-local intern generation pins.
9. Verify ownership balances.

```text
workspace.control.used_bytes() == 0
workspace.artifacts.used_bytes() == 0
workspace.scratch.used_bytes() == 0
```

### MEM-005 — Process teardown

1. Close global admission.
2. Drain all workspaces and workers.
3. Drop the mirror.
4. Drain store writers and readers.
5. Release generation owners.
6. Drop idle arenas and pools.
7. Flush quota slack.
8. Call `ChunkPool.drain_all()`.
9. Clear reclaim hooks.
10. Release pressure storage and cleanup reserve.
11. Destroy all child ledger controls.

Acquire final ledger statistics while the process owner remains alive.

```text
T0.used_bytes() == 0
T1.used_bytes() == 0
T2.used_bytes() == 0
T3.used_bytes() == 0
T4.used_bytes() == 0

process.used_bytes() == 0

active_gc_tickets == 0
active_writer_tickets == 0
active_generation_pins == 0
```

The idle chunk pool must be drained before asserting root zero because the standard implementation transfers idle charges to the root (`std/mem/chunk_pool.kova:103-110`).

---

## 9.3 Container verification

| Test ID | Workload | Required assertion |
|---|---|---|
| MEM-010 | `ArenaVec[u32]`, capacity 1,024, push 1,025 | Final push returns `CapacityExceeded`, backing unchanged |
| MEM-011 | Empty fixed slice | Zero payload allocation |
| MEM-012 | Append one million `u32` values | Zero accumulated-prefix relocation |
| MEM-013 | Freeze one million `u32` values | Exactly 4,000,000 payload copy bytes |
| MEM-014 | Chunk boundary lengths | Correct ordering at `C−1`, `C`, `C+1`, `2C+1` |
| MEM-015 | Failure during chunk admission | Existing initialized rows remain valid, failed builder unpublished |
| MEM-016 | Arena reset | All previous block handles return `StaleHandle` |
| MEM-017 | Owned vector repeated growth | Old capacity uncharged after each completed growth |
| MEM-018 | Owned map rehash failure | Previous entries and table invariants preserved |
| MEM-019 | Forced hash collision | Every distinct structural key remains independently retrievable |

The million-row test must record:

```text
growth_relocation_bytes == 0
freeze_copy_bytes == 4000000
published_row_count == 1000000
```

The test additionally checks every resulting value, including chunk transitions.

---

## 9.4 Interning verification

### MEM-020 — Structural equivalence

Generate identical nested types through different provider invocation orders.

Require:

```text
intern_type(A) == intern_type(A)
stable_type_key(A_generation_1) ==
stable_type_key(A_generation_2)
```

Include:

- Pointer mutability.
- Mutable and immutable slices.
- Reference modes.
- Array length constants.
- Function kinds and argument modes.
- Ordered tuples.
- Generic constants.
- Trait projections.
- Nominals with identical names in different packages.
- Distinct closures with equivalent signatures.

### MEM-021 — Collision injection

Use a test-only local hash function returning zero.

Intern at least 10,000 distinct symbols and types.

Require exact structural equality checking, correct collision-chain lookup and stable digest independence.

### MEM-022 — Body independence

Mutate only a function's implementation body.

Require:

```text
StablePkgKey unchanged
StableDefKey unchanged
InstanceKey unchanged
BodyDigest changed
```

For any changed inferred effect, ownership, borrow or code-generation projection, require the corresponding independent digest to change.

### MEM-023 — Generation rotation

Run 100,000 unique symbol insertions with a reduced configurable T1 budget.

Hold a reader pin during rotation.

Require:

```text
live_generation_count <= 2
old generation readable while pinned
new generation independently writable
old generation bytes == 0 after final release
```

Artificially retain a second reader to force blocked rotation. Ensure the compiler reports bounded backpressure without creating a third generation.

### MEM-024 — Evidence isolation

Attempt to promote:

- An inference variable.
- A request-local proof binding.
- A raw worker reference.
- A local manager authority.
- An unresolved type variable.

Every attempt must fail validation.

---

## 9.5 Island publication verification

### MEM-030 — Independent backing

Create a small image and verify:

```text
T2 charge == native planned chunk backing
T0 charge == planned island control backing
```

Retain it 100 times.

Require constant backing usage across all retains.

Release 99 references, then verify the remaining reader can still access every row.

Release the final reference and require both backing charges to return to baseline.

### MEM-031 — External resource destruction

Attach an instrumented external owner with:

- One file handle.
- One artifact lease.
- One generation pin.
- One accounting guard.

Publish and retain through several query results and workspace leases.

Require:

```text
file_close_count == 1
artifact_ticket_release_count == 1
generation_pin_final_release_count == 1
backing_uncharge_count == 1
```

### MEM-032 — Root destructor prohibition

Compile-fail fixtures attempt to publish roots containing:

```text
OwnedVec[u8]
SharedHandle[T]
ScopeRef[T]
ArtifactLease
HostFile
String with external ownership
```

The publication type gate must reject every fixture.

### MEM-033 — Range validation

Fuzz:

- Offset arithmetic overflow.
- Count multiplication overflow.
- Truncated typed ranges.
- Misalignment.
- Invalid cross-table indices.
- Invalid source generation.
- Uninitialized suffixes.
- Foreign artifact references.

Failure must result in no visible publication and no outstanding private charges.

### MEM-034 — Snapshot backpressure

Construct a slot with a 192-byte demonstration budget and three 64-byte candidates.

1. Publish A.
2. Acquire reader A.
3. Publish B.
4. Acquire reader B.
5. Attempt C.

Require `BudgetBackpressure`, even though the three nominal sizes sum to the budget, because both the current and retired generations are leased.

Release reader A.

Retry with a fresh retained candidate C.

Require success without use-after-move, duplicate release or loss of reader B's view.

Also test rejection due solely to byte-budget exhaustion.

---

## 9.6 Nested scratch and oversized functions

### MEM-040 — Caller-frame preservation

Create a sentinel array in the parent frame.

Enter a child frame and allocate enough data to cause multiple physical chunk allocations.

After child completion, require:

```text
parent.frame_id unchanged
parent arena generation unchanged
parent cursor unchanged
parent sentinel contents unchanged
child handles stale
stack depth restored
```

Repeat at all depths up to the configured limit.

### MEM-041 — Oversized-function release

Run a function requiring a 24 MiB temporary grant.

Exercise:

- Successful publication.
- Type-check failure.
- Cancellation during scratch use.
- Cancellation after freeze.
- Downstream validation failure.
- Forced allocator rejection.

After every run:

```text
active_oversized_grants == 0
oversized_grant_bytes == 0
grant_ledger.used_bytes() == 0
scheduler_commitment_delta == 0
```

The next ordinary function must execute with its original lane budget.

### MEM-042 — Generation handle reuse

1. Insert a work cell.
2. Remove it.
3. Allocate another cell in the same slot.
4. Validate the stale handle.
5. Exercise generation exhaustion.
6. Destroy and recreate the pool.

Require rejection of the stale generation and old pool incarnation.

Do not recycle a slot whose generation has reached zero.

### MEM-043 — Scrubbing

Fill a bounded arena with a recognizable pattern.

Invoke `reset_scrubbed()`.

Before the next invocation consumes the buffer, verify that all bytes from the previously initialized prefix have been scrubbed.

Also verify generation advancement and zero current usage.

---

## 9.7 Artifact storage verification

| Test ID | Scenario | Acceptance condition |
|---|---|---|
| MEM-050 | Concurrent writers requesting one action | Exactly one successful producer publication |
| MEM-051 | 64 followers, one cancellation | Other followers continue |
| MEM-052 | Leader exits during staging | Fresh leader takes over after OS lock release |
| MEM-053 | Stale writer attempts commit | `StaleWriter` |
| MEM-054 | Nested writer acquisition | `NestedWriter` |
| MEM-055 | Crash before blob sync | No visible action |
| MEM-056 | Crash after blob sync and before action publication | Only an unreachable blob may remain |
| MEM-057 | Crash during action replacement | Complete old or complete new record |
| MEM-058 | Damaged blob | Quarantine and cache miss |
| MEM-059 | Concurrent repair and invalidation | Newer publication preserved |
| MEM-060 | GC racing active reader | Pinned content remains readable |
| MEM-061 | Mirror hit | Zero copied payload bytes |
| MEM-062 | Mirror eviction with active reader | Reader survives, backing charge persists |
| MEM-063 | Forged provenance with valid byte digest | Semantic authority rejected |
| MEM-064 | Corrupt exact hit with valid early candidate | Independent validated early candidate usable |

Run the crash-injection suite at every durable-publication transition.

Each scenario must verify the store's pin, staging and flight counters after recovery.

---

## 9.8 Sysroot verification

### MEM-070 — Lazy startup

Open a representative full standard-library bundle.

Require:

```text
module_directory_count == header.module_count
dependency_count == header.dep_edge_count

decoded_export_modules == 0
decoded_export_elements == 0
materialized_cbpir_modules == 0
owned_cbpir_payload_bytes == 0
```

Open one module's export directory.

Require no CBPIR materialization.

Resolve one declaration.

Require only the demanded semantic elements and their explicitly referenced dependencies to be decoded.

### MEM-071 — KSYS1 v2 differential format

Verify the new reader against bundles emitted by the existing v2 layout for envelope validation.

Include:

- Header size 152.
- Module size 80.
- Experimental flag at offset 72.
- Little-endian numeric fields.
- Exact manifest FNV64 word processing.
- Exact manifest BLAKE3 range.
- Full-bundle content digest.

Embedded legacy KQEX compatibility must be rejected at the export schema boundary, with a deterministic rebuild outcome.

### MEM-072 — Malformed bundle suite

Mutate independently:

- Magic and version.
- Unknown flags.
- Header size.
- Section alignment.
- Section overlap.
- Count multiplication.
- Maximum offsets.
- Name bounds and UTF-8.
- Duplicate module names.
- Forward and self dependency edges.
- Experimental flag.
- Export and CBPIR ranges.
- Manifest FNV64 and BLAKE3 fields.
- Embedded export schema.
- CBPIR target compatibility.

Reject every invalid bundle or affected module before exposing semantic results.

### MEM-073 — Lease independence

1. Open a sysroot.
2. Acquire a module lease.
3. Acquire an export or CBPIR slice.
4. Release the original bundle handle.
5. Verify the slice remains readable.
6. Attempt GC.
7. Release the final slice.
8. Verify the pin and window charges return to baseline.

---

# 10. Long-running daemon stress gates

## 10.1 MEM-080 — 1,000-edit steady-state RSS

The mandatory target comes from `docs/architecture/compiler-v2-query-mem-blueprint.md:108`.

### Workload

- Eight workers.
- Reference 500-package B10 workspace.
- Production-equivalent daemon configuration.
- Fixed compiler binary and target.
- Warm the workspace and persistent caches.
- Perform 50 preliminary alternating edits.
- Establish a post-warmup baseline.
- Perform 1,000 alternating implementation edits.

Include a companion high-churn variant that introduces unique identifiers, generic instantiations and local types to exercise generation reclamation.

### Sampling

At each completed edit:

1. Wait for the edit's request to finish.
2. Establish request quiescence.
3. Record process-tree RSS and ledger snapshots.
4. Record active generation and lease counts.
5. Record actual provider execution counters.

Use consistent process-tree accounting across all samples. Sample native children consistently and report daemon-only RSS separately.

Do not trigger artificial full GC exclusively for measurement.

### Acceptance

```text
baseline = median(RSS of first 50 measured edits)

terminal = median(RSS of last 50 measured edits)

terminal − baseline ≤ 33,554,432 bytes
```

Additional gates:

```text
maximum_live_generations ≤ 2
root_ledger_peak ≤ 536870912
T1_peak ≤ 100663296
T2_peak ≤ 234881024
T3_peak ≤ 100663296
T4_peak ≤ 50331648

active_completed_request_frames == 0
active_completed_request_leases == 0
```

Record independent peak RSS values against the blueprint's 500-package daemon targets:

- Cold build peak process-tree RSS ≤ 1,024 MiB.
- Leaf edit peak process-tree RSS ≤ 512 MiB.

A stable median cannot excuse an unbounded peak or leaked ownership counter.

---

## 10.2 MEM-081 — 10,000 cancelled queries

Execute 1,000 cancellations at each of ten deterministic injection points.

| Point | Cancellation location |
|---:|---|
| 1 | Before worker dispatch |
| 2 | Immediately after snapshot acquisition |
| 3 | Immediately after frame creation |
| 4 | During segmented builder growth |
| 5 | After oversized-function grant admission |
| 6 | During island construction |
| 7 | After freeze and before query commit |
| 8 | During CAS follower waiting |
| 9 | During CAS leader staging |
| 10 | During external-operation draining |

Total cancellations equal 10,000.

For each cancellation:

```text
request child count eventually == 0
request frame count eventually == 0
request snapshot leases eventually == 0
request artifact leases eventually == 0
request GC tickets eventually == 0
request writer tickets eventually == 0
request oversized grants eventually == 0

request.control.used_bytes() == 0
request.scratch.used_bytes() == 0
```

The suite includes both cooperative and delayed external completion.

While a delayed operation remains active, its memory and worker must remain owned by the draining supervisor.

After final quiescence:

```text
leaked_frames == 0
leaked_leases == 0
leaked_gc_pins == 0
leaked_writers == 0
leaked_grants == 0
stale_publications == 0
premature_worker_reuses == 0
```

---

## 10.3 MEM-082 — Reclamation and allocation-failure stress

Inject allocation rejection at every fallible construction stage:

- Ledger child creation.
- Structural index growth.
- New intern segment.
- Island backing acquisition.
- Native image creation.
- External owner allocation.
- Snapshot box allocation.
- Mirror insertion.
- GC pin acquisition.
- Staging creation.
- Directory freeze.

Test all failure positions through deterministic fault counters.

Require the following property:

```text
failure =
    prior valid state preserved
    + no published partial result
    + no net outstanding private ownership
```

---

# 11. `check_compiler_mem_hygiene.py` v2

## 11.1 Existing checker

The current checker has file-specific allowlists and legacy ratchets for arena construction, detached domain ownership and host closure.

Evidence:

- `scripts/check_compiler_mem_hygiene.py:31-70`
- `scripts/check_compiler_mem_hygiene.py:242-304`
- `scripts/check_compiler_mem_hygiene.py:307-370`

`check_arch_ratchet.py` separately tracks `stage1.storage` imports and manual destruction patterns at `scripts/check_arch_ratchet.py:202-226`.

Version 2 removes the storage compatibility allowlists.

## 11.2 Mandatory zero-baseline rules

| Rule | Forbidden pattern or condition |
|---|---|
| CM001 | Imports of `stage1.storage.region`, `.vec`, `.map`, `.bytes`, `.owned` |
| CM002 | Declaration or use of `DomainVec`, `DomainMap`, `DomainSet`, `DomainBytes` |
| CM003 | Declaration or use of `OwnedDomainVec`, `OwnedDomainBytes` |
| CM004 | Compiler-defined `ScopeArena` |
| CM005 | Compiler calls to `ArenaMgr.unbounded`, `ArenaMgr.try_unbounded` |
| CM006 | Compiler calls to `keel_typed_buf_create`, `keel_typed_buf_reserve`, related legacy typed-buffer FFI |
| CM007 | `HirInternPool` and string-keyed structural interning |
| CM008 | Export encode/decode detachment inside a query publication path |
| CM009 | `PkgExports.merge_from` |
| CM010 | Publication of a scratch or worker-memory handle |
| CM011 | Direct mutable or frozen island construction outside the publication implementation |
| CM012 | Independent `FrozenIsland.retain()` escaping the paired owner |
| CM013 | Island root containing an owning or externally destructible field |
| CM014 | Explicit use of the default Adaptive scratch constructor in compiler providers |
| CM015 | Resizable collection construction inside an ambient bump-allocation scope |
| CM016 | Uncharged `BudgetArenaMgr` or `BoundedArena` construction |
| CM017 | Raw transfer of `LedgerQuota` charge without an owning receiver |
| CM018 | Use of dense process-local IDs in persistent serializers |
| CM019 | CAS byte retrieval directly constructing semantic trust or verified manager authority |
| CM020 | Eager full sysroot export decode or CBPIR owned copying during bundle opening |
| CM021 | Ignored `FrozenVersionSlot.publish` result |
| CM022 | Worker reuse before explicit quiescence |
| CM023 | Direct host file-handle destruction outside the approved host ownership module |
| CM024 | Exposed compiler-owned raw allocator control addresses outside storage and host primitives |

Target:

```text
violations[CM001..CM024] == 0
```

## 11.3 Checker implementation strategy

The Python checker remains a deterministic source-scanning entry point.

Use three validation layers.

### Layer A — Token and import checks

Reuse comment/string stripping and line mapping from the existing checker.

Enforce:

- Removed type names.
- Removed module imports.
- Forbidden allocator and FFI names.
- Forbidden storage implementation files.
- Disallowed constructors.

Handle aliases, multiline imports, whitespace and nested generic brackets.

### Layer B — Structural checks

Parse balanced function, struct, implementation and `with (mem: ...)` blocks.

Enforce:

- Forbidden container creation inside bump scopes.
- Storage API ownership boundaries.
- Correct publication-site usage.
- Absence of direct sidecar detach operations.
- Absence of known scratch descriptors inside published data declarations.
- Absence of raw evidence fields in persistent or interned records.

### Layer C — Typed ownership checks

Integrate compiler-generated symbol and ownership information for properties that source regexes cannot prove:

- Transitive `Drop` requirements.
- Aliased scratch-handle escape.
- Imported type aliases.
- Effect and suspension boundaries.
- Publication root type eligibility.
- Persistent serializer identity provenance.
- Correct typed distinction between semantic data and live authority.

The static script may consume a compiler-generated ownership manifest in the typed CI lane. It must fail explicitly if that lane requires typed evidence and the manifest is unavailable.

A source-only pass must never be represented as proof of the dynamic lifetime guarantees.

## 11.4 Allowlist policy

Only narrowly scoped primitive implementation modules may contain low-level allocation operations.

| Capability | Approved implementation boundary |
|---|---|
| Packed island native operations | `std/mem/mem.kova` and native island runtime |
| Scope block addresses | `std/mem/scope_arena.kova` |
| Segment manager construction | `compiler/intern/segments.kova` |
| Bounded arena lifecycle | `compiler/storage/scratch.kova` |
| Shared artifact ownership | `compiler/storage/frozen_artifact.kova` |
| Files, mappings and OS locks | `compiler/artifact/host_io.kova` |
| Ledger hook signal addresses | `compiler/storage/pressure.kova` |

There is no repository-wide allocator exemption for compiler code.

Every rule has at least one positive fixture and one negative fixture. Include multiline syntax, renamed imports and generic nested declarations in checker regression tests.

---

# 12. Required observability and release gates

## 12.1 Production counters

Record real execution and ownership activity.

```text
mem.root.used_bytes
mem.root.peak_bytes

mem.tier.used_bytes[tier]
mem.tier.peak_bytes[tier]
mem.tier.pressure[tier]

mem.ledger.hard_rejects
mem.ledger.reclaim_calls
mem.ledger.reclaimed_bytes

mem.scope.current_frames
mem.scope.peak_depth
mem.scope.idle_chunk_bytes

mem.builder.appended_bytes
mem.builder.growth_relocation_bytes
mem.builder.freeze_copy_bytes

intern.symbol_count
intern.type_count
intern.constant_count
intern.layout_count
intern.segment_bytes
intern.index_bytes
intern.collision_comparisons
intern.generation_count
intern.rotation_count

artifact.mutable_backing_bytes
artifact.frozen_backing_bytes
artifact.external_owner_count

snapshot.current_bytes
snapshot.retired_bytes
snapshot.active_readers
snapshot.backpressure_count
snapshot.superseded_count

store.live_leases
store.gc_pins
store.active_writers
store.staging_bytes
store.quarantines
store.mirror_bytes

sysroot.directory_bytes
sysroot.decoded_modules
sysroot.decoded_elements
sysroot.materialized_cbpir_bytes
```

Use low-cardinality tier, operation and artifact-kind dimensions.

Do not emit individual symbol names, file paths or query keys as metric labels.

## 12.2 Mandatory mechanism gates

| Mechanism | Required result |
|---|---:|
| Legacy compiler-defined `ScopeArena` declarations | 0 |
| Legacy `DomainVec` / `DomainMap` usages | 0 |
| Arena builder growth relocation | 0 bytes |
| String-keyed type interning | 0 |
| Published worker-backed objects | 0 |
| In-process export detachment encodes | 0 |
| In-process export detachment decodes | 0 |
| Transitive export merge calls | 0 |
| Uncharged island backing | 0 bytes |
| Uncharged epoch transitive payloads | 0 bytes |
| Eager sysroot semantic element decodes | 0 |
| Eager sysroot CBPIR materialization | 0 bytes |
| Artifact mirror payload copies per hit | 0 |
| Leaked leases after 10,000 cancellations | 0 |
| Leaked scratch frames after 10,000 cancellations | 0 |
| Steady-state growth after 1,000 edits | ≤32 MiB |
| Maximum overlapping intern generations | 2 |
| Retiring ownership domain `live_bytes` | 0 |

## 12.3 Bootstrap qualification

Part 2 identifies `MemLedger`, `LedgerQuota`, `ScopeArena.step`, islands, frozen slots and generation-safe pools as features requiring explicit bootstrap qualification (`docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md:24-35`).

The implementation must therefore qualify:

1. `@unique` generic container ownership.
2. `impl Drop` ordering for nested owners.
3. Explicit-ledger charged constructors.
4. `BitwiseCopy`, `AnyBitPattern` and `NoPadding` layouts.
5. Generic packed island construction and freeze.
6. `VersionSlotValue` for resource-bearing snapshot owners.
7. Non-escaping typed callbacks.
8. Scope reset under error and trap unwinding.
9. Native and portable seed compatibility.
10. Stage-2/Stage-3 fixed-point verification.

The breaking migration permits removing legacy compiler storage. It does not waive bootstrap correctness.

---

# 13. Final implementation contract

The completed compiler must satisfy this ownership model:

```text
CompilerHost
│
├── T0  Control and publication machinery
│       FrozenVersionSlot
│       Request ownership
│       Scheduler and GC coordination
│
├── T1  Structural InternPool
│       Immutable 1–4 MiB row and byte segments
│       Reclaimable structural hash indices
│       Bounded generation rotation
│
├── T2  Published immutable values
│       MutIsland → FrozenIsland
│       External RAII ownership
│       PkgExportIndex
│       Immutable ArtifactStore bytes
│       Lazy KSYS1 directory
│
├── T3  Execution scratch
│       Separate nested ScopeArena frames
│       Explicit FirstChunkOnly
│       Bounded and oversized grants
│
└── T4  Worker-local reusable state
        ObjectPool + generation handles
        Owned typed buffers
        LedgerQuota
```

The decisive ownership transition is:

```text
compute in T3
    → construct final representation in T2
    → validate ownership and structure
    → freeze
    → publish
    → reclaim T3 immediately
```

The decisive storage transition is:

```text
canonical action identity
    → immutable content digest
    → GC-pinned byte lease
    → domain-specific validation
    → independently owned semantic result
```

These two transitions eliminate the current dependence between worker lifetime, mutable collection growth, query-result lifetime and cache serialization.

**Verification status:** This specification is based on the pinned source and the two architecture blueprints. The proposed `ScopeBlock`, `step_with`, fallible segment constructor, packed-image API, native backing planner and ledger-aware epoch extension require implementation. The memory thresholds beyond the blueprint's soft/hard budgets, KQEX v16/epoch 34, mirror limits and bounded retry timings are explicit SDD-02 design decisions. Their compilation, bootstrap behavior and performance remain to be verified in an implementation worktree.