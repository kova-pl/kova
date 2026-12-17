# Public annotations

Application source can use these 22 built-in annotations.

| Annotation | Purpose |
| --- | --- |
| `@allow` | Suppress a lint in the annotated scope. |
| `@annotation` | Declare a user-defined annotation schema on a pure struct. |
| `@callback_send(job)` | Require Send evidence for the callback environment. |
| `@callback_sync(job)` | Require Sync evidence for the callback environment. |
| `@cfg` | Include a declaration for the matching build configuration. |
| `@deny` | Promote a matching lint to an error. |
| `@deprecated` | Warn when callers use a declaration scheduled for removal. |
| `@derive` | Generate implementations for supported traits and recipes. |
| `@expect` | Suppress an expected lint and report when it no longer occurs. |
| `@export` | Export a function to the C ABI, optionally as `@export("symbol")`. |
| `@hot` | Mark a frequently executed function for optimization and performance lints. |
| `@io` | Declare that a function performs I/O. |
| `@json` | Configure JSON derivation. |
| `@must_use` | Require callers to inspect a value or explicitly discard it. |
| `@no_alloc` | Disallow allocation by a function or callback. |
| `@no_suspend` | Disallow suspension by a function or callback. |
| `@pure` | Declare a function or callback free of observable side effects. |
| `@repr` | Specify representation for a struct or enum. |
| `@scoped(job)` | Require a callback to stay within the invocation, including its joined children. |
| `@test` | Register a function for test discovery. |
| `@thread_bound` | Deny Send and Sync on a struct or enum and on values that contain it. This restriction does not grant any ownership or scheduling rights. |
| `@unique` | Mark a resource-owning type as move-only. |

Use `key: value` for named arguments. For example, write
`@expect(must_use, reason: "exercising the discard path")`.

The compiler reports `E0920` with a migration hint for annotations that
have left the public inventory. The bundled compiler, standard library,
core and runtime can still use implementation annotations in their
distribution sources.

## Callback contracts

Declare requirements on the function that receives the callback. Each
annotation accepts a comma-separated list of distinct immutable callable
parameters. Different annotations can constrain the same parameter.

```kova
@callback_sync(visit)
@scoped(visit)
@io
fn dispatch(value: i64, visit: fn(i64) -> void) {
    visit(value)
}
```

The caller must supply a named function, a closure whose captures satisfy
the requested capability, or a parameter that preserves that capability.
The requirement applies to the environment. Add ordinary generic bounds
for input or result types that also cross workers. A wrapper that forwards
a callback must preserve its requirements, including when a new closure
captures the callback. An ordinary erased function value cannot express
these contracts. Use a free function or inherent method for the wrapper.
Trait methods cannot carry them.

`@scoped` checks the receiving body independently. Invoke the callback
directly, pass it to a verified scoped parameter, or use it within joined
children. Capturing an erased callback in a child requires a verified
join and a scoped parameter with Sync evidence. Copying a function handle
can share its environment, so Send alone is insufficient. Independent values
moved into a task still require Send. The annotations neither schedule
work nor change ownership or suspension rules.
