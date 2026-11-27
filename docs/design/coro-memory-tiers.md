# Keel 4-Tier Coroutine & Connection Memory Architecture

> **Status**: Architecture Specification (Aligned with [Keel v1.0 Modal Kernel Spec](v1-modal-kernel.md))
> **Scope**: Runtime (`src/runtime/`), Standard Library HTTP (`std/http/http.keel`), Compiler Lowering (`LlvmStacklessPass`)
> **Target**: Scale Keel from ~75 KiB / parked connection down to sub-KiB per-task resident memory without sacrificing colorless ergonomics, C FFI safety, or `< 1s` incremental Debug builds.
> **v1.0 Alignment Note**: On Linux at 100k+ connections, individual `mmap` + `mprotect` guard pages per coroutine risk hitting `vm.max_map_count` (`65530`); Tier 3/4 and slab-backed 16–32 KiB stack pools paired with C FFI `systemstack` switching directly mitigate VMA exhaustion. See §5.6 for the v1.0 `cleanup_top` update replacing the transitional v0.2 `siglongjmp` / `E0220` restriction.

---

## 1. Problem Breakdown (Real Code Audit)

On Apple Silicon (16 KiB hardware page size), baseline B3 keep-alive benchmarks exhibit **~75 KiB+ of resident physical memory (RSS) per parked/idle connection**. Auditing the runtime and standard library reveals three compounding root causes:

1. **Inline 16 KiB Wire Buffer (`src/runtime/rt_http_tls.c`)**:
   `http_wire_t` embeds `char inline_data[HTTP_BUFFER_SIZE];` (`HTTP_BUFFER_SIZE = 16384`) directly inside the heap-allocated connection struct. Every accepted connection immediately dirties at least one full 16 KiB page (plus struct metadata spillover across a second page) even when the socket is completely idle between keep-alive requests.
2. **Eager 64 KiB+ Arena Held Across Idle Wait (`std/http/http.keel`)**:
   In `http_serve_exchange(conn, handler, state)`, the server eagerly allocates a request arena **before** waiting for the next request:
   ```keel
   let arena = ArenaMgr.create(max_body_bytes() * 3 + 65536)
   defer arena.destroy()
   with (mem: arena) {
       let next = conn.next_request() catch |_| { return false }
       ...
   }
   ```
   While a keep-alive connection sits idle in `conn.next_request()`, the 64 KiB+ chunk acquired from `global_chunks` (`keel_chunk_pool_acquire_64k` in `src/runtime/rt_mem.c`) remains pinned and faulted for the entire idle duration.
3. **512 KiB Stackful Coroutine Stacks & OS Page Faulting (`include/keel/runtime/rt_coro.h`, `src/runtime/rt_stack.c`)**:
   Each stackful coroutine (`keel_exec_rec_t`) is backed by a `keel_stack_t` mapped with `KEEL_CORO_STACK_SIZE` (`512 KiB`) + 1 guard page (`mprotect(..., PROT_NONE)`). Although `mmap` reserves virtual address space lazily, any call path (TLS handshake, HTTP header parsing, or user handler) that touches 1–3 stack pages faults **16–48 KiB** of physical RAM per parked coroutine on Apple Silicon. Those pages remain dirty and resident while the coroutine is parked in `KEEL_CARRIER_PARKED`.

| Component | Baseline Allocation / Fault | Resident Cost on Apple Silicon (16 KiB pages) |
| :--- | :--- | :--- |
| `http_wire_t` | `inline_data[16384]` + header fields | ~16–32 KiB |
| `http_serve_exchange` | Eager `ArenaMgr.create(max_body_bytes() * 3 + 65536)` | ~16–64 KiB (1st chunk touched) |
| `keel_stack_t` | `KEEL_CORO_STACK_SIZE` (512 KiB `mmap`) | ~16–48 KiB (touched stack pages) |
| **Total (B3 Baseline)** | **Per parked keep-alive connection** | **~75 KiB / connection** |

---

## 2. Tier 1 (方案一) — Resource & Wait Decoupling + Buffer/Arena Pooling

Tier 1 eliminates idle connection memory bloat purely through lifecycle decoupling and pooling, with **zero changes to coroutine scheduling or compiler codegen**.

### 2.1 Slim `http_wire_t` (~160 B Idle) & Pooled 16 KiB Read Buffers
- **Remove `inline_data[HTTP_BUFFER_SIZE]`** from `http_wire_t` (`src/runtime/rt_http_tls.c`). Idle `http_wire_t` shrinks to ~160 bytes (`fd`, `tls`, `tcp_writer`, `peer`, state flags, and `data`/`start`/`end`/`capacity` pointers).
- **Readiness-Gated Buffer Borrow**: Maintain a lock-free / sharded pool of 16 KiB read buffers. A buffer is borrowed **only after** socket readiness is signaled (or when unread buffered bytes exist) and is **returned immediately in `take()`** once the request frame is consumed or the connection goes idle.

### 2.2 `wait_readable()` Before `ArenaMgr.create`
Decouple waiting for socket readability from allocating the per-request arena:
1. Introduce `keel_http_wire_wait_readable(handle)` in `src/runtime/rt_http_tls.c` and expose `HttpKeepAliveConn.wait_readable()` in `std/http/http.keel`.
2. Update `http_serve_exchange()` to wait for socket readability **before** creating the `ArenaMgr`:
   ```keel
   // Wait while holding ~160 B http_wire_t and 0 B arena:
   if !(conn.wait_readable() catch |_| { return false }) {
       return false
   }
   // Only allocate the 64 KiB+ arena once bytes are ready to parse:
   let arena = ArenaMgr.create(max_body_bytes() * 3 + 65536)
   defer arena.destroy()
   with (mem: arena) {
       let next = conn.next_request() catch |_| { return false }
       ...
   }
   ```

### 2.3 Idle Chunk Pool Reclamation (`keel_chunk_pool_reclaim_idle()`)
- In `src/runtime/rt_mem.c`, add `keel_chunk_pool_reclaim_idle()` to purge excess cached 64 KiB chunks in `global_chunks` (and TLS `arena_caches`) via `madvise(..., MADV_FREE)` / `MADV_DONTNEED` or `munmap` when idle concurrency drops after a traffic burst.
- **Result**: Idle keep-alive connections hold **~160 B** of wire state + **0 B** of read buffer + **0 B** of request arena.

---

### Native runtime defaults

The HTTP server waits for readability before borrowing a wire buffer and allocating a request arena. Optimized native builds use the Tier 4 stackless ABI where the compiler can lower a task. Other tasks use regular guarded stacks.

- Set `KEEL_STACK_RECLAIM_WATERMARK` to a nonnegative decimal integer to enable below-SP reclaim when a private stack parks and cached-stack reclaim at that watermark. `0` advises every stack returned to the cache. With the setting absent, idle stacks can still be reclaimed through the explicit pool API.
- Set `KEEL_CORO_FREEZE=1` to enable Tier 3 on supported non-ASan POSIX targets. If Tier 2 is also enabled, Tier 3 handles shared execution stacks and Tier 2 can still reclaim private stacks.
- Set `KEEL_STACK_SLAB=1` to opt into slab stacks on POSIX. An explicit nonzero stack-size override takes precedence, followed by `KEEL_STACK_SLAB`, then the legacy `KEEL_CORO_SLAB_STACKS` alias. Slab selection takes precedence over Tier 2 and Tier 3 and reports conflicting requests. Use the explicit idle reclaim API to reclaim whole idle slabs.
- Set `KEEL_IO_URING=1` to request Linux io_uring for positional file I/O. The runtime uses epoll by default and falls back to it when the kernel or sandbox lacks the required support. Socket readiness uses the separate reactor.

## 3. Tier 2 (方案二) — Below-SP & Idle Physical-Page Reclaim (`madvise`)

Tier 2 targets the resident physical pages of parked stackful coroutines without changing the 512 KiB virtual address model or breaking any C FFI pointers.

### 3.1 `keel_stack_reclaim_below_sp(stack, sp)`
When a stackful coroutine parks (or returns from a deep call stack to a shallow idle loop such as `wait_readable()`), all stack memory **strictly below the current stack pointer `sp`** is architecturally dead (beyond the ABI redzone).

```text
High Address  +-------------------------------+ <- stack->base + stack->bytes (top)
              |  Active / Live Stack Frames   |   [sp .. top]  (PRESERVED)
              +-------------------------------+ <- sp (stack pointer at park)
              |  ABI Redzone / Partial Page   |   [reclaim_end .. sp] (PRESERVED)
              +-------------------------------+ <- reclaim_end = page_floor(sp - redzone)
              |  Dead Stack Pages             |
              |  (reclaimed via madvise)      |   [base + guard .. reclaim_end)
              +-------------------------------+ <- stack->base + stack->guard
Low Address   |  Guard Page (PROT_NONE)       |   [stack->base .. base + guard)
              +-------------------------------+ <- stack->base
```

- **Algorithm**:
  1. Compute `reclaim_start = (char*)stack->base + stack->guard`.
  2. Compute `reclaim_end = page_floor((uintptr_t)sp - KEEL_STACK_REDZONE_BYTES)` aligned down to the OS page boundary (`16 KiB` on Apple Silicon, `4 KiB` on x86_64/Linux).
  3. If `reclaim_end > reclaim_start`, issue `madvise(reclaim_start, reclaim_end - reclaim_start, MADV_FREE)` (macOS/BSD) or `MADV_DONTNEED` (Linux).
- **100% C FFI Safe**:
  - Every live frame and every valid stack-allocated pointer referenced by C FFI or `keel_exec_rec_t` lies in `[sp .. top]`, which is **never touched**.
  - On wake, if the coroutine recurses deeper again, the OS lazily re-faults zeroed pages on demand.
  - Combined with Tier 1, a parked connection sitting in a shallow `wait_readable()` frame holds only **1 live stack page (16 KiB on Apple Silicon, 4 KiB on x86_64)** instead of 32–48 KiB+ of historical stack high-water mark.

---

## 4. Tier 3 (方案三) — Home-Worker Fixed-VA Safe-Point Stack Freeze/Thaw Pool (Java Loom Style)

To break past the OS hardware page-size floor (16 KiB per parked coroutine on Apple Silicon) while remaining **stackful** and **C FFI compatible**, Tier 3 introduces a **Home-Worker Fixed-VA Safe-Point Stack Freeze/Thaw Pool**.

### 4.1 Core Insight: Zero Pointer Relocation via Fixed-VA `S_w`
In general stack-copying runtimes, moving a stack to a different virtual address invalidates interior pointers (e.g., `&local_var` passed to a callee or C struct). Tier 3 eliminates pointer relocation **by construction**:

- **Invariant 1 (One Fixed-VA Stack per Worker)**: Each scheduler worker $w$ owns **exactly one** dedicated virtual address stack `shared_stack` ($S_w$, 512 KiB `mmap`). A coroutine $C$ running on worker $w$ executes directly on $S_w$.
- **Invariant 2 (Home-Worker Affinity for Frozen Coroutines)**: When $C$ freezes its live stack slice $[sp - \text{redzone} \dots \text{top}]$ out of $S_w$ into a compact heap buffer (`frozen_buf`), it is bound to **home worker $w$**.
- **Invariant 3 (Non-Stealable `frozen_ready` Queue)**: When $C$ is woken, it is enqueued onto worker $w$'s **non-stealable** `frozen_ready` queue. Only worker $w$ may thaw $C$—copying `frozen_buf` back to the **exact byte-for-byte virtual addresses** in $S_w$. Because every stack frame returns to its identical VA, **zero pointer relocation or stack-map scanning is required**.

### 4.2 Heap-Resident Wait Operations (`inline_wait_op` / `inline_wait_node`)
If a coroutine parks on a channel, mutex, or timer, external threads must never hold pointers into $S_w$ while $C$ is frozen (because $S_w$ will be reused by other coroutines on worker $w$).
- **Solution**: Embed `inline_wait_op` and `inline_wait_node` directly inside the heap-allocated `keel_exec_rec_t` (alongside `park_target`).
- Wait queues (`rt_sync.c`, timers, epoll/kqueue) link exclusively to `&rec->inline_wait_node` on the heap—**never** to stack-allocated wait nodes. Consequently, while $C$ is parked and frozen, **zero external pointers reference $S_w$**.

### 4.3 Race-Free Freeze/Thaw State Machine
Tier 3 reuses `keel_carrier_phase_t` (`src/runtime/rt_carrier.c`) to guarantee race-free parking and freezing:

1. **Arm**: `rec->phase` transitions `KEEL_CARRIER_RUNNING` $\rightarrow$ `KEEL_CARRIER_PARKING`. The wait operation registers `&rec->inline_wait_node` (heap-resident).
2. **Switch to Scheduler**: `carrier_park()` switches off $S_w$ onto worker $w$'s scheduler context.
3. **Freeze (under `rec->gate`)**:
   - Worker $w$ inspects `rec` after context switch. If `rec` is freeze-eligible and `rec->pending_wake` is false:
   - `memcpy` the live slice `[sp - redzone .. top]` (typically **512 B – 2 KiB** for an idle `wait_readable()` loop) into a compact heap allocation `rec->frozen_buf`.
   - Transition `rec->phase` $\rightarrow$ `KEEL_CARRIER_PARKED`.
   - $S_w$ is now completely free for worker $w$ to run the next coroutine.
4. **Wake & Thaw**:
   - A waker atomically sets `pending_wake` / transitions `KEEL_CARRIER_PARKED` $\rightarrow$ `KEEL_CARRIER_READY` and pushes `rec` to home worker $w$'s non-stealable `frozen_ready` queue.
   - Worker $w$ pops `rec`, `memcpy`s `rec->frozen_buf` back to the exact same VA range `[sp - redzone .. top]` in $S_w$, frees `rec->frozen_buf`, and resumes `rec`.

### 4.4 Zero-Copy Mid-Flight `pin_freeze` Promotion
Certain operations cannot safely freeze onto a shared stack:
- **`select` across multiple waitables** where stack-local state or multi-arm registration is active.
- **Active C FFI callbacks** (where C code may have stashed a pointer to a stack local in a global/heap structure).
- **Transitional v0.2 `siglongjmp` trap boundaries** (`rec->isolation.isolation_top != NULL`, which v0.2 `carrier_park` guards until migrated to v1.0 fiber-level intrusive `cleanup_top` + userland register restore; see §5.6).

For these cases, Tier 3 supports **zero-copy mid-flight `pin_freeze` promotion**:
- Instead of copying $S_w$ out, `rec` **takes ownership of $S_w$** as its own pinned private stack (zero `memcpy`), and worker $w$ immediately grabs a fresh `shared_stack` $S'_w$ from the stack pool.
- Once the C callback or `select` completes and returns to a safe point, `rec` can either remain pinned or be reclaimed back to the pool on completion.

---

## 5. Tier 4 (方案四) — Colorless Automatic Stackless Lowering (Debug=Stackful, Release=Auto-Stackless)

Tier 4 eliminates stack buffers altogether for pure-Keel async call paths by lowering suspendable functions into **LLVM switched-resume coroutines**—while keeping the language **100% colorless** (no `async`/`await` keywords).

### 5.1 Dual-Mode Philosophy: Debug = Stackful, Release = Auto-Stackless
| Build Profile | Default `--coro-mode` | Rationale |
| :--- | :--- | :--- |
| **Debug (`-O0` / default)** | `stackful` | Preserves **< 1s incremental compilation** across 500-package monorepos (no whole-program call-graph pass) and provides **100% native LLDB/DWARF stack traces** with zero state-machine obfuscation. |
| **Release (`-O2` / `-O3`)** | `auto` (Auto-Stackless) | Runs whole-program call-graph suspendability inference + `LlvmStacklessPass` (LLVM 23 switched-resume `CoroSplit`), shrinking parked task state to exact live-variable frames. |
| **Explicit Override** | `--coro-mode=stackful\|stackless\|auto` | Enables deterministic CI dual-mode parity testing and targeted profiling. |

### 5.2 Whole-Program Suspendability Inference & `LlvmStacklessPass`
1. **Call-Graph Suspendability Inference**: Starting from runtime yield/park intrinsics (`carrier_park`, channel/socket/timer waits), a fixed-point analysis propagates `may_suspend` transitively across the call graph. Functions that never reach a suspend point remain plain synchronous functions with **zero coroutine overhead**.
2. **LLVM 23 Switched-Resume `CoroSplit` Lowering**: Functions marked `may_suspend` are lowered with `@llvm.coro.id`, `@llvm.coro.begin`, `@llvm.coro.suspend`, and `@llvm.coro.end`, and split by LLVM 23's `CoroSplit` pass into a ramp function + resume/destroy state machine.

### 5.3 Per-Task Segmented Bump Frame Slab (`keel_async_slab_t`)
Calling `malloc`/`free` for every nested async frame on every call would destroy throughput. Instead, Tier 4 uses a **Swift-style Per-Task Segmented Bump Frame Slab**:
- Each stackless task owns a `keel_async_slab_t` starting with a **512 B initial inline/slab segment**.
- Child async calls bump-allocate their coroutine frame from the task's current slab segment in $O(1)$ pointer arithmetic (and pop in LIFO order on return).
- If a deep call chain exceeds the current segment, a new segment is linked; total slab growth is capped at **512 KiB** (matching `KEEL_CORO_STACK_SIZE`), triggering a deterministic **Trap** on overflow—preserving exact parity with stackful stack-overflow semantics.

### 5.4 Logical Async Backtrace Chain (`keel_async_frame_hdr_t`)
Because stackless frames live in `keel_async_slab_t` rather than a contiguous OS call stack, a 16-byte **`keel_async_frame_hdr_t`** header is placed at the start of every lowered coroutine frame:
- Stores the parent frame pointer (`parent`) and frame resume/metadata descriptor (`meta`), forming an intrusive singly-linked **logical async backtrace chain**.
- On panic/trap or profiler sampling, the runtime walks `keel_async_frame_hdr_t` in $O(\text{depth})$ to reconstruct the full logical call stack across suspended frames.

### 5.5 Multi-Level & Recursive Async Child-Polling
- When a stackless function $A$ calls another `may_suspend` function $B$ (including mutually or directly recursive calls), $A$ allocates $B$'s frame from `keel_async_slab_t` and suspends waiting on $B$'s completion.
- On I/O readiness, the scheduler resumes the leaf frame directly (or bubbles completion up the `parent` chain via tail-resumption), avoiding $O(\text{depth})$ trampolining on every wake.

### 5.6 Trap Isolation & Suspension: From v0.2 `E0220` to v1.0 Fiber-Level `cleanup_top`
- **v0.2 Transitional Implementation (`siglongjmp` + `E0220`)**: In the v0.2 C runtime, trap isolation temporarily relies on OS-stack-anchored `siglongjmp` (`rec->isolation.isolation_top != NULL`), which cannot survive coroutine suspension or carrier migration and previously forced a compile-time `@no_suspend` restriction (`E0220`) on `with (err: ...)` blocks.
- **v1.0 Target Contract ([`v1-modal-kernel.md`](v1-modal-kernel.md) R1, R6 & R7)**:
  - `siglongjmp` is **replaced** by a **fiber-level intrusive stack cleanup chain (`cleanup_top`) + userland register restore**, keeping LLVM functions `NoUnwind` (zero DWARF landing-pad overhead, preserving `< 1s` incremental Debug builds) while executing all `defer` / `errdefer` / `using` / `TaskScope.join()` cleanups deterministically.
  - Because `cleanup_top` and `LocalMut` island pins live on the **logical fiber** (`keel_exec_rec_t`) rather than a pinned OS thread stack, **ordinary coroutine I/O suspension and carrier migration are fully allowed** inside both `m.with_mut(...)` and `std.err.isolate(...)` (only `ErrorManager.decide` itself remains `@no_suspend`).
  - Under Tier 4 auto-stackless lowering, `cleanup_top` links seamlessly with `keel_async_frame_hdr_t` frames, removing the legacy `E0220` restriction once the v1.0 runtime migration completes.

### 5.7 Hybrid Stackful Fallback & CI Dual-Mode Parity
Not all calls can be lowered to stackless state machines:
- **C FFI calls** (opaque native stack frames),
- **`select` constructs** with complex multi-waiter state,
- **Unknown `dyn Trait` / indirect function pointers** not proven non-suspending.

When a `may_suspend` path crosses any of these boundaries, the compiler/runtime transparently routes execution through the **hybrid stackful fallback** (Tier 3/Tier 2 stackful carrier).

```mermaid
flowchart TD
    A["Call Site in Keel Function"] --> B{"Build Mode?"}
    B -- "Debug (-O0) or --coro-mode=stackful" --> C["Stackful Carrier (Tier 1 + Tier 2/3)"]
    B -- "Release (-O2/-O3) or --coro-mode=stackless" --> D{"Call-Graph Inference: may_suspend?"}
    D -- "No (Sync Leaf)" --> E["Plain Native Call (Zero Coro Overhead)"]
    D -- "Yes" --> F{"Crosses C FFI / select / Unknown dyn Trait?"}
    F -- "Yes" --> G["Hybrid Stackful Fallback (Pin / Tier 3 Shared-Stack)"]
    F -- "No" --> H["LlvmStacklessPass (LLVM 23 CoroSplit)"]
    H --> I["Bump-Alloc Frame in keel_async_slab_t (512 B init, 512 KiB Trap cap)"]
    I --> J["Link 16 B keel_async_frame_hdr_t Backtrace Chain"]
    J --> K["Suspend / Resume on Home Worker"]
```

- **CI Dual-Mode Parity**: Every test suite in CI is validated under both `--coro-mode=stackful` and `--coro-mode=stackless` to guarantee identical observable semantics, trap behavior, and memory-manager accounting.

---

## 6. Comparison Matrix & Selection Guide

| Dimension | Baseline (B3) | Tier 1 (Decouple + Pool) | Tier 2 (`madvise` Reclaim) | Tier 3 (Fixed-VA Freeze/Thaw) | Tier 4 (Auto-Stackless) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Parked Memory / Conn (Apple Silicon)** | ~75 KiB+ | ~16–48 KiB (stack only) | ~16 KiB (1 live page) | **~1–2 KiB** (`frozen_buf`) | **~256–512 B** (`keel_async_slab_t`) |
| **Parked Memory / Conn (x86_64 4K)** | ~40–64 KiB | ~8–16 KiB | ~4 KiB (1 live page) | **~1–2 KiB** | **~256–512 B** |
| **Implementation Complexity** | — | Low (stdlib + `rt_http_tls.c` + `rt_mem.c`) | Low (`rt_stack.c` `madvise`) | Medium-High (`rt_carrier.c` + `rt_sched.c` + `inline_wait_node`) | High (Call-graph pass + LLVM 23 `CoroSplit` + `keel_async_slab_t`) |
| **C FFI Compatibility** | 100% | 100% | 100% (frames above `sp` untouched) | 100% (via zero-copy `pin_freeze` promotion) | Hybrid fallback to stackful across C FFI |
| **Debug Build Impact (`< 1s` target)** | None | None | None | None | **Zero** (Debug stays 100% stackful) |
| **LLDB / Native Debugging** | Native | Native | Native | Native | Native in Debug; `keel_async_frame_hdr_t` chain in Release |
| **Target Workload Scale** | ~1k–10k conns | ~10k–50k conns | ~50k–150k conns | **~250k–500k conns** | **500k–1M+ conns** |

### Selection Guide
- **Always enable Tier 1 + Tier 2**: Tier 1 removes wasted `http_wire_t` and `ArenaMgr` idle allocations; Tier 2 bounds stackful RSS to 1 live page above `sp` with negligible overhead and full C FFI safety.
- **Use Tier 3 (Fixed-VA Freeze/Thaw)** when workloads are **C FFI-heavy** or run in **Debug/stackful mode** at high connection counts (100k–500k connections), where 16 KiB Apple Silicon hardware pages would otherwise dominate RSS.
- **Use Tier 4 (Auto-Stackless, default in Release `-O2`/`-O3`)** for **maximum connection density (500k–1M+ connections)** in pure-Keel services, while relying on automatic hybrid fallback whenever execution crosses C FFI, `select`, or opaque `dyn Trait` boundaries.
