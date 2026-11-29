# Request Isolation

`std.err.request_isolation` combines the compiler's clean trap boundary with
sticky cancellation and structured request outcomes.

```keel
import std.err.request_isolation.{
    CancelToken,
    RequestOutcome,
    RequestScope,
    request_isolate,
}

let scope = RequestScope.create()
let caller = CancelToken.create()
defer caller.destroy()
defer scope.destroy()

let outcome = request_isolate(scope, caller, || -> Result[Response, i64] {
    return dispatch(request)
})
```

`RequestOutcome` has four mutually exclusive arms:

- `Ok(value)` - the handler returned `Ok` and cancellation did not win.
- `HandlerFailed(error)` - the handler returned `Err` and cancellation did not
  win.
- `Canceled(reason)` - a boundary sample observed a canceled caller token,
  parent/child token, task execution, or inherited task scope. Cancellation
  takes precedence over handler success, failure and traps.
- `FaultIsolated(info)` - a panic, fault trap, or budget-exhaustion trap was
  contained by `std.err.isolate`; the parent and sibling requests stay live.

## Cancellation

`CancelToken.cancel(reason)` is sticky and idempotent. `canceled_reason()`
distinguishes an open token from a token canceled with reason `0`. `wait()`
parks on the token's native completion and removes its waiter registration on
every return path.

Cancellation is sampled:

1. before the handler starts;
2. by a cleanup hook registered before the handler, so it runs after every
   handler `defer`/`errdefer` on both normal return and trap unwind;
3. after the trap boundary returns;
4. at the final decision.

Each decision samples the explicit tokens together. The caller token has
precedence over the scope's parent token, followed by the scope's own child
token and ambient task cancellation. When cancellation wins the final
decision, `request_isolate` returns `Canceled` for any handler result. Request
isolation samples the sticky execution bit and inherited task-scope
cancellation even while a cancel shield is active.

`RequestScope.canceled_reason_with(caller)` exposes the same cancellation
precedence as a read-only sample. It does not record another isolation
outcome, so middleware can honor cancellation observed after a boundary has
already committed an outcome.

`RequestScope.observe_cancellation(caller)` acquires a read-only observer
while the scope and caller token are live. The observer retains the cancellation
state of the caller, parent and child tokens and can sample it after their
owners destroy them. Call the observer's `destroy()` once after the last read.

The success payload `T` is discarded when cancellation wins. Keep owning
resources in handler `defer`/`errdefer` cleanup and return only plain
`ModeCrossing` values from the handler.

`RequestScope.with_parent(parent)` derives a child scope. Parent cancellation
is observed by the child; `scope.cancel` does not cancel the parent. The parent
must outlive the child.

## Failure disposal

If cancellation overrides a handler `Err`, the error payload is no longer
reachable by the caller. Move-only errors therefore implement `FailureSink`:

```keel
pub trait FailureSink {
    pub fn discard_failure(move self) -> void
}
```

Scalar and `String` errors have no-op implementations. A custom error type can
implement the trait with an empty body. For `std.err.AnyError`, import
`std.err.request_isolation.any_error` and call `request_isolate_any_error`.
`request_isolate_with` accepts an explicit `fn(E) -> void` disposal callback
for other owning error types. Disposal runs inside its own trap boundary. If
the callback traps, the request still records and returns `Canceled`.

## Lifecycle accounting

`RequestScope` tracks active isolates, waiters, cleanup hooks, boundary checks,
outcome counters and cleanup cancellation observations. `destroy` rejects a
scope with live work or unbalanced outcomes. `request_isolate` removes the
active/waiting/hook registrations on every return and trap-unwind path.

The child token's `waiter_count` is checked by `CancelToken.destroy`.

## Entry-point naming

The stage-1 compiler keeps free function names in one global namespace and
reserves `isolate` for the trap primitive. A free `isolate` declaration is
rejected as a duplicate as soon as `std.err` is loaded. Use:

- `request_isolate(scope, token, handler)` - always available;
- `scope.isolate(token, handler)` - method spelling;
- `std.err.request_isolation.entry.isolate(scope, token, handler)` - optional
  free-function spelling for programs that do not import `std.err`.

Programs that import `std.err` or
`std.err.request_isolation.any_error` must use `request_isolate` or the method
form.
