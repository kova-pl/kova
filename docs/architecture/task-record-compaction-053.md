# Task Record Compaction Design (`1024B -> 768B / 512B`) — 0.5.3

- **Scope**: Tier B #5 (read-only analysis + compaction plan; no layout change in this lane)
- **Baseline**: `477dda2c8` (LP64 / 64-bit)
- **ABI Spec**: [`runtime/abi/abi_layout_spec.json`](../../runtime/abi/abi_layout_spec.json)
- **Sources**:
  - `runtime/coro/stackless.kova` (lines 83–119)
  - `runtime/native/rt_stackless_internal.h` (lines 85–155, 255–279, 395–465)
  - `runtime/native/rt_stackless_pal.c` (lines 111–149, 970–973, 1470–1493, 2021–2036)
  - `runtime/native/task_envelope.h` (lines 15–35)

## 1. Current 1,024-Byte Task Allocation Budget

Every stackless task allocation is `TASK_ALLOCATION(KOVA_T_BYTES) == 256 + 768 == 1024` bytes (exact 16 cache lines, 64-byte aligned).

### 1.1 Region 0: Kova Task Prefix (`0..255`, 256 B)

| Offset | Bytes | Field / Group | Hotness | Notes |
|---:|---:|---|---|---|
| `0..39` | 40 | `keel_timer_node_t` (`timer`) | Hot (timers) | Intrusive radix-heap node at `+0` so timer pop returns task address |
| `40..87` | 48 | Cached platform pointers (`slab`, `envelope`, `causal`, `local_slot`, `wait_op`, `wait_node`) | Cold/Redundant | 5 pointers are derivable from `view->platform` (`+32`) at compile-time constant offsets; `causal` is a nullable, lazily populated cold-state pointer (`NULL` initially at `rt_stackless_pal.c:1680`, set to `&cold->causal` on cold alloc at `:373`, cleared before free at `:402–407`) |
| `88..127` | 40 | Dispatch (`sched`, `entry`, `arg`, `handle`, `frame_head`) | Hot | `frame_head` duplicates `ctx.frame_head` (`+8`) |
| `128..159` | 32 | Execution/wait (`carrier`, `deadline`, `status`, `wait_channel`) | Hot/Warm | `status` is `_Atomic int64_t` |
| `160..207` | 48 | `keel_run_header_t` (`next_ready`, `prev_wait`, `next_wait`, `state`, flags, `obs_wait_gen`, `pin`) | Hot | Intrusive ready/wait links + atomic poll state |
| `208..231` | 24 | `reactor_timer`, `reactor_timer_slot`, `reactor_timer_extra` | Cold | Only populated when armed on reactor timer wheel |
| `232..247` | 16 | `sched_deadline_ns`, `sched_priority`, `sched_flags`, pad, `cancel_inflight` | Warm/Cold | EDF metadata + cancel guard |
| `248..255` | 8 | `mail_next` (`_Atomic uintptr_t`) | Hot | MPSC mail link |

### 1.2 Region 1: `keel_task_ctx_t` (`256..735`, 480 B payload inside 512 B aligned struct)

| Platform Offset | Ctx Offset | Bytes | Field / Group | Hotness | Notes |
|---:|---:|---:|---|---|---|
| `256..319` | `0..63` | 64 | `active_frame`, `frame_head`, `arena` (32B), `sched_task_view`, `pin_worker_tls` | Hot | Core trampoline cache line |
| `320..367` | `64..111` | 48 | `ctx_frame` (`keel_context_frame_t`) | Warm | `domain`, `mem_mgr`, `cancel_state`, `deadline_ns`, `mem_ledger` |
| `368..375` | `112..119` | 8 | `ctx_frame_ptr` | Redundant | Always `&ctx->ctx_frame` |
| `376..383` | `120..127` | 8 | `cold` (`_Atomic(keel_task_cold_t*)`) | Cold ptr | Already splits out 920 B (`isolation` 528B, `causal` 184B, `shield_cancel` 184B, `frame_cleanups`, `task_cancel_box`) |
| `384..447` | `128..191` | 64 | `envelope` (`keel_task_envelope_64b_t`, 64B aligned) | Warm/Cold | `trace_id_hi`/`trace_id_lo`/`span_id`/`retry_budget_ptr` are zero on untraced tasks |
| `448..479` | `192..223` | 32 | `scopes`, `cleanup_top`, `task_local`, `vthread_scope` | Warm | Evidence & structured scope links |
| `480..519` | `224..263` | 40 | `init_fn/arg/out` (union `park_cancel_fn/arg/deadline`), `sync_wait`, `saved_ctx` | Hot/Warm | `sync_wait` only used in `block_on` |
| `520..567` | `264..311` | 48 | `wait_status`, `wait_result`, `cancel_shield_deadline`, `canceled`, `cancel_shield_depth`, flags | Hot | Park/cancel scalars |
| `568..575` | `312..319` | 8 | `single_wait` (`sl_waitop_frame_t*`, 584B lazy) | Cold ptr | Already lazily heap-allocated |
| `576..679` | `320..423` | 104 | `wait_op` (`keel_wait_op_t`) | Cold/Warm | Only needed during blocking wait-op park (sync/channel/select) |
| `680..735` | `424..479` | 56 | `wait_node` (`keel_carrier_wait_node_t`) | Cold/Warm | Only linked while parked on a wait queue |

### 1.3 Region 2: Inline Frame + Platform Tail (`736..1023`, 288 B)

| Platform Offset | Ctx Offset | Bytes | Field / Group | Hotness | Notes |
|---:|---:|---:|---|---|---|
| `736..927` | `480..671` | 192 | `inline_frame[192]` | Hot (small tasks) | Avoids malloc for leaf frames ≤ 192 B (overlaps 32B trailing alignment pad of `keel_task_ctx_t`) |
| `928..959` | `672..703` | 32 | `inherited_cancel`, `saved_cancel`, `saved_envelope`, `bound_carrier` | Warm/Cold | `saved_cancel`/`saved_envelope` only active during execute |
| `960..983` | `704..727` | 24 | `wake_target` (16B), `tw_sleep_entry` (8B) | Hot | Generation-protected wake + timer wheel handle |
| `984..999` | `728..743` | 16 | `ctrl` (8B atomic), `slab_next` (8B) | Hot | Control word + freelist link |
| `1000..1007` | `744..751` | 8 | `wait_mode`, `ever_atomic`, `force_destroy`, `started`, `slab_owner_idx`, `slab_in_cache`, `live_linked` | Hot | Compact 1–2 B flags |
| `1008..1023` | `752..767` | 16 | `enum_refs` (4B), `live_shard` (2B), `live_pad` (2B), `live_slot_ptr` (8B) | Cold | Persistent across slab recycle (live shutdown registry) |

### 1.4 External Per-Sleep Allocation

- `sl_tw_sleep_entry_t`: **144 B** (`kova_tw_entry_t` 96B + handle/view/pool/free_next/wake_gen/detach_state/refs 48B), slab-allocated per worker timer wheel sleep.

## 2. Memory Density Projection

| Concurrent Tasks | Current `1024B` | Target `768B` (-25%) | Stretch `512B` (-50%) | Current + 144B wheel entry |
|---:|---:|---:|---:|---:|
| 100,000 | 97.7 MiB | 73.2 MiB | 48.8 MiB | 111.4 MiB |
| 1,000,000 | 976.6 MiB | 732.4 MiB | 488.3 MiB | 1,113.9 MiB |

## 3. Compaction Plan

### 3.1 Phase 1 — `1024B -> 768B` (Low Risk, Preserves 192B Inline Frame)

Total savings required: **256 B** (4 cache lines).

| Change | Saved Bytes | Mechanism / Invariant |
|---|---:|---|
| Move `wait_op` (104B) + `wait_node` (56B) into lazy `sl_waitop_frame_t` or pooled wait block | **160** | Allocated only when a task actually parks on `KEEL_SL_PARK_WAIT_OP` (simple yield/timer/reactor tasks pay 8B ptr or reuse `single_wait`). Net: `-152 B` (160B moved, 0B extra if reusing `single_wait` pointer!) |
| Drop redundant cached pointers in `sl_task_view_t`: `slab`, `envelope`, `causal`, `local_slot`, `wait_op`, `wait_node` (keep `platform` only) | **48** | C/Kova derive the 5 embedded pointers via `platform + offset` (constants generated from `abi_layout_spec.json`), and read nullable `causal` via `keel_task_ctx_causal_peek(&platform->ctx)` (atomic `ctx->cold` load + `&cold->causal` offset when non-NULL; initialized `NULL` at `rt_stackless_pal.c:1680`, populated at `:373`, cleared at `:402–407`) |
| Drop `ctx.frame_head` (duplicates `T_FRAME_HEAD`) & `ctx.ctx_frame_ptr` (always `&ctx->ctx_frame`) | **16** | Compute inline; preserves zero-copy LLDB unwinding via `active_frame->async_hdr` |
| Move `reactor_timer*` (24B) + `saved_cancel`/`saved_envelope` (16B) + `sync_wait` (8B) into cold/stack | **48** | `saved_*` live on the carrier dispatch stack frame during `sl_run`; `reactor_timer*` live in `sl_tw_sleep_entry_t` or cold struct |
| **Total gross savings** | **272** | Exceeds 256 B target with **16 B headroom** while keeping the full 192 B `inline_frame`! |

### 3.2 Phase 2 — `768B -> 512B` (Stretch, Requires Telemetry First)

Additional savings required beyond 768B: **256 B**.

1. **Shrink or externalize `inline_frame`** (`192B -> 64B` or `0B`): saves **128–192 B**. Gate this strictly on `inline_frame_hits / (inline_frame_hits + inline_frame_misses)` and frame-size histogram telemetry!
2. **Externalize `keel_task_envelope_64b_t` on untraced tasks** (`64B -> 8B` pointer): saves **56 B** when tracing/retry budgets are disabled.
3. **Move `keel_task_ctx_t.arena` (32B) and `live_slot_ptr`/`enum_refs` (16B)** into cold/side-table structures: saves **48 B**.
4. **Total additional savings**: **232–296 B** -> fits **512 B** (8 cache lines, 64B aligned).

### 3.3 Critical Invariants & Risks

- **64-byte alignment**: `keel_task_envelope_64b_t` requires 64-byte alignment inside the allocation (`_Alignas(64)`). Compacted records must keep total size a multiple of 64 B (`768`, `512`).
- **Live registry shutdown race** (Audit §1.3): `live_linked`, `enum_refs`, `live_shard`, `live_slot_ptr` persist across slab recycle. Moving them to a side table indexed by slab slot would actually *simplify* quiescence guarantees.
- **Inline frame vs malloc pressure**: Removing `inline_frame[192]` before measuring frame-size distributions could turn zero-malloc micro-tasks into 1 malloc/task.
- **Observability ABI**: `scripts/gen_abi_layouts.py --check` enforces synchronized Kova/C offsets during every compaction step.

## 4. Existing Compile-Time & Runtime Instrumentation

`kova_sl_slab_stats_t` (`runtime/native/rt_stackless_internal.h:255–279`) and `kova_sl_slab_stats_read()` (`runtime/native/rt_stackless_pal.c:1470–1493`) already expose:

- `sizeof_task_ctx` (`512`), `sizeof_task_cold` (`920`), `sizeof_wait_frame` (`584`), `sizeof_task_platform` (`768`), `task_alloc_bytes` (`1024`)
- `inline_frame_hits`, `inline_frame_misses`, `inline_frame_frees`
- `cold_allocs`, `cold_frees`, `wait_frame_allocs`, `wait_frame_frees`
- `task_slab_hits`, `task_slab_misses`, `task_slab_local_frees`, `task_slab_remote_frees`

### Recommended Next Step (0.5.3 Entry Gate)

Before mutating `sl_task_platform_t`, collect `kova_sl_slab_stats_t` across representative HTTP, channel ping-pong, and timer-burst workloads to record:
1. Inline frame hit rate and p50/p90/p99 frame size distribution.
2. Percentage of tasks that ever allocate `keel_task_cold_t` or `sl_waitop_frame_t`.
3. Fraction of tasks that ever arm `reactor_timer*` or carry non-zero `keel_task_envelope_64b_t` trace IDs.
