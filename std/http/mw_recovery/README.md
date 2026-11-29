# HTTP Recovery Middleware

`std.http.mw_recovery` runs one HTTP handler behind
`std.err.request_isolation`:

- a normal response passes through;
- an ordinary handler `Err` is returned as `HandlerFailed` for the caller's
  existing HTTP error policy;
- a panic or trap is isolated and converted into a fixed
  `500 Internal Server Error` response;
- cancellation returns `Canceled(reason)` and never becomes a 500 response.
  This includes cancellation raised by the reporter while handling an isolated
  fault.

The report carries the request method and path plus a flattened,
`std.err`-independent view of the trap: `RecoveryFaultKind`, message, PC
snapshot and shared-lock state. This keeps the middleware usable from
`std.http` code without pulling in the error package's global FFI names.

Use `recover_with_report` to observe trapped requests without exposing trap
messages to clients:

```keel
import std.err.request_isolation.{CancelToken, RequestScope}
import std.http.mw_recovery.{RecoveryOutcome, recover_with_report}

let scope = RequestScope.create()
let caller = CancelToken.create()
defer caller.destroy()
defer scope.destroy()

let outcome = recover_with_report(scope, caller, request, handler, |report| {
    eprintln("request trapped: " ++ report.method ++ " " ++ report.path)
})

match outcome {
    RecoveryOutcome.Response(response) => try conn.respond(response),
    RecoveryOutcome.HandlerFailed(error) => return Err(error),
    RecoveryOutcome.Canceled(reason) => {
        eprintln("request canceled: " ++ reason)
    },
}
```

The reporter runs inside its own clean trap boundary. A reporter failure is
discarded and does not replace the safe recovery response. Recovery retains
the caller, parent and child cancellation state while the reporter runs.
The reporter may destroy an idle scope it owns. Recovery samples cancellation
after the callback and returns `Canceled(reason)` if cancellation was raised.
