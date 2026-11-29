# HTTP Access Log

`std.http.mw_log` records one terminal event for every request that enters its
handler. The handler runs inside `std.err.request_isolation`, so a normal
response, an `HttpErr`, cancellation, and an isolated panic/trap all produce
exactly one event instead of losing the record on failure.

```keel
import std.http.mw_log.{AccessLogger, AccessOutcome}

let access = AccessLogger.monotonic(|event| {
    println(event.format())
})

let outcome = access.observe(request, || dispatch(request))
```

`AccessLogger.create(clock, sink)` injects both the monotonic clock reading and
the event sink for deterministic tests. `AccessEvent.to_log_fields()` returns
stable `std.obs.LogFields` names:

- `method`
- `path`
- `status`
- `duration_ns`
- `bytes`
- `outcome` (`completed`, `handler_failed`, `canceled`, or `fault_isolated`)

The status is the response status on success, `500` for handler errors and
isolated faults, and `499` for cancellation. `bytes` is the response body byte
count on success and zero when no response exists. Duration is clamped to a
nonnegative value and is measured around the full isolation boundary, including
handler cleanup.
