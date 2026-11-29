# DWU w5-104: HTTP access log

`std.http.mw_log` emits one terminal event for every request that enters its
handler, including handler errors, cancellation, and isolated panic/trap
failures.

The acceptance program uses an injected `ManualClock` and an in-memory sink to
verify:

- one event on success with the response status, exact nanosecond duration, and
  response body byte count;
- one event on handler `Err` with status `500`, zero bytes, and
  `handler_failed`;
- one event on an isolated arithmetic trap with status `500`, zero bytes, and
  `fault_isolated`;
- one event on cancellation with status `499`, zero bytes, and `canceled`;
- a mixed three-request sequence whose events retain independent durations and
  statuses, proving accounting does not leak across requests;
- a backwards clock reading (`1` to `i64.MIN`) reports zero duration without
  trapping, and a wide positive delta (`i64.MIN` to `0`) saturates at
  `i64.MAX`;
- structured `std.obs.LogFields` and text rendering include every required
  access field.

Run from the repository root:

```sh
tests/dwu/104/run_tests.sh
```

Expected final lines:

```text
DWU 104 access log PASS
DWU 104 access log PASS
dirty_files=0
```
