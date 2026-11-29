# DWU w5-100: HTTP timeout middleware

Run from the repository root after building the compiler and native runtime:

```sh
tests/dwu/100/run_tests.sh
```

The runner formats and checks the middleware and test entry point, then runs
the acceptance program in regular and `--sanitize=mem` modes.

`main.keel` covers:

- completion before the deadline with an injected `ManualClock`;
- expiry exactly at the deadline boundary, with the late response discarded;
- late handler errors, where timeout wins and handler cleanup still runs;
- already-expired absolute deadlines where the handler is never invoked;
- pre-canceled callers, cancellation during a handler, handler-owned
  cancellation, and caller cancellation precedence over expiry;
- sticky/idempotent token publication, explicit `HttpErr.TimedOut`, and
  ordinary handler errors;
- sticky request reasons returned inside an expired cancellation shield without
  sampling the injected clock;
- disabled deadlines plus deadline/remaining overflow saturation;
- an active deadline whose computed absolute timestamp is exactly zero;
- repeated normal, timeout, error, self-cancel, and caller-cancel rounds with
  zero live-byte and live-handle growth.

Expected final lines:

```text
DWU 100 timeout PASS
DWU 100 timeout PASS
dirty_files=0
```
