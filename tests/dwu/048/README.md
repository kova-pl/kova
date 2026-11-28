# DWU w3-048: carrier-aware shutdown signaling

This gate covers `std.sync.shutdown`:

- one mutex-protected closed bit makes `shutdown()` / `trigger()` strictly
  idempotent and preserves the first generation and reason;
- waiters re-check the closed bit under the same gate before parking on a
  persistent completion latch, so an early trigger cannot be missed;
- `wait()` and `wait_timeout()` release every registered waiter, clean up the
  waiter count, and remain immediately satisfied once closed;
- timeout expiry, early wakeup, pre-triggered sticky cancellation, concurrent
  triggers, and trigger/wait startup races are covered;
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
