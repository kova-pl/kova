# DWU w3-048: carrier-aware shutdown signaling

This gate covers `std.sync.shutdown`:

- a gate serializes `shutdown()` / `trigger()` and the native shutdown latch
  publishes the first generation and reason;
- nonblocking polls read the published latch atomically, while registration
  and timeout decisions share the publication lock, including when a shield
  supplies an earlier deadline;
- `wait()` and `wait_timeout()` clean up the waiter count on every result, and
  later polls and waits observe the sticky shutdown;
- timeout expiry and nonblocking polls with the gate held, early wakeup,
  pre-triggered sticky cancellation, concurrent triggers, and trigger/wait
  startup races are covered;
- repeated construction, waiting, triggering, and destruction run under both
  the regular and `--sanitize=mem` compiler paths.

`ShutdownController` is the owner/producer name; `ShutdownToken`,
`ShutdownGuard`, and `ShutdownWaiter` share the same state for consumer-side
APIs. Controller naming avoids colliding with `std.signal.ShutdownSignal` in
the compiler's global type namespace.

Run the gate from the repository root with a compiler and native runtime built
from this checkout. Set `KEELC` if the compiler is outside `build/`.

```sh
tests/dwu/048/run_tests.sh
```

Expected final lines:

```text
DWU 048 shutdown PASS
DWU 048 shutdown PASS
dirty_files=0
```
