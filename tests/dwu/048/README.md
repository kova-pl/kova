# DWU w3-048: carrier-aware shutdown signaling

This gate covers `std.sync.shutdown`:

- a gate serializes `shutdown()` / `trigger()` and an atomic closed flag
  publishes the first generation and reason;
- waiters check the closed flag and park on a persistent completion latch
  that preserves triggers racing with registration;
- `wait()` and `wait_timeout()` release every registered waiter, clean up the
  waiter count, and remain immediately satisfied once closed;
- timeout expiry and nonblocking polls with the gate held, early wakeup,
  pre-triggered sticky cancellation, concurrent triggers, and trigger/wait
  startup races are covered;
- repeated construction, waiting, triggering, and destruction run under both
  the regular and `--sanitize=mem` compiler paths.

`ShutdownController` is the owner/producer name; `ShutdownToken`,
`ShutdownGuard`, and `ShutdownWaiter` share the same state for consumer-side
APIs. Controller naming avoids colliding with `std.signal.ShutdownSignal` in
the compiler's global type namespace.

Run the gate from the repository root:

```sh
tests/dwu/048/run_tests.sh
```

Expected final lines:

```text
DWU 048 shutdown PASS
DWU 048 shutdown PASS
dirty_files=0
```
