---
name: kova-idiomatic
description: Idiomatic Kova programming guide for agents — ownership, slices, collections, derives, error handling, scoped arenas, concurrency handles, and verified `kova query` lookup recipes. Use when writing, reviewing, or refactoring Kova application or library code.
---

# Idiomatic Kova

Concise guide to writing clean, idiomatic Kova without importing Rust or Go habits that break ownership or invent missing APIs.

## 1. Mental Model: Write vs Not

| Write (Idiomatic Kova) | Not (Foreign / Non-Existent) |
| --- | --- |
| `fn f(x: T)` (read-only borrow, no `&` or lifetimes) | `fn f(x: &T)` or `'a` lifetime annotations |
| `fn f(mut x: T)` (mutable borrow) / `fn f(move x: T)` (take ownership) | `&mut T` or implicit move of borrowed `@unique` values |
| `[]T` and `[]mut T` from `.as_slice()` / `.as_mut_slice()` | `Slice[T]` / `MutSlice[T]` (`ScopeSlice[T]` is only in `std.mem.scope_arena`) |
| `std.mem.shared_handle.{SharedHandle, WeakHandle, LocalHandle}` | `std.sync.Arc[T]` (does not exist) |
| `std.sync.{OnceLock, LazyLock}` for lazy/one-time shared init | Ad-hoc global mutable raw pointers |
| Postfix `expr?` on `Result[T, E]`, `match`, and `??` on `Option[T]` | Legacy prefix `try expr` or unchecked panics |
| Automatic `impl Drop` for `@unique` handles; `defer ch.destroy()` for shared handles like `Channel[T]` | Manual `defer x.drop()` on `@unique` types, or `ch.close()` as resource cleanup |
| `std.mem.{Le16, Le32, Le64, Be16, Be32, Be64}` (stack structs) | Allocating `Bytes` per integer just to pack/unpack endian bytes |

## 2. Ownership, Borrowing & Fixing `E0713`

Kova distinguishes three parameter modes with zero lifetime syntax:

- `x: T` — read-only borrow; caller keeps ownership.
- `mut x: T` — mutable borrow; caller keeps ownership and observes mutations.
- `move x: T` — transfers ownership of a `@unique` value into the callee.

`E0713` (`borrowed_move`) fires whenever you implicitly copy or move a `@unique` value out of a borrowed parameter, borrowed `match`/`if let` scrutinee, or array slot.

```kova
import std.collections.{Vec, HashMap}

// Borrow via slices for read-only work; no ownership transfer needed.
pub fn sum_i64(xs: []i64) -> i64 {
    let mut total: i64 = 0
    for i in 0..xs.len() {
        total += xs[i]
    }
    return total
}

// Own the Result/Option before writing `move` in a match pattern.
pub fn unwrap_or_empty(move res: Result[Vec[i64], String]) -> Vec[i64] {
    match move res {
        Ok(move v) => return move v,
        Err(_) => return Vec[i64].new(),
    }
}

// HashMap.get returns Option[[]V] (a 1-element borrowed slice view) to avoid E0713.
pub fn lookup_count(counts: HashMap[i64, i64], key: i64) -> i64 {
    if let Some(view) = counts.get(key) {
        return view[0]
    }
    return 0
}
```

**Three canonical fixes for `E0713`:**
1. Keep the value borrowed — accept `[]T` / `[]mut T`, inspect via `.get(...) -> Option[[]V]`, or read fields without moving.
2. If you own the scrutinee, spell `move` explicitly on both scrutinee and binding (`match move res { Ok(move v) => ... }`).
3. If the function truly consumes the resource, change the parameter signature to `move x: T` instead of cloning blindly.

## 3. Standard Collections & Handles

| Need | Canonical Type & Import | Notes |
| --- | --- | --- |
| Growable array | `std.collections.Vec[T]` | Use `.as_slice()` / `.as_mut_slice()`, `with_capacity`, `reserve` |
| Hash map / set | `std.collections.{HashMap, HashSet}` | `get` -> `Option[[]V]`, `get_mut` -> `Option[[]mut V]`, `upsert`/`insert` |
| Stack-first small list | `std.collections.SmallVec[T, const N: usize]` | Inline up to `N` elements, spills to heap only when exceeded |
| Fixed-cap inline FIFO | `std.collections.RingBuf[T, const N: usize]` | `@no_alloc` fixed ring buffer (`push`, `push_overwrite`, `pop`); distinct from heap-backed `std.collections.ring_buf.RingBuf[T]` |
| Thread-safe shared value | `std.mem.shared_handle.{SharedHandle, WeakHandle}` | `.with(\|v\| ...)`, `.with_lock(\|mut v\| ...)`, `.downgrade()` -> `WeakHandle` (`.clone_weak()`, `.upgrade()`) |
| Thread-local shared value | `std.mem.shared_handle.LocalHandle[T]` | Non-atomic single-thread shared handle |
| One-time / lazy sync init | `std.sync.{OnceLock, LazyLock}` | Thread-safe deferred initialization |
| Scoped bump allocator | `std.mem.{ScopeArena, ByteSize}`, `std.mem.object_pool.ObjectPool`, `std.mem.maybe_uninit` | Deterministic budgeted allocation, pooling, and `MaybeUninit[T]` builtin helpers |

## 4. Derives & Contract Annotations

Use `@derive(...)` instead of hand-writing boilerplate traits:

- **Standard derives:** `PartialEq`, `Eq`, `PartialOrd`, `Ord`, `Hash`, `Clone`, `Debug`, `Display`, `Default`, `Codec`
- **Domain & layout derives:** `Json` (with `@json(...)`), `Error` (with `@error` / `@from`), `SqlRow` (with `@sql(...)`), `AnyBitPattern`, `BitwiseCopy`, `NoPadding`

```kova
@derive(PartialEq, Eq, Hash, Clone, Debug, Json)
pub struct RecordKey {
    pub tenant_id: u64,
    pub shard: u32,
}
```

Key contract annotations for library and systems boundaries:
- `@unique` — move-only resource type (pair with `impl Drop`).
- `@no_alloc` / `@no_suspend` / `@pure` — statically checked effect contracts.
- `@effects_of(cb)` — lets higher-order functions stay colorless across sync and suspending callbacks.
- `@must_use` — requires callers to handle a return value or discard explicitly.

## 5. Scoped Arenas & Arena Diagnostics

Use `ScopeArena` for request-scoped or phase-scoped temporary allocations with an explicit byte budget:

```kova
import std.mem.{ScopeArena, ArenaErr, ByteSize}

pub fn run_phase() -> i64 {
    return ScopeArena.scoped(65536, || -> i64 {
        // Temporary allocations inside this scope stay bounded and reclaim on exit.
        return 42
    })
}

pub fn with_explicit_arena() -> Result[void, ArenaErr] {
    let mut arena = ScopeArena.new("parse", ByteSize.b(262144))?
    with (mem: arena) {
        // Ambient arena-backed allocations use `arena`.
    }
    return Ok(void)
}
```

| Diagnostic | Slug | Cause & Idiomatic Fix |
| --- | --- | --- |
| `W0951` | `scope_arena_misuse` | Escaping or misusing arena-scoped storage/handles; copy POD/owned data out before scope exit. |
| `W0952` | `arena_loop_growth` | Allocating into an outer arena inside a loop without reclaiming; wrap each iteration in `arena.step(\|\| { ... })` or call `arena.reset()` / `ScopeArena.scoped(...)`. |
| `W0953` | `unbounded_ambient_arena` | Passing `ArenaMgr.unbounded()` into `with (mem: ...)`; use `ScopeArena.scoped(budget_bytes, ...)` or a budgeted `ScopeArena.new(...)`. |

## 6. Zero-Allocation Endian & Value Encodings

For wire formats, storage keys, and fixed-width hashing, use stack-resident endian structs from `std.mem` (`Le16`, `Le32`, `Le64`, `Be16`, `Be32`, `Be64`) — they wrap `[2]u8`/`[4]u8`/`[8]u8` with `@repr(.c)` and `@derive(BitwiseCopy, AnyBitPattern, NoPadding)`. Never allocate a `Bytes` buffer per element to serialize an integer.

```kova
import std.mem.{Le64, Be32}

pub fn encode_header(seq: u64, len: u32) -> ([8]u8, [4]u8) {
    return (Le64.new(seq).to_bytes(), Be32.new(len).to_bytes())
}
```

## 7. Agent Discovery & Verification Loop

Never guess a stdlib method name — query the compiler's live index in agent format first:

```sh
kova query <symbol> --format=agent
kova query --how "<problem>" --format=agent
kova query --recipe <id> --format=agent
```

### `kova query` Cheat Sheet

| Area | Command |
| --- | --- |
| Vec / HashMap | `kova query std.collections.Vec --format=agent` / `kova query std.collections.HashMap --format=agent` |
| Heap RingBuf | `kova query std.collections.ring_buf.RingBuf --format=agent` |
| ScopeArena | `kova query std.mem.scope_arena.ScopeArena --format=agent` |
| SharedHandle | `kova query std.mem.shared_handle.SharedHandle --format=agent` |
| Endian (`Le64`) | `kova query std.mem.Le64 --format=agent` |
| SIMD | `kova query std.simd --format=agent` |
| Bit ops | `kova query std.bits --format=agent` |
| Sync (`OnceLock`) | `kova query std.sync.OnceLock --format=agent` |
| Buffered I/O | `kova query std.io --format=agent` |

> **Note:** `SmallVec` (`std/collections/small_vec.kova`), inline `RingBuf[T, const N: usize]` (`std/collections/ring_buf_inline.kova`), and `std.par` (`std/par/par.kova`) are not yet indexed in `query_files`; inspect those files directly if `kova query` returns no hits.

### Standard Verification Commands

```sh
kova check <file|package> --format=agent
kova lint <file|package> --preset=agent --format=agent
kova test --sanitize=mem <file|package>
```
