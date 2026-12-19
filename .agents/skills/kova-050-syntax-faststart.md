# Kova 0.5.0 Fast-Start Syntax & Stdlib Card

Write a compiling skeleton within your first 5-8 commands and iterate via `kova check` / `kova test` instead of exhaustive `rg` archaeology. Use `kova-query <symbol> --json` for stdlib signatures.

## Modules & Imports
```kova
package my_pkg
import std.collections.{Vec}
import std.bytes.{Bytes}
import std.fmt.{fmt_i64}
```

## Ownership, `@unique`, `mut`, & Slices (Most Common Errors)
- **`E0203` (`mut self` receiver)**: declare `let mut v = Vec[i64].new()` and `pub fn push_item(mut self, x: i64) -> void`.
- **`E0713` (`implicit copy of @unique`)**: `Bytes`, `Vec[T]`, `Map[K,V]` are `@unique` move-only. Pass ownership via `move x`, borrow via `ref x` or `mut x`, or extract slices via `x.as_slice()`.
- **`E0712` (`borrowed slice requires named owner`)**: NEVER slice a temporary (`foo().as_slice()`); bind first: `let tmp = foo(); use_slice(tmp.as_slice())`.
- **RAII cleanup**: call `defer buf.drop()` or `defer vec.destroy()` (verify with `kova-query` or one quick compiler pass).
- **No prefix `try`**: use postfix `?` (`let x = fallible()?`) or `catch err { ... }` / `?? { default }`.
- **OBS naming**: ALWAYS use `kova_*` / `KOVA_*` (NEVER introduce new `keel_*` names).

## Common Types, Casts, & `@repr(.c)` POD
- Primitives: `i32`, `i64`, `u8`, `u16`, `u32`, `u64`, `usize`, `f32`, `f64`, `bool`, `String`, `void`.
- Explicit casts: `builtin.to[u64](x)`, `builtin.truncate[u8](x)`, `builtin.bitcast[i64](u)`, `builtin.lossy_to[f32](d)`.
- Option/Result: `Option[T]` (`Some(v)` / `None`), `Result[T, E]` (`Ok(v)` / `Err(e)`).
- C-ABI POD struct:
```kova
@repr(.c)
pub struct BoxC { pub x: f32, pub y: f32, pub w: f32, pub h: f32 }
```

## Standalone `@test` Template
```kova
@test
fn test_basic() -> void {
    assert(1 + 1 == 2)
}
```
Run with `./build/kova test --sanitize=mem <file.kova>`.
