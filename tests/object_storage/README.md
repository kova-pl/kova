# Object & storage lifetime suites

## KOV-1953 · `test_events.py`

RFC 0010 object/storage event replay for allocate, move, pin, commit/abort,
unlock, and destructor ordering. Negative cases cover premature unlock, double
drop, reuse while pinned, lost responsibility, wrong owner, and stale access.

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
