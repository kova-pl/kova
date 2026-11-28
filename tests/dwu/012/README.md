# DWU w1-012: bounded ring buffer

This gate covers the fixed-capacity `RingBuf[T]` package under
`std/collections/ring_buf/`.

- `ring_buf_test.keel` covers zero capacity, full rejection, both endpoints,
  indexed access, clear, drain, generic string values, overwrite eviction, and
  use within an arena.
- `wraparound_test.keel` drives 2,000 full-capacity rotations plus partial
  cycles, interleaving front/back pushes, pops, overwrites, drains, and refills.
- `drop_ownership_test.keel` assigns a shared release ledger to resource-like
  values and asserts exact release counts and sums for replaced, rejected,
  evicted, popped, cleared, drained, and zero-capacity overwrite values.
- `arena_evacuation_e0905.keel` requires the compiler to reject evacuation of
  an arena-backed ring buffer with `E0905`.

Run the gate from the repository root:

```sh
bash tests/dwu/012/run_tests.sh
```

The runner checks the evacuation diagnostic, then checks and executes every
`*_test.keel` fixture. It uses `KEELC` when set, otherwise it looks for
`build/keelc` in the repository and then `keelc` on `PATH`. The runner
removes its temporary build directory on exit.

Expected output:

```text
DWU 012 ring buffer evacuation rejected with E0905 PASS
DWU 012 ring buffer ownership PASS
DWU 012 ring buffer capacity and overwrite PASS
DWU 012 ring buffer wraparound PASS
dwu/012: all fixtures passed
```
