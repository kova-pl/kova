# Formal Witness: Manager Permissions & Resource Lifecycle (`KOV-1875`)

## 1. Scope & Artifacts

This specification delivers executable, SMT-verified Kova formal witnesses on top of
RFC-0023 Phase 1 (`kova verify`, `#930`) covering the exact two Manager families exercised by
the RFC 0010/0011 black-box conformance suite (`#942`, `KOV-1824`):

| Artifact | Purpose |
| :--- | :--- |
| [v2_manager_lifecycle_witness.kova](../../tests/verify/v2_manager_lifecycle_witness.kova) | **Positive witness spec** (24 Mode A Z3-proved functions + executable `main()` runtime witness & `@ghost` layout-erasure check). |
| [v2_manager_lifecycle_disproved.kova](../../tests/verify/v2_manager_lifecycle_disproved.kova) | **Negative counterexample corpus** (16 safety violations that Z3 must disprove with `exit 10` and concrete models — never vacuously satisfied). |
| [test_kova_manager_lifecycle_witness.py](../../tests/cli/test_kova_manager_lifecycle_witness.py) | CTest suite (`kova_manager_lifecycle_witness`) enforcing Mode A Z3 verification, `--sanitize=mem` runtime execution, and all 16 negative counterexamples. |

### Boundaries
- **Verified on `main` (`#930` only):** Zero dependency on `#938` (incubation PCO) and zero default external certificate consumption.
- **Pure Mode A:** All 24 positive witness functions carry `0` `@trusted_premise` annotations and `0` `builtin.assume` calls.
- **Incubation Scope Boundary (`KOV-1825`):** Automatic verification of **arbitrary user-defined custom `unsafe` Managers** remains explicitly scoped to incubation `KOV-1825`. This witness covers the canonical pooled-slot and plain-handle Manager protocols.

---

## 2. Covered Operations & Manager Families

Both manager families are modeled with runtime state + erased `@ghost` state (`GhostSet`, `GhostMap`, `PointsToBytes`, `UniquePerm`, `ArenaToken`, `InArena` from `std.contracts.axioms`):

| Operation | Pooled Generational Slot (`PoolManager` + `PoolHandle`) | Plain / Unique Handle (`OwnedManager` + `OwnedHandle`) | Production Stdlib Counterparts (`#942` / `KOV-1824`) |
| :--- | :--- | :--- | :--- |
| **Acquire** | `pool_acquire` (`live_count + 1`, `slot_alive`, `slot_gen`, `slot_leases = 1`, `axiom_ptr_read_valid`) | `owned_acquire` (`UniquePerm`, `PointsToBytes`, `InArena`, `handle_rc = 1`, `axiom_alloc_bytes_valid`) | `PoolMgr.alloc_slot`, `ObjectPool.try_insert`, `ArenaMgr`, `ScopeArena`, `Unique` |
| **Access / Write** | `pool_read_addr`, `pool_write_unique` (gated on `axiom_rc_is_unique`) | `owned_read_addr`, `owned_write_unique` (gated on `axiom_arena_valid` + `axiom_rc_is_unique`) | `ObjectPool.with_ref`/`with_mut`, `ArenaRef`, `ScopeRef` |
| **Transfer / Handoff** | `pool_transfer` (detaches source slot, bumps source gen, revokes sender, `axiom_send_transfer_valid`) + `pool_to_owned_transfer` | `owned_transfer` (revokes sender `UniquePerm` + `axiom_free_bytes`, binds receiver into `dst`, `axiom_send_transfer_valid`) + `owned_to_pool_transfer` | Cross-manager ownership transfer (`NormalOwnershipMgr <-> PooledGenMgr`) |
| **Release / Deallocate** | `pool_release` (`rc == 1`, removes `slot_alive`, `slot_leases = 0`, bumps `slot_gen = gen + 1`) | `owned_release` (`rc == 1`, revokes `UniquePerm` + `PointsToBytes`, bumps `handle_epoch = epoch + 1`) | `ObjectPool.try_remove`/`delete`, `PoolMgr.free_slot`, `Drop` |
| **Slot Reuse / ABA** | `pool_reuse` (requires `next_gen >= slot_gen > old_gen`, rejecting stale tokens) | `owned_reset_epoch` + `owned_reuse` (bumps `ArenaToken.epoch`, rejecting prior-epoch tokens) | `ObjectPool` generation bump, `ScopeArena.reset()` incarnation bump |
| **Shared CoW & Leases** | `pool_cow_clone`, `pool_cow_write` (in-place iff `rc == 1`; detach to fresh slot preserving original `slot_val` if `rc > 1`), `pool_cow_release` (reclaim iff last lease `rc == 1`) | `owned_cow_clone`, `owned_cow_write` (in-place iff `rc == 1`; detach to disjoint `PointsToBytes` preserving original `handle_val` if `rc > 1`), `owned_cow_release` (reclaim iff last lease `rc == 1`) | `SharedHandle`/`WeakHandle`, `SharedBuffer.retain`/`try_thaw`/`into_unique_block_or_clone`, `FrozenVersionSlot`/`FrozenLease`, `EpochDomain`/`EpochLease` |

---

## 3. Negative Counterexample Matrix (Non-Vacuity Enforcement)

Every negative case in `v2_manager_lifecycle_disproved.kova` has satisfiable preconditions and MUST fail `kova verify --json` with exit code `10`, `status == "failed"`, `goals_unknown == 0`, and a concrete Z3 counterexample:

| Category | Test Functions | Disproved Safety Property |
| :--- | :--- | :--- |
| **Double-Free** | `neg_pool_double_free_direct`, `neg_pool_double_free_copied_handle`, `neg_owned_double_free` | Releasing an already-freed handle or a `BitwiseCopy` duplicate of a freed `PoolHandle`. |
| **Stale Gen / ABA** | `neg_pool_aba_stale_read_after_reuse`, `neg_pool_aba_stale_release_after_reuse`, `neg_pool_reuse_without_gen_bump`, `neg_owned_aba_stale_epoch_after_reset` | Reading or freeing a reused slot/handle with a pre-release generation/epoch token, or omitting the generation increment on release/reuse. |
| **Expired Permission / Revoked Lease** | `neg_pool_use_after_transfer`, `neg_owned_use_after_transfer`, `neg_owned_use_after_arena_destroy`, `neg_pool_reclaim_while_lease_active`, `neg_owned_reclaim_while_lease_active` | Sender accessing handle after ownership handoff, reading after `axiom_arena_destroy`, or reclaiming storage while `rc > 1` (violating last-lease-before-reclaim). |
| **Un-detached Shared CoW Write** | `neg_pool_cow_write_without_detach`, `neg_pool_cow_inplace_breaks_isolation`, `neg_owned_cow_write_without_detach`, `neg_owned_cow_inplace_breaks_isolation` | Mutating a shared (`rc == 2`) slot/handle without checking `axiom_rc_is_unique` / detaching, clobbering the value observed by other holders. |

---

## 4. Assumption Gap Table (Formal Witness vs. Production Runtime)

This table explicitly separates what is **statically proved by SMT** in `KOV-1875` from what remains an **axiom / runtime trust boundary** enforced by the compiler, allocator, runtime C/Kova code, and `--sanitize=mem` conformance tests:

| Dimension | Statically Proved by SMT (Z3, Mode A) | Production Runtime / Allocator / FFI Axiom (Not SMT-Proved Here) | Current Runtime / Compiler Enforcement |
| :--- | :--- | :--- | :--- |
| **Ownership & Double-Free** | Single-owner exclusivity (`UniquePerm`, `slot_alive`/`live_handles` set membership, `rc == 0` after reclaim, sender invalidation on transfer). | Compiler drop-glue emission, partial-move drop-flag lowering (`$df_field`), and C unwind/trap cleanup (`keel_cleanup_register_owned`, `errdefer`) invoke `Drop` at most once and in exact order. | Borrow checker, PIR drop-flag tests, `#942` `KOV-1824` `DropTracker` (`double_drops == 0`) under `--sanitize=mem`. |
| **Generational ABA & Wrap** | Monotonic generation/epoch increment (`gen + 1 > gen` under bounded `< 1_000_000`) rejects stale read and stale release tokens across reuse. | Production `ObjectPool[T]` uses 32-bit `u32` generations (`POOL_GEN_MAX = 2^32 - 1`) and permanently retires slots on wrap (never reissuing gen `0`) rather than unbounded mathematical increments. | `std/mem/object_pool.kova` (`POOL_GEN_MAX` retirement + `retired_slots()`), `#942` ABA tests. |
| **Backing Storage & Pointer Provenance** | Contiguous slab bounds (`slab_base + slot * 8` within `PointsToBytes`), alignment (`align == 8`), and disjointness (`axiom_disjoint_unique`) on CoW detachment. | Raw allocator (`malloc`/`free`, `__alloc_state`, `__try_alloc_ledger_sized`, `PoolMgr` intrusive freelist) actually returns fresh, non-overlapping, properly aligned OS/heap memory and honors raw `ptr_load`/`ptr_store` provenance. | Runtime allocator + `MemLedger` + `--sanitize=mem` + ASan/UBSan runtime suites. |
| **Shared CoW & Refcount Atomicity** | Logical refcount accounting (`rc == 1` unique upgrade via `axiom_rc_is_unique`, `rc > 1` detach isolation preserving other holders' `slot_val`/`handle_val`, last-lease-before-reclaim). | Cross-thread/cross-coroutine atomic memory ordering (`Acquire`/`Release`/`AcqRel`/`SeqCst` in `SharedHandle`, `SharedBuffer`, `FrozenVersionSlot`, `EpochDomain`) and cooperative mutex (`CoMutex`) progress/fairness. | `std/mem/shared_handle.kova`, `std/mem/blocks.kova`, `std/mem/frozen_version_slot.kova`, `std/mem/epoch_domain.kova`, `kova_rt_mem_modal_mt_stress`, `#942`. |
| **Cancellation & Unwind** | Functional state-machine transitions preserve invariants on every verified path; no partial/leaked state escapes a transition. | Asynchronous `TaskScope.cancel()` / `isolate` trap unwinding drops active handles/leases along arbitrary suspension points without leaking `PoolMgr` slots. | `#942` (`KOV-1824`) 4-mode x 4-outcome cancellation/trap matrix (`live_slots() == 0`). |
| **Ghost-to-Runtime Correspondence** | `@ghost` fields and blocks erase with zero bytes (`size_of`/`align_of` parity) and zero info-flow into runtime control (`E0988`); `current_rc` parameter links runtime branch to ghost `slot_leases`/`handle_rc`. | Production `std/mem/*` implementations are not yet directly annotated with `@ghost` state or mechanically refined against this witness model. | Side-by-side black-box conformance (`#942`) + future refinement / custom `unsafe` Manager proof work (`KOV-1825`). |
| **Arbitrary Custom `unsafe` Managers** | Out of scope for `KOV-1875`. | Automatic proof obligation synthesis and soundness checking for arbitrary user-defined `unsafe` Manager implementations. | Explicitly tracked in incubation **`KOV-1825`**. |

---

## 5. Verification Commands

```sh
# 1. Run the dedicated KOV-1875 witness suite (Z3 positive + runtime --sanitize=mem + 16 negative counterexamples)
KOVA_BIN=<build>/kova python3 -B -m unittest -v tests/cli/test_kova_manager_lifecycle_witness.py

# 2. Run via CTest
ctest --test-dir <build> --output-on-failure -R '^kova_manager_lifecycle_witness$'
```

---

## 6. MGR-S3 production lifecycle witnesses

[The S3 gate](../../tests/wave053/mgr_s3/test_production.py) requires Z3
to prove 26 production functions and 30 transitions in
[the manager models](../../std/contracts/manager_models.kova). Each must
emit a satisfiable premise check and a proved postcondition. The suite
mutates each function separately. It also checks debt conservation for
symbolic single-ticket histories and rejects publication after close and
duplicate permit publication.

Pool release establishes the stale-generation invariant. Reissue preserves
it and saturation makes zero absorbing. Scope exit closes admission and
decreases the pair of pending reservations and active children in
lexicographic order. Each step requires a live identity from the scheduler.
At zero, the barrier checks empty owner sets and proves that claimed
completions plus unclaimed drops equal the original spawned count.
This proves preservation for arbitrary counts, subject to native scheduling
and delivery of the corresponding identities.

A second gate checks 14 exit proofs generated by
[exit_proofs.py](../../tests/wave053/mgr_s3/exit_proofs.py). It reads the
production bodies, projects selected branches and cleanup callbacks into
Kova, and tracks their effects with counters local to one exit. For example,
after a successful scope creation, both a returning body and an unwinding
body owe exactly one native drain before stack unpin and guard release.
Only the returning path hands off the local scope. Deleting
`drain_and_destroy_scope(guard)` leaves the returning path with no drain.

The 38 exit mutations each delete one operation from the production text
before the same projection runs. Every proof mutant must retain satisfiable
premises and produce a concrete postcondition counterexample. Compilation
errors, unknown results and timeouts fail the gate. Seven additional runtime
mutations require a specific witness failure.

### What the evidence covers

| Family | Direct production proofs | Source-derived exit obligations |
| --- | --- | --- |
| TaskScope | Cleanup ownership handoff and the unclaimed closure predicate | Free the guard on creation failure. Protect the pinned body, drain on handoff or unwind, then unpin and free. |
| ObjectPool | Occupancy, generation exhaustion, reader and writer admission, lease origin | For one visited slot, recycle or retire and debit before user drop. Finish clear on normal return or via the unwind guard, then release allocated storage and the ledger once. |
| DMA transfer | Nonzero receipt match and pin return predicate | Cancellation detaches the waiter. A foreign receipt leaves ownership intact. Matching completion frees the node and either returns the pin or drops the buffer. Abandonment registers an orphan until matching completion. |
| ScopeArena | Growth, cursor and charge arithmetic, reference validation, rewind and invalidation | Invalidate and detach before running drops. On normal drop, scoped unwind or interrupted drops, trim, release the first chunk and ledger, clear accounting and free state only on the last reference. |
| Limiter and DebtTicket | User bounds, permit arithmetic, debt admission, charge, rotation and discharge | Roll back failed reservations, resolve abandoned or cancelled permits, transfer charges on publication and release held slots on worker exit. Check one fast or slow credit attempt, one ticket publication attempt and reconciliation before ledger destruction. |

The combined witness moves a pinned buffer through a typed pool lease, rotates
its debt, retires the arena, then submits a worker through a limiter. The
worker simulates a late device write, receives terminal evidence, discharges
the orphan and drops its ticket. After drain, the parent checks for exactly
one worker completion, zero active tasks and zero outstanding debt. The
completion count distinguishes worker execution from cleanup of an unclaimed
closure, which would also retire the ticket.

### Ownership and linearization

* Copies of an arena handle refer to one owner. Freshness comes from
  `keel_resource_next_incarnation`, which issues ranges per thread. Reset
  advances the checked logical epoch once even when the incarnation jumps.
  Payload retention excludes chunk headers. Ledger charges include them.
  Only the arena's contribution can be compared across a shared-ledger call.
* A pool slot is removed before user destruction. An interrupted `clear`
  leaves the untouched suffix owned by the surviving pool. During terminal
  destruction a cleanup node finishes that suffix. Generation zero never
  reenters the free list. The 64-bit `PoolHandle` is scoped to its issuing
  pool by convention. Use `LeasePool` and `PoolLease` for checked handoff
  across owners. Raw addresses authorize no generational optimization.
* A full slab changes from one shared holder to the exclusive marker by
  acquire-release CAS. Freeze republishes one shared holder. A failed claim
  takes the clone path while the source is still alive. Caller-supplied
  allocation labels are distinct from physical allocation identity.
* The group lock orders admission, close and the active count. Published
  unfinished children plus unpublished permits account for the observed
  count. Cancellation requests do not imply drain. Only a returning native destroy
  establishes terminal drain before stack unpin. This assumes the native
  group contract and makes no progress or fairness guarantee.
* The limiter's available-permit CAS establishes admission. Reserved and
  held counters describe ownership during handoff. They are sampled
  independently and cannot establish admission. The publisher's extra
  reference covers a worker finishing before publish returns.
* A ledger incarnation distinguishes equal resource and unit identifiers.
  A live ticket owns a preallocated retirement node. Release CAS transfers
  it to the ledger queue. Acquire detachment under the mutex reconciles
  the batch against live serials before snapshots and destruction.
* Move the transfer to the adapter before submitting to the OS. The waiting
  task can retain a separate `DmaWaiter`. Dropping it only signals departure.
  The second of the waiter and completion owner to depart frees the signal.
  Abandonment publishes the node under the registry lock. Any worker can
  deliver the terminal receipt through `DmaTransfer.complete_orphan`, even
  after the dropping worker exits. One worker claims the node under the
  lock, releases its pin outside the lock, then unlinks it under the lock.
  The node stays counted throughout pin release. A missing receipt retains
  the pin.
  After joining producers and relinquishing attached transfers, the adapter
  calls `DmaTransfer.retire_arena` with terminal receipts. It drains only
  that arena and destroys it on success. On failure the arena stays live
  for retry after in-flight claims finish or missing receipts arrive.
  Raw worker exit cannot certify device quiescence. Use `try_submit` for
  recoverable node allocation failure. The unsafe final receipt constructor
  is restricted to terminal OS completions and immediate submission failure.

### Proof limits

The exit proofs depend on the source patterns and effect mappings in
`exit_proofs.py`. Review those mappings when production code changes.
The projections model guard dispatch at selected interruptions, task
defers in reverse order, a selected pool slot, and an empty batch or one
valid detached retirement. They check the presence and ordering of the
debt zero check. They do not establish that every batch drains or every
destructor finishes.

The runtime witnesses exercise callback traps, stale references, pool
reuse, cancellation, debt rotation and cross-worker orphan completion.
Pointer operations, native drain semantics, atomic synchronization, receipt
finality and actual execution of callbacks and destructors remain runtime
boundaries. These checks do not cover every public exit or authorize check
elision.

### Reproduction

Use a freshly built Stage 1 compiler and a private temporary directory.
From the repository root, with `KOVA_BIN` set to its absolute path, run

```sh
export KOVA_SOURCE_ROOT="$PWD" KOVA_STD_DIR="$PWD/std"
for fixture in tests/wave053/mgr_s3/*_test.kova; do
    timeout 300 "$KOVA_BIN" test "$fixture" || exit 1
done
timeout 300 python3 -B tests/wave053/mgr_s3/test_production.py -v
timeout 300 python3 -B tests/wave053/mgr_s1/test_manager.py -v
timeout 300 "$KOVA_BIN" run tests/object_storage/kov1959_dma_transfer.kova
```

The Python tests use `Z3_BIN` or the `z3` executable on PATH. Mutations
use in-memory source copies or private temporary copies of std. The
adapter trace should be `SFCTQCTQGH`.
