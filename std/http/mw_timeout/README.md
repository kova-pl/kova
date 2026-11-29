# HTTP Timeout Middleware

`std.http.mw_timeout` enforces an absolute request deadline with an injected
nanosecond clock. Every request receives a sticky `TimeoutToken`; a late
handler result is discarded, the token is canceled, and the middleware returns
a `504 Gateway Timeout`.

```keel
import std.http.mw_timeout.{
    Clock,
    TimeoutMiddleware,
    TimeoutOutcome,
    TimeoutRequest,
    TimeoutToken,
}
import std.http.{HttpErr, HttpResponse}

let clock = Clock.monotonic()
let middleware = TimeoutMiddleware.with_clock(5000000000, clock)
let caller = TimeoutToken.create()
defer caller.destroy()

let outcome = middleware.handle_cancelable(request, caller, |req: TimeoutRequest| {
    if req.expired() {
        return Err(HttpErr.TimedOut)
    }
    return Ok(HttpResponse.ok("done"))
})

match outcome {
    TimeoutOutcome.Completed(response) => send(response),
    TimeoutOutcome.TimedOut(response) => send(response),
    TimeoutOutcome.Canceled(reason) => disconnect(reason),
    TimeoutOutcome.HandlerFailed(error) => send_error(error),
}
```

## Contract

- `TimeoutConfig.create(ns)` uses the monotonic host clock. Zero disables the
  deadline.
- `TimeoutConfig.with_clock(ns, clock)` injects a deterministic clock.
- `TimeoutMiddleware.handle(request, handler)` creates a per-request caller
  token. `handle_cancelable(...)` accepts an existing token.
- `TimeoutMiddleware.handle_at(...)` accepts an absolute deadline, which makes
  already-expired requests directly testable. Zero retains its documented
  disabled-deadline meaning.
- `TimeoutConfig.deadline_from(now)` returns `None` when disabled and
  `Some(deadline)` otherwise, so a valid computed deadline of zero stays active.
- A handler receives `TimeoutRequest` with `has_deadline` and `deadline_ns`,
  an `expired()` probe, and the scope's sticky cancellation token.
- `TimeoutRequest.remaining_ns()` returns `i64::MAX` without a deadline, zero
  once elapsed, and saturates a positive difference at `i64::MAX`.
- The clock is sampled on entry and after handler cleanup. A response produced
  at or after the deadline is discarded and replaced by a `504 Gateway Timeout`.
- Caller and ambient cancellation take precedence over timeout completion.
  Cancellation returns its own outcome instead of a synthetic reply.
- `TimeoutToken.cancel(reason)` is sticky and idempotent. Copies share the same
  publication state; the owner destroys the token after all handlers return.
- The middleware owns and destroys its deadline token on normal completion,
  handler error, cancellation, and timeout paths.

The timeout is cooperative for work inside a handler. Long-running handlers
should poll `TimeoutRequest.expired()` or the injected token at safe points;
the middleware guarantees that a late result is never published as success.

`std.err.request_isolation` cannot be loaded in the same compilation unit as
`std.http` in this tree because both transitive packages declare the global
`memmove` extern. The timeout token therefore provides the same sticky
publication semantics without importing the isolation package.
