# Object & storage lifetime suites

## KOV-1953 · `test_events.py`

RFC 0010 object/storage event replay for allocate, move, pin, commit/abort,
unlock, and destructor ordering. Negative cases cover premature unlock, double
drop, reuse while pinned, lost responsibility, wrong owner, and stale access.

## KOV-1956 · SharedHandle release and PageGuard unpin separation

`test_kov1956_shared_handle_page_guard.py` runs
`kov1956_shared_handle_page_guard.kova` under the memory sanitizer and checks
compiler negatives for accidental guard copies. The runtime fixture separates
the last strong `SharedHandle` release from page unpinning: payload destruction
happens exactly once, `close()` blocks weak resurrection while the control
block remains observable, and read/write guard drops release only that pin.
Dirty pages remain resident after the last guard exits, and unpin/eviction never
returns the preallocated pool slab's `MemLedger` charge. It also covers stale
page identity after eviction, the R25 Handle clone-versus-Guard move boundary,
different-handle nested locking, and early close without double-drop.

Set `KOVA_BIN` to the compiler and run
`python -B tests/object_storage/test_kov1956_shared_handle_page_guard.py -v`, or
CTest `-R '^kova_kov1956_shared_handle_page_guard$'`.

## KOV-1958 · retained-storage reconciliation

`test_kov1958_retained_storage.py` combines deterministic contract replay and
negative cases with `kov1958_retained_storage.kova`, which runs real allocator
operations under the memory sanitizer. The ledger partitions payload capacity
into live, retired, reusable and unused bytes; reserved bytes equal payload
capacity plus separate metadata and alignment overhead. Reserved is the total,
not an additional quantity to add to its components.

Every snapshot declares its backing, owner, accounting boundary and sampling
point. Samples are taken after an operation completes; process-wide idle pool
statistics are sampled at quiescence. The logical parent-token boundary excludes
allocator overhead. Page reservations cover the prepaid slab, and arena chunk
reservations include the chunk header. A retired object is classified first as
pinned by a surviving lifetime lease, then as blocked by dirty state or other
cleanup, and finally as reclaimable. Returned bytes are an upstream flow, not a
current state: unpinning, eviction, and transfer alone do not return a slab.

Evidence is labeled measured, derived, model or unknown. Layout overhead is
derived from the target and allocator contract; modeled page-clock work is
separate from real allocator observations. Arena reset, page reuse and a weak
control block retain the same physical backing despite logical generation
changes. Parent balances include child charges; the idle cache is an attribution
of the same backing and must not be added to an inclusive root balance. A
committed cross-domain transfer changes the owner without duplicating the
backing or returning it upstream; a failed admission preserves its source.

The observation projection maps retained bytes to reserved only when owner,
generation, scope and sampling point agree. Requested and committed bytes stay
separate, known-dead bytes remain a lower bound, and quiescence is an eligibility
flag rather than a reclaimed byte count. Missing fields remain unknown, distinct
from known zero. The fixture explicitly constructs an observation ledger; it is
not automatic allocator telemetry.

The `336` work contract checks scan, reclaim-count and reclaim-byte budgets and
uses page size to derive reclaimed payload. Real `PagePool` exposes successful
reclaim counts but not exact internal scan counts, so those counts are unknown;
clock-model visits and algorithmic bounds are not presented as measurements.

Run `python3 -B tests/object_storage/test_kov1958_retained_storage.py -v` with
`KOVA_BIN` pointing to the compiler, or use CTest
`-R '^kova_kov1958_retained_storage$'` after configuring the build.

## KOV-1959 · in-flight DMA cancel and late completion

`test_kov1959_dma_transfer.py` has two layers:

- **`SimulatedNotifications`** — a deterministic state machine over a
  controlled completion queue. It covers submission rejection before and after
  admission, waiter exit versus platform quiescence, confirmed cancellation and
  revocation, late and duplicate completions, generation/slot reuse, parent
  retirement ordering, and committed/confirmed byte accounting. Every positive
  scenario has a negative twin that must raise `ContractError`.
- **`RealAdapterEvidence`** — runs `kov1959_dma_transfer.kova` against the live
  arena and runtime DMA pin ledger (with `--sanitize=mem`). The fixture reads
  `keel_chunk_mgr_stats(...).active_borrows` so each step proves the pin is held
  or released, rather than asserting only on control flow. It prints the
  evidence trace `SFCTQCTQGH`:

  | Letter | Evidence |
  | :--- | :--- |
  | `S` | zero-size admission rejected with no buffer and no pin |
  | `F` | failed submission returns the untouched buffer and releases one pin; a foreign operation id is rejected first |
  | `C` | waiter canceled in flight; the pin and the device write survive |
  | `T` | device takeover commits bytes after the waiter and parent are gone |
  | `Q` | final completion quiesces and destroys buffer plus pin exactly once |
  | `G` | a stale completion from generation N cannot free generation N+1 |
  | `H` | confirmed completion hands back the same address, length, and committed bytes |

Set `KOVA_BIN` to the compiler and run
`python -B tests/object_storage/test_kov1959_dma_transfer.py -v`, or CTest
`-R '^kova_kov1959_dma_inflight_cancel$'`.

The model is not a proof of every adapter schedule, and the simulated layer is
independent of the allocator by design. Real-adapter evidence covers the public
`ArenaDmaBuffer`/`DmaTransfer` path (the ownership handoff consumed by
downstream object and storage work); it does not substitute for a platform
kernel DMA driver test.

## KOV-2072 · confirmed 16 KiB reads

`kova_kov2072_page` reads a seekable temporary file. The positional syscall
finishes synchronously. Its result remains private until DmaTransfer accepts
the final event. The test delays delivery and injects a stale event after
cancellation. The runtime pin ledger must stay at one until final delivery.
Only a complete page with KV magic, version 1, six-byte header and matching
payload checksum becomes a Page. The additive checksum is a fixture format.
`kova_kov2072_write_buf_cli` needs a compiler built from this checkout.

Run `python3 -B tests/cli/test_kov2072_page_bench.py "$KOVA_BIN"` or
`kova_kov2072_page_bench_cli`. The harness checks optimized LLVM IR for
the conditional payload memset and shared read destination. A full read
writes 16,384 page bytes directly, or 32,768 including pre-zeroing. Counts
are logical payload writes inferred from IR and checked read lengths.
Cursor metadata, allocator traffic and physical device writes are excluded.

The median covers ten batches of 64 reads per mode after two warm-up pairs,
alternating order. Timing includes the cached positional read and submission.
Allocation, notification and validation are outside the interval. Timings are
observations only and can vary with cache residency and system load.
