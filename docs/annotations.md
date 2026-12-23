# Public annotations

Application source can use these 27 built-in annotations.

| Annotation | Purpose |
| --- | --- |
| `@allow` | Suppress a lint in the annotated scope. |
| `@annotation` | Declare a user-defined annotation schema on a pure struct. |
| `@budget(max_heap_allocs: 0)` | Fail a [native test](deterministic-testing.md) if its thread allocates on the heap. |
| `@callback_send(job)` | Require Send evidence for the callback environment. |
| `@callback_sync(job)` | Require Sync evidence for the callback environment. |
| `@cfg` | Include a declaration for the matching build configuration. |
| `@deny` | Promote a matching lint to an error. |
| `@deprecated` | Warn when callers use a declaration scheduled for removal. |
| `@derive` | Generate implementations for supported traits and recipes (`Eq`, `Hash`, `Clone`, `Debug`, `Display`, `Json`, `Error`, `SqlRow`, `AnyBitPattern`). |
| `@effects_of(cb, ...)` | Propagate the suspension/effect profile of named callable parameters so higher-order functions specialize cleanly for sync vs suspending callers. |
| `@error` | Configure error code and message template on an enum variant under `@derive(Error)`. |
| `@expect` | Suppress an expected lint and report when it no longer occurs. |
| `@export` | Export a function to the C ABI, optionally as `@export("symbol")`. |
| `@from` | Generate automatic conversion from a single-payload enum variant under `@derive(Error)`. |
| `@hot` | Mark a frequently executed function for optimization and performance lints. |
| `@io` | Declare that a function performs I/O. |
| `@json` | Configure JSON derivation (`@derive(Json)`). |
| `@must_use` | Require callers to inspect a value or explicitly discard it. |
| `@no_alloc` | Disallow allocation by a function or callback. |
| `@no_suspend` | Disallow suspension by a function, `impl` block, or callback (enforced across C FFI boundaries by `E0976`/`E0977`). |
| `@pure` | Declare a function or callback free of observable side effects. |
| `@repr` | Specify representation for a struct or enum. |
| `@scoped(job)` | Require a callback to stay within the invocation, including its joined children. |
| `@sql` | Configure SQL column mapping on a struct field under `@derive(SqlRow)`. |
| `@test` | Register a function for test discovery. |
| `@thread_bound` | Deny Send and Sync on a struct or enum and on values that contain it. This restriction does not grant any ownership or scheduling rights. |
| `@unique` | Mark a resource-owning type as move-only. |

Use `key: value` for named arguments. For example, write
`@expect(must_use, reason: "exercising the discard path")`.

The compiler reports `E0920` with a migration hint for annotations that
have left the public inventory. The bundled compiler, standard library,
core and runtime can still use implementation annotations in their
distribution sources.

## Error propagation (`expr?`)

Postfix `expr?` (`KOV-1483`) is the canonical error-propagation operator in Kova
for `Result[T, E]` (superseding legacy prefix `try expr`). All examples below
use canonical postfix `expr?`.

## Effect polymorphism (`@effects_of`)

`@effects_of(cb1, cb2, ...)` enables sync-vs-suspend polymorphism (colorless
coroutine specialization) on higher-order functions. Instead of duplicating a
collection helper or combinator into separate sync and suspending variants, a
function declares that its suspension effects depend only on the named callable
parameters:

```kova
@effects_of(less)
pub fn sort_with[T](mut items: Vec[T], less: fn(T, T) -> bool) -> void {
    items.sort_by(less)
}
```

- Every name in `@effects_of(...)` must refer to a distinct callable parameter
  within the first 16 parameters of the function (`E0914`).
- An `@effects_of` callback parameter may only be invoked immediately (or
  forwarded to another `@effects_of` parameter); storing it via assignment or
  returning it from the function is rejected so the compiler can specialize
  synchronous callers without coroutine frame overhead and suspending callers
  with full suspension support.

## Non-suspending contracts (`@no_suspend`)

`@no_suspend` guarantees that a function, `impl` block, or callback type never
suspends along any reachable call chain:

- Calling a potentially suspending function inside `@no_suspend` reports `E0220`.
- Passing a suspending callback to a `@no_suspend fn(...)` slot reports `E0729`.
- Crossing an `extern "C"` or `@export` FFI boundary requires a non-suspending,
  non-capturing callback:
  - `E0976`: a suspending function, callback, or closure cannot cross an
    `extern "C"` or `@export` FFI boundary (mark the callback `@no_suspend` or
    spawn a task).
  - `E0977`: a capturing closure cannot cross an `extern "C"` FFI boundary
    because C function pointers cannot carry a captured environment.

```kova
extern "C" fn register_hook(cb: @no_suspend fn(i64) -> i64) -> void

@no_suspend
fn clamp_positive(x: i64) -> i64 {
    return if x < 0 { 0 } else { x }
}

fn install_hook() -> void {
    unsafe { register_hook(clamp_positive) }
}
```

## Built-in derives (`@derive`)

`@derive(...)` generates trait implementations and helper methods for structs
and enums. Supported recipes include `Eq`, `Hash`, `Clone`, `Debug`, `Display`,
`Json`, `Error`, `SqlRow`, and `AnyBitPattern`.

### `@derive(Json)` and `@json`

`@derive(Json)` generates `to_json(self) -> String` and
`from_json(text: String) -> Result[Self, String]` (and internal cursor codecs)
for structs and enums. Customize wire layout with `@json(...)`:

- Struct options: `transparent: true`
- Field options: `rename: "wire_name"`, `aliases: ["old_name"]`,
  `flatten: true`, `omit_none: true` (on `Option[T]` fields),
  `skip_serializing: true`, `skip_deserializing: true`, `decoder: "fn_name"`
- Variant options: `rename: "wire_name"`, `aliases: ["old_name"]`

```kova
@derive(Json)
pub struct UserPayload {
    @json(rename: "user_id")
    pub id: i64,
    @json(omit_none: true)
    pub nickname: Option[String],
}

fn parse_user_id(raw: String) -> Result[i64, String] {
    let payload = UserPayload.from_json(raw)?
    return Ok(payload.id)
}
```

### `@derive(Error)`, `@error`, and `@from`

`@derive(Error)` on an enum generates `impl ErrorDisplay` (`error_code(self) -> String`
and `error_message(self) -> String`) plus typed conversions for `@from` variants:

- `@error("message")` uses the snake_case variant name as `error_code` and
  formats `"message"` with `{0}`, `{1}`, or named payload fields.
- `@error("code", "message")` or `@error(code: "code", message: "message")`
  overrides both the stable machine code and the human message template.
- `@from` on a single-payload variant generates automatic conversion (`From[Inner]`
  / `Enum.from(...)`) for that inner error type (at most one `@from` variant per
  inner type).

```kova
@derive(Error)
pub enum ConfigErr {
    @error("invalid_port", "invalid port: {0}")
    InvalidPort(i64),
    @from
    @error("parse_failed", "config parse failed: {0}")
    Parse(String),
}

fn load_port(raw: String) -> Result[i64, ConfigErr] {
    let parsed = parse_raw_port(raw)?
    if parsed <= 0 || parsed > 65535 {
        return Err(ConfigErr.InvalidPort(parsed))
    }
    return Ok(parsed)
}
```

### `@derive(SqlRow)` and `@sql`

`@derive(SqlRow)` on a concrete struct generates SQL row scanning (`from_row` /
column metadata) against `x.sql` row values (`Int`, `Float`, `Bool`, `Text`,
`Bytes`, `Null`, `Option[T]`, `Null[T]`, or custom `SqlScanner` types).
Customize individual struct fields with `@sql(...)`:

- `@sql("col_name")`, `@sql(name: "col_name")`, or `@sql(column: "col_name")` —
  map the field to an explicit SQL column name.
- `@sql(flatten)` or `@sql(flatten: true)` — inline an embedded struct's
  columns into the parent row (cannot be combined with `name`/`column` or `json`).
- `@sql(json)` or `@sql(json: true)` — decode a SQL `Text` column via
  `T.from_json(...)`.

```kova
@derive(Json)
pub struct UserPrefs {
    pub theme: String,
}

@derive(SqlRow)
pub struct AuditMeta {
    @sql(column: "created_at")
    pub created_at: i64,
}

@derive(SqlRow)
pub struct UserRow {
    @sql(column: "user_id")
    pub id: i64,
    pub email: String,
    @sql(json: true)
    pub prefs: UserPrefs,
    @sql(flatten: true)
    pub audit: AuditMeta,
}

fn read_email(row: SqlRowData) -> Result[String, SqlScanErr] {
    let user = UserRow.from_row(row)?
    return Ok(user.email)
}
```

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
