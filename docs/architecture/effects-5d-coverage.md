# 5D Core Effects & Whole-Call-Graph SCC Coverage Specification

This document records the exact, empirically verified compile-time semantics,
diagnostic boundaries, and explicit blind spots of Kova's 5-dimensional effect
lattice (`compiler/kova_hir_effects.kova` and `propagate_suspend_effects` in
`compiler/kova_hir_check.kova`). Every claim below is backed by executable
positive and negative conformance tests in
[test_effects_core_5d_scc.py](../../tests/cli/test_effects_core_5d_scc.py).

## 1. The Five Independent Effect Dimensions (`KOV-1854`)

| Dimension | Negative Guarantee | Positive Marker | Diagnostic Code | Static Scope |
| --- | --- | --- | --- | --- |
| I/O | `@no_io` | `@io` | `E0238` | External I/O (`println`/`eprintln`, clocks/RNG, `context.{io,clock,rng,fs,net}`, `select`/`suspend`, `spawn`, unknown/IO FFI, `@io` functions, unconstrained callbacks/traits) |
| Global State Mutation | `@pure` (`NO_IO ∩ NO_GLOBAL_MUT`) | `@mut_global` | `E0209` | Everything in I/O **plus** mutable/TLS globals (`let mut` at module scope), `UnsafeCell.{set,get_mut,swap,replace}`, `@mut_global` functions, task-local FFI, unconstrained FFI/callbacks/traits |
| Heap Allocation | `@no_alloc` | *(inferred `HIR_EFF_MAY_ALLOC`)* | `E0219` | `new`, `String` `+`/`+=`, `f"..."` interpolation, `Vec.push`/`Vec.with_capacity`/`Bytes.with_capacity`/`Buf.push_str`, escaping capturing closures, allocating `Drop` impls, `select`, `spawn`, unknown/alloc FFI, unconstrained callbacks/traits |
| Cooperative Suspension | `@no_suspend` | *(inferred `HIR_EFF_MAY_SUSPEND`)* | `E0971` | `select`, `yield`/`sleep`/`sleep_ms`/`recv`/`send`/`suspend`/`tick_ns`, `spawn`, `Mutex.lock`/`Mutex.with_lock`, coroutine runtime externs (`*_coro_yield`, `*_io_reactor_sleep_ns`, `*_sync_chan_{send,recv}`, `*_vthread_{join,scope_join}`), unconstrained callbacks/`dyn` traits |
| Panic / Trap | `@no_panic` | *(inferred `HIR_EFF_MAY_PANIC`)* | `E0239` | Explicit trap/panic builtins (`builtin.panic`, `trap`, `builtin.unreachable`, `assert`, `assert_msg`, `assert_eq`), `abort`/panic FFI, unknown FFI without `@no_panic`, `Vec.index_get`, unconstrained callbacks/traits |

### Independence & Lattice Rules

- **Strict implication**: `@pure` implies `@no_io` (`NO_IO ∩ NO_GLOBAL_MUT`). No other dimension implies another.
- **No cross-dimension silencing**: Relaxing one guarantee on a function (for example, dropping `@no_alloc` or `@pure`) **never** silences a violation on any remaining independent guarantee (`@no_io`, `@no_alloc`, `@no_suspend`, `@no_panic`).
- **Simultaneous diagnostics**: A function violating multiple independent guarantees emits one diagnostic per violated dimension, each pointing to the first violating call site or expression for that dimension.

## 2. Whole-Call-Graph SCC Convergence & Incrementality (`KOV-1856`)

- **Fixed-point algorithm**: Both `eff_propagate_dim` (reverse-CSR backward reachability) and `propagate_suspend_effects` compute the exact least fixed point over the whole call graph, including multi-file mutual-recursion SCCs and diamond call graphs.
- **Order independence**: Reordering declarations or files in a package produces identical inferred 5D effect summaries for every node in an SCC or diamond.
- **Cold vs. incremental parity**: When the sole I/O source inside a multi-file cycle is added, every reachable caller is tainted with `E0238` and reports the SCC call chain. When that sole I/O source is subsequently removed under `KOVA_FRONTEND_CACHE=1`, the old effect is cleared cleanly (no stale sticky effect) and matches a cold build.

## 3. Purity, Mutation, and Non-Implications (`KOV-1855`)

Expressing a computation four ways clarifies the exact boundary of `@pure`:

| Mechanism | `@pure` Result | `@no_io` Result | Governed By |
| --- | --- | --- | --- |
| Local `let mut` mutation | Allowed | Allowed | Function-local stack state |
| `mut` parameter mutation (`mut x: i64`, `mut s: State`) | Allowed | Allowed | Ownership / borrow checker (`E0713`, `E0203`), independent of `@pure` |
| Mutable global write (`let mut G: i64 = 0; G = ...`) | **Rejected (`E0209`)** | Allowed | `NO_GLOBAL_MUT` dimension |
| External I/O (`println(...)`, `@io fn`) | **Rejected (`E0209`)** | **Rejected (`E0238`)** | `NO_IO` dimension (subsumed by `@pure`) |

### What `@pure` Explicitly Does NOT Imply

1. **NOT `@no_alloc`**: A `@pure` function may allocate on the heap (e.g., `String` concatenation, `f"..."` interpolation, `Vec.push`).
2. **NOT `@no_panic`**: A `@pure` function may trap/panic (e.g., `assert`, `builtin.panic`).
3. **NOT bitwise/cross-run determinism**: `@pure` forbids external I/O and mutable global state, but does not prohibit non-deterministic observable artifacts that bypass I/O/globals (such as raw stack/heap pointer addresses via `builtin.addr` or floating-point reassociation). Determinism requires explicit deterministic capabilities (`with (clock: ..., rng: ...)`).

## 4. Allocation Effects vs. Runtime Counters & `@budget` (`KOV-1857`)

| Pattern | Static `@no_alloc` (`E0219`) | Runtime Allocation Counter | Notes |
| --- | --- | --- | --- |
| Empty containers (`Vec[T].new()`, `Buf.new()`) | **Allowed** | `0` allocs | Zero backing allocation until growth |
| Capacity growth (`Vec.push`, `Vec.with_capacity`, `String` `+`/`+=`) | **Rejected (`E0219`)** | `0` if pre-reserved / untaken branch, `>= 1` on growth | Static analysis is path-insensitive; a zero-alloc runtime run **never** satisfies `@no_alloc` |
| Formatting (`Buf.push_str`, `Buf.finish`, `f"..."` interpolation) | **Rejected (`E0219`)** | `>= 1` on non-empty output | First allocating site reported with exact `file:line` |
| Error payloads (`Err("literal")` vs. `Err(f"code={n}")`) | Static literal **Allowed**; formatted payload **Rejected (`E0219`)** | Matches payload construction | Recoverable `Result` itself does not allocate |
| Capturing closures (local non-escaping vs. escaping `return move \|x\| x + k` / HOF escape) | Non-escaping **Allowed**; escaping capture **Rejected (`E0219`)** | `0` vs. `1` heap env allocation | `eff_closure_may_escape` mirrors PIR heap-env lowering 1:1 |

### Static `@no_alloc` vs. Runtime `@budget`

- **`@no_alloc`** is a compile-time effect contract (`E0219`). It rejects any function with a statically reachable potentially allocating path—even inside an untaken branch (`if flag { v.push(1) }` when invoked with `flag = false`) or after pre-reservation (`Vec.with_capacity` followed by `v.push`).
- **`@budget(max_heap_allocs: N)`** (`N > 0`) enforces a runtime allocation budget (trapping at runtime when the allocation counter exceeds `N`), while `@budget(max_heap_allocs: 0)` enforces a compile-time zero-allocation check (`E0290`) on functions and a runtime zero-allocation gate on `@test` harness functions.
- **First allocating call site**: When a `@no_alloc` function contains multiple potentially allocating operations or calls, `E0219` reports the **first** potentially allocating site in source order with its exact `file:line` location and call chain.

## 5. Suspension Effects vs. Blocking OS/FFI Calls (`KOV-1858`)

| Pattern | Static `@no_suspend` (`E0971`) | Classification |
| --- | --- | --- |
| Direct suspension (`select`, `yield()`, `sleep()`, `suspend()`) | **Rejected (`E0971`)** | Language-level cooperative suspension |
| Transitive wrapper & SCC chains (`outer -> mid -> wait -> select`) | **Rejected (`E0971`)** | Reports **first** suspending path and exact `file:line` |
| Lock-held cooperative mutex (`Mutex.lock`, `Mutex.with_lock`) | **Rejected (`E0971`)** | `Mutex.lock` cooperatively yields on contention |
| Lock-held callback contract (`fn with_spin(cb: @no_suspend fn() -> i64)`) | Rejects suspending callbacks (`E0971`); accepts non-suspending control | Same-signature non-suspending controls compile and execute cleanly |
| Blocking OS/C FFI (`extern "C" fn read(...)`, `usleep(...)`) | **Allowed under `@no_suspend`** (rejected by `@no_io`/`@pure`/`@no_panic`/`@no_alloc` unless explicitly annotated) | **Honest boundary**: OS-thread blocking FFI does **not** yield the Kova coroutine stack/carrier. `@no_suspend` guarantees absence of Kova cooperative suspension points, **not** absence of OS thread blocking; blocking FFI should be isolated via `TaskMgr.offload_cpu` or `@no_io` boundaries. |

## 6. `@no_panic` Coverage & Honest Blind-Spot Table (`KOV-1859`)

Every supported `@no_panic` violation emits `E0239` with the exact `file:line` of
the first panicking expression or call site and the full call chain. Unmodeled
runtime traps are documented explicitly as **blind spots** rather than falsely
claimed as proved.

| Failure / Termination Source | `@no_panic` Status | Exact Behavior / Rationale |
| --- | --- | --- |
| `builtin.panic(...)` | **Modeled (`E0239`)** | Direct & transitive; exact `file:line` reported |
| `trap()` | **Modeled (`E0239`)** | Direct & transitive; exact `file:line` reported |
| `builtin.unreachable()` | **Modeled (`E0239`)** | Direct & transitive; exact `file:line` reported |
| `assert` / `assert_msg` / `assert_eq` | **Modeled (`E0239`)** | Direct & transitive (also catches stdlib `Vec.index_get`, `Vec.with_capacity`, `Buf.push_str` OOM asserts); exact `file:line` reported |
| `Option`/`Result` manual unwrap helper (`match opt { None => builtin.panic(...) }`) | **Modeled (`E0239`)** | Kova intentionally omits built-in panicking `.unwrap()`/`.expect()` methods on `Option`/`Result`; user-written trapping unwrap helpers propagate `HIR_EFF_MAY_PANIC` transitively |
| `Vec.index_get(i)` | **Modeled (`E0239`)** | Calls `assert_msg` internally; propagated across `PkgExports` |
| Known panicking FFI (`abort`, `*_panic`, `*_abort`, `*_trap`, `*_assert_fail`) | **Modeled (`E0239`)** | Rejected even if dishonestly annotated `@no_panic extern "C"` |
| Unknown `extern "C"` FFI (unannotated) | **Modeled (`E0239`)** | Conservatively treated as `may_panic` unless annotated `@no_panic` (or in known pure-math / non-alloc intrinsic / allocator allowlist) |
| Dishonest `@no_panic` on Kova callee | **Modeled (`E0239`)** | Compiler NEVER skips checking via annotations or external certificates; both callee and caller fail `E0239` |
| Recoverable `Result[T, E]` / `?` / `catch` / `Option` / `??` | **Allowed (NOT a trap)** | Recoverable error propagation never marks `may_panic` |
| Integer division / remainder (`a / b`, `a % b`, `INT_MIN / -1`) | **BLIND SPOT (Unmodeled)** | Runtime trap when `b == 0` or signed overflow (`i64::MIN / -1`), but **not** statically rejected by `@no_panic` today (non-zero divisor refinement is checked by `kova verify` / SMT contracts, not the HIR effect pass). Use guarded division (`if b == 0 { return None }`) or checked helpers. |
| Raw slice / array indexing (`xs[i]`, `arr[i]`) | **BLIND SPOT (Unmodeled)** | Runtime bounds-check trap on out-of-bounds `i`, but **not** statically rejected by `@no_panic` today (unlike `Vec.index_get(i)`, which IS rejected via `assert_msg`). Use `.get(i)` / `slice.get(i)` / bounds-checked loops or `kova verify`. |
| Checked integer arithmetic overflow (`+`, `-`, `*` in checked builds) | **BLIND SPOT (Unmodeled)** | Arithmetic overflow traps are not modeled by HIR `@no_panic`; use `wrapping_*`, `saturating_*`, or `checked_*` when overflow must be statically impossible. |
| Stack overflow / OS OOM / external signals (`SIGSEGV`, `SIGKILL`) | **Out of Scope (Termination Boundary)** | Asynchronous hardware/OS faults and unbounded recursion stack exhaustion are outside `@no_panic`; use `@budget(max_stack_bytes: B)` for bounded stack frames. |
| Trusted `@no_panic extern "C"` (non-`abort` symbol) | **Trust Boundary** | Explicit FFI signature promise is trusted for non-denylisted foreign symbols because foreign object code is opaque to HIR analysis. |
