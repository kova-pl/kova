# Public annotations

Application source can use these 19 built-in annotations.

| Annotation | Purpose |
| --- | --- |
| `@allow` | Suppress a lint in the annotated scope. |
| `@annotation` | Declare a user-defined annotation schema on a pure struct. |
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
| `@test` | Register a function for test discovery. |
| `@thread_bound` | Deny Send and Sync on a struct or enum and on values that contain it. This restriction does not grant any ownership or scheduling rights. |
| `@unique` | Mark a resource-owning type as move-only. |

Use `key: value` for named arguments. For example, write
`@expect(must_use, reason: "exercising the discard path")`.

The compiler reports `E0920` with a migration hint for annotations that
have left the public inventory. The bundled compiler, standard library,
core and runtime can still use implementation annotations in their
distribution sources.
