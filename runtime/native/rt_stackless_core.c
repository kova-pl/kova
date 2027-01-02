/* M23 Stackless Coroutine Core: Callee-Allocated TaskFrameArena,
 * O(1) Iterative Trampoline, and Sync Dual-Entry Block-On Driver.
 * Kept strictly independent of libkova_rt_core.a so bootstrap / C99 / minimal
 * static links never pull in high-level Kova runtime park wrappers. */
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_perf_counters.h"
#include "rt_alloc_alignment.h"
#include "rt_lightlock.h"
#include "rt_stackless_internal.h"
#include "rt_execution_facts.h"
#include "rt_run_budget.h"

#include <stdlib.h>
#include <string.h>

/* ============================================================
 * 1. Callee-Allocated TaskFrameArena & Frame Header Helpers
 * ============================================================ */

static kova_frame_counters_t default_frames;
static KovaFrameOwner frame_owner;

/* A synchronous init owns its arena until guarded teardown. Keep logical
 * charges separate from physical slab usage and from other contexts that
 * share the same owner. Nested block_on calls restore the enclosing chain. */
typedef struct scoped_heap_frame {
    struct scoped_heap_frame* next;
    void* frame;
    size_t charge;
} scoped_heap_frame_t;

typedef struct slab_scope {
    struct slab_scope* outer;
    keel_task_ctx_t* ctx;
    uint64_t outstanding;
    scoped_heap_frame_t* heap_frames;
} slab_scope_t;

static KEEL_THREAD_LOCAL slab_scope_t* slab_scopes;

static slab_scope_t* slab_scope(keel_task_ctx_t* ctx) {
    for (slab_scope_t* s = slab_scopes; s; s = s->outer)
        if (s->ctx == ctx) return s;
    return NULL;
}

void kova_frame_install_owner(KovaFrameOwner resolve) {
    frame_owner = resolve;
}

static kova_frame_counters_t* frame_account(keel_task_ctx_t* ctx, uint64_t* limit) {
    *limit = 0;
    kova_frame_counters_t* owner = frame_owner ? frame_owner(ctx, limit) : NULL;
    return owner ? owner : &default_frames;
}

KovaFrameUsage kova_frame_usage(keel_task_ctx_t* ctx) {
    uint64_t limit;
    kova_frame_counters_t* c = frame_account(ctx, &limit);
    return (KovaFrameUsage){
        atomic_load_explicit(&c->frame_live, memory_order_relaxed),
        atomic_load_explicit(&c->frame_peak, memory_order_relaxed),
        atomic_load_explicit(&c->inline_live, memory_order_relaxed),
        atomic_load_explicit(&c->heap_live, memory_order_relaxed)
    };
}

static size_t frame_charge(size_t bytes) {
    return ((bytes ? bytes : 1) + 15u) & ~(size_t)15;
}

static void* frame_storage(keel_task_ctx_t* ctx, size_t bytes, uint32_t* out_flags) {
    const size_t minimum = bytes ? bytes : 1;
    const bool want_heap = !ctx || (out_flags && (*out_flags & KEEL_CORO_HDR_HEAP_FALLBACK) != 0);
    if (want_heap) {
        if (out_flags) *out_flags |= KEEL_CORO_HDR_HEAP_FALLBACK;
        void* ptr = malloc(minimum);
        if (ptr) keel_perf_record_frame_size(minimum);
        return ptr;
    }
    if (out_flags) *out_flags &= ~KEEL_CORO_HDR_HEAP_FALLBACK;
    void* inline_ptr = keel_task_ctx_inline_frame(ctx);
    if (inline_ptr && !ctx->inline_frame_in_use && minimum <= KEEL_TASK_INLINE_FRAME_BYTES &&
        (((uintptr_t)inline_ptr) & (KOVA_MALLOC_ALIGNMENT - 1u)) == 0u) {
        ctx->inline_frame_in_use = 1u;
        kova_sl_inline_frame_record(true, false);
        keel_perf_record_frame_size(minimum);
        return inline_ptr;
    }
    if (inline_ptr) {
        kova_sl_inline_frame_record(false, false);
    }
    if (ctx->arena.limit == 0 && ctx->arena.current == NULL) {
        ctx->arena.limit = KEEL_ASYNC_FRAME_LIMIT;
    }
    void* ptr = keel_async_slab_alloc(&ctx->arena, bytes);
    if (ptr) keel_perf_record_frame_size(minimum);
    return ptr;
}

void* keel_task_frame_alloc(keel_task_ctx_t* ctx, size_t bytes, uint32_t* out_flags) {
    if (bytes > SIZE_MAX - 15) return NULL;
    size_t n = frame_charge(bytes);
    uint64_t limit;
    kova_frame_counters_t* c = frame_account(ctx, &limit);
    uint64_t live = atomic_load_explicit(&c->frame_live, memory_order_relaxed);
    do {
        if (live > UINT64_MAX - n || (limit && live + n > limit)) return NULL;
    } while (!atomic_compare_exchange_weak_explicit(&c->frame_live, &live, live + n,
                                                    memory_order_relaxed, memory_order_relaxed));
    void* ptr = frame_storage(ctx, bytes, out_flags);
    if (!ptr) {
        atomic_fetch_sub_explicit(&c->frame_live, n, memory_order_relaxed);
        return NULL;
    }
    if (ptr == keel_task_ctx_inline_frame(ctx))
        atomic_fetch_add_explicit(&c->inline_live, n, memory_order_relaxed);
    else if (!ctx || (out_flags && (*out_flags & KEEL_CORO_HDR_HEAP_FALLBACK))) {
        slab_scope_t* scope = slab_scope(ctx);
        if (scope) {
            scoped_heap_frame_t* entry = malloc(sizeof(*entry));
            if (!entry) {
                free(ptr);
                atomic_fetch_sub_explicit(&c->frame_live, n, memory_order_relaxed);
                return NULL;
            }
            *entry = (scoped_heap_frame_t){scope->heap_frames, ptr, n};
            scope->heap_frames = entry;
        }
        atomic_fetch_add_explicit(&c->heap_live, n, memory_order_relaxed);
    } else {
        slab_scope_t* scope = slab_scope(ctx);
        if (scope) scope->outstanding += n;
    }
    uint64_t peak = atomic_load_explicit(&c->frame_peak, memory_order_relaxed);
    while (peak < live + n &&
           !atomic_compare_exchange_weak_explicit(&c->frame_peak, &peak, live + n,
                                                  memory_order_relaxed, memory_order_relaxed)) {}
    return ptr;
}

void keel_task_frame_free(keel_task_ctx_t* ctx, void* frame, size_t bytes, uint32_t flags) {
    if (!frame) return;
    if (ctx) {
        /* R2 P0 #2/#3: Unwind any orphaned native cleanup nodes owned by this
         * frame strictly BEFORE freeing its storage (avoids heap-UAF on
         * KEEL_CORO_HDR_HEAP_FALLBACK and prevents inner orphans from
         * obstructing outer frame task-local pops). */
        const bool cancelling = (flags & KEEL_CORO_HDR_CANCELLING) != 0u;
        keel_task_ctx_unwind_frame_cleanups(
            ctx, frame, bytes,
            cancelling ? KEEL_CLEANUP_CANCEL : KEEL_CLEANUP_NORMAL,
            !cancelling);
    }
    uint64_t limit;
    kova_frame_counters_t* c = frame_account(ctx, &limit);
    size_t n = frame_charge(bytes);
    atomic_fetch_sub_explicit(&c->frame_live, n, memory_order_relaxed);
    void* inline_ptr = keel_task_ctx_inline_frame(ctx);
    if (inline_ptr && frame == inline_ptr) {
        if (!ctx->inline_frame_in_use)
            keel_rt_fatal_trap("double free of inline coroutine frame");
        atomic_fetch_sub_explicit(&c->inline_live, n, memory_order_relaxed);
        ctx->inline_frame_in_use = 0u;
        kova_sl_inline_frame_record(true, true);
        return;
    }
    if (!ctx || (flags & KEEL_CORO_HDR_HEAP_FALLBACK) != 0) {
        slab_scope_t* scope = slab_scope(ctx);
        if (scope) {
            scoped_heap_frame_t** entry = &scope->heap_frames;
            while (*entry && (*entry)->frame != frame) entry = &(*entry)->next;
            if (*entry) {
                scoped_heap_frame_t* found = *entry;
                *entry = found->next;
                free(found);
            }
        }
        atomic_fetch_sub_explicit(&c->heap_live, n, memory_order_relaxed);
        free(frame);
        return;
    }
    slab_scope_t* scope = slab_scope(ctx);
    if (scope) scope->outstanding -= n;
    keel_async_slab_free(&ctx->arena, frame, bytes);
}

void keel_coro_frame_link(keel_task_ctx_t* ctx, keel_coro_frame_hdr_t* frame,
                          keel_coro_resume_fn_t resume_fn, keel_coro_destroy_fn_t destroy_fn,
                          const char* fn_name, uint32_t frame_size, uint32_t flags) {
    if (!frame) return;
    frame->resume_fn = resume_fn;
    frame->destroy_fn = destroy_fn;
    frame->async_hdr.parent = ctx ? ctx->frame_head : NULL;
    frame->async_hdr.fn_name = fn_name ? fn_name : "?";
    frame->async_hdr.suspend_point = 0;
    frame->async_hdr.frame_size = frame_size;
    frame->state = 0;
    frame->flags = flags;
    if (ctx) {
        ctx->active_frame = frame;
        ctx->frame_head = &frame->async_hdr;
    }
}

/* ============================================================
 * KOV-2183A / 0.5.2-A4: Striped O(1) Per-Scope Cooperative Trap Isolation Registry
 * Matches the 24-byte prefix of `@repr(.c) struct TimeoutState` in std/task/task.kova.
 * Zero heap allocation on register/unregister (OOM-proof).
 * Lock-free exact O(1) fast path via g_timeout_trap_fast_key[bucket].
 * ============================================================ */
typedef struct sl_timeout_trap_node {
    _Atomic int64_t trapped;
    uintptr_t scope_handle;
    struct sl_timeout_trap_node* next;
} sl_timeout_trap_node_t;

_Static_assert(offsetof(sl_timeout_trap_node_t, trapped) == 0, "TimeoutState.trapped @ +0");
_Static_assert(offsetof(sl_timeout_trap_node_t, scope_handle) == 8, "TimeoutState.scope_handle @ +8");
_Static_assert(offsetof(sl_timeout_trap_node_t, next) == 16, "TimeoutState.next @ +16");
_Static_assert(sizeof(sl_timeout_trap_node_t) == 24, "TimeoutState intrusive prefix is 24B");

enum {
    SL_TRAP_BUCKETS = 16384u,
    SL_TRAP_STRIPES = 64u,
};
#define SL_TRAP_MULTI ((uintptr_t)1u)

typedef struct {
    _Alignas(64) keel_lightlock_t lock;
} sl_timeout_trap_lock_t;

typedef struct {
    _Alignas(64) _Atomic uint64_t count;
} sl_timeout_trap_probe_shard_t;

static sl_timeout_trap_lock_t g_timeout_trap_locks[SL_TRAP_STRIPES];
_Alignas(64) static _Atomic uint32_t g_timeout_trap_count;
static sl_timeout_trap_probe_shard_t g_timeout_trap_probes[SL_TRAP_STRIPES];
static _Atomic uint32_t g_timeout_trap_probe_tls_next;
static KEEL_THREAD_LOCAL uint32_t g_timeout_trap_probe_tls_shard = UINT32_MAX;
static _Atomic uintptr_t g_timeout_trap_fast_key[SL_TRAP_BUCKETS];
static sl_timeout_trap_node_t* g_timeout_trap_buckets[SL_TRAP_BUCKETS];

static inline uint32_t sl_trap_probe_shard(void) {
    uint32_t s = g_timeout_trap_probe_tls_shard;
    if (s == UINT32_MAX) {
        s = atomic_fetch_add_explicit(&g_timeout_trap_probe_tls_next, 1u, memory_order_relaxed) &
            (SL_TRAP_STRIPES - 1u);
        g_timeout_trap_probe_tls_shard = s;
    }
    return s;
}

static inline void sl_trap_probe_add(uint64_t n) {
    atomic_fetch_add_explicit(&g_timeout_trap_probes[sl_trap_probe_shard()].count, n,
                              memory_order_relaxed);
}

static inline size_t sl_trap_bucket(uintptr_t key) {
    uint64_t x = (uint64_t)key;
    x = (x ^ (x >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    x = (x ^ (x >> 27)) * UINT64_C(0x94d049bb133111eb);
    x ^= (x >> 31);
    return (size_t)(x & (SL_TRAP_BUCKETS - 1u));
}

static inline uintptr_t sl_trap_encode_fast_key(const sl_timeout_trap_node_t* head) {
    if (!head) return 0u;
    if (head->next != NULL) return SL_TRAP_MULTI;
    return (head->scope_handle == SL_TRAP_MULTI) ? SL_TRAP_MULTI : head->scope_handle;
}

uint64_t kova_sl_timeout_trap_probe_count(void) {
    uint64_t total = 0u;
    for (size_t i = 0; i < SL_TRAP_STRIPES; ++i) {
        total += atomic_load_explicit(&g_timeout_trap_probes[i].count, memory_order_relaxed);
    }
    return total;
}

void kova_sl_timeout_trap_probe_reset(void) {
    for (size_t i = 0; i < SL_TRAP_STRIPES; ++i) {
        atomic_store_explicit(&g_timeout_trap_probes[i].count, 0u, memory_order_relaxed);
    }
}

uint32_t kova_sl_timeout_trap_count(void) {
    return atomic_load_explicit(&g_timeout_trap_count, memory_order_acquire);
}

bool keel_task_timeout_trap_register(int64_t scope_handle, int64_t node_addr) {
    if (!scope_handle || !node_addr) return false;
    sl_timeout_trap_node_t* node = (sl_timeout_trap_node_t*)(uintptr_t)node_addr;
    uintptr_t key = (uintptr_t)scope_handle;
    size_t b = sl_trap_bucket(key);
    keel_lightlock_t* lock = &g_timeout_trap_locks[b & (SL_TRAP_STRIPES - 1u)].lock;
    atomic_init(&node->trapped, 0);
    node->scope_handle = key;
    keel_lightlock_lock(lock);
    node->next = g_timeout_trap_buckets[b];
    g_timeout_trap_buckets[b] = node;
    atomic_store_explicit(&g_timeout_trap_fast_key[b],
                          sl_trap_encode_fast_key(node), memory_order_release);
    atomic_fetch_add_explicit(&g_timeout_trap_count, 1u, memory_order_release);
    keel_lightlock_unlock(lock);
    return true;
}

void keel_task_timeout_trap_unregister(int64_t scope_handle) {
    if (!scope_handle) return;
    if (atomic_load_explicit(&g_timeout_trap_count, memory_order_acquire) == 0u) return;
    uintptr_t target = (uintptr_t)scope_handle;
    size_t b = sl_trap_bucket(target);
    keel_lightlock_t* lock = &g_timeout_trap_locks[b & (SL_TRAP_STRIPES - 1u)].lock;
    keel_lightlock_lock(lock);
    sl_timeout_trap_node_t** pp = &g_timeout_trap_buckets[b];
    bool removed_any = false;
    while (*pp) {
        if ((*pp)->scope_handle == target) {
            sl_timeout_trap_node_t* removed = *pp;
            *pp = removed->next;
            removed->next = NULL;
            removed_any = true;
            break;
        }
        pp = &(*pp)->next;
    }
    if (removed_any) {
        atomic_store_explicit(&g_timeout_trap_fast_key[b],
                              sl_trap_encode_fast_key(g_timeout_trap_buckets[b]),
                              memory_order_release);
        atomic_fetch_sub_explicit(&g_timeout_trap_count, 1u, memory_order_release);
    }
    keel_lightlock_unlock(lock);
}

static bool sl_timeout_trap_has_scope(uintptr_t scope_handle) {
    if (!scope_handle) return false;
    if (atomic_load_explicit(&g_timeout_trap_count, memory_order_acquire) == 0u) return false;
    size_t b = sl_trap_bucket(scope_handle);
    uintptr_t fast = atomic_load_explicit(&g_timeout_trap_fast_key[b], memory_order_acquire);
    if (fast == 0u) {
        sl_trap_probe_add(1u);
        return false;
    }
    if (fast != SL_TRAP_MULTI) {
        sl_trap_probe_add(1u);
        return fast == scope_handle;
    }
    bool found = false;
    uint64_t probes = 0u;
    keel_lightlock_t* lock = &g_timeout_trap_locks[b & (SL_TRAP_STRIPES - 1u)].lock;
    keel_lightlock_lock(lock);
    for (sl_timeout_trap_node_t* e = g_timeout_trap_buckets[b]; e != NULL; e = e->next) {
        ++probes;
        if (e->scope_handle == scope_handle) {
            found = true;
            break;
        }
    }
    keel_lightlock_unlock(lock);
    sl_trap_probe_add(probes ? probes : 1u);
    return found;
}

static bool sl_timeout_trap_mark(uintptr_t scope_handle) {
    if (!scope_handle) return false;
    if (atomic_load_explicit(&g_timeout_trap_count, memory_order_acquire) == 0u) return false;
    size_t b = sl_trap_bucket(scope_handle);
    bool marked = false;
    keel_lightlock_t* lock = &g_timeout_trap_locks[b & (SL_TRAP_STRIPES - 1u)].lock;
    keel_lightlock_lock(lock);
    for (sl_timeout_trap_node_t* e = g_timeout_trap_buckets[b]; e != NULL; e = e->next) {
        if (e->scope_handle == scope_handle) {
            atomic_store_explicit(&e->trapped, 1, memory_order_release);
            marked = true;
            break;
        }
    }
    keel_lightlock_unlock(lock);
    return marked;
}

typedef struct {
    keel_coro_frame_hdr_t* frame;
    keel_task_ctx_t* ctx;
} sl_iso_step_arg_t;

static int64_t sl_iso_step_entry(void* raw) {
    sl_iso_step_arg_t* a = (sl_iso_step_arg_t*)raw;
    return a->frame->resume_fn ? a->frame->resume_fn(a->frame, a->ctx) : KEEL_POLL_READY;
}

static keel_trap_decision_t sl_iso_step_decide(void* ctx, const keel_trap_info_t* info,
                                               bool holding_shared_lock) {
    (void)ctx;
    (void)info;
    return holding_shared_lock ? KEEL_TRAP_DECISION_POISON_AND_ABORT
                               : KEEL_TRAP_DECISION_ISOLATE_TASK;
}

static inline keel_coro_frame_hdr_t* frame_parent(const keel_coro_frame_hdr_t* f) {
    keel_async_frame_hdr_t* parent_hdr = f->async_hdr.parent;
    return parent_hdr
        ? (keel_coro_frame_hdr_t*)((char*)parent_hdr - offsetof(keel_coro_frame_hdr_t, async_hdr))
        : NULL;
}

/* ============================================================
 * 2. O(1) Iterative Trampoline & Sync Dual-Entry Driver
 * ============================================================ */

static bool has_cancelling_ancestor(keel_coro_frame_hdr_t* f) {
    for (keel_coro_frame_hdr_t* p = frame_parent(f); p != NULL; p = frame_parent(p)) {
        if ((p->flags & KEEL_CORO_HDR_CANCELLING) != 0u) return true;
    }
    return false;
}

static void sl_withdraw_wait(keel_task_ctx_t* ctx) {
    if (!keel_task_ctx_has_park_cancel(ctx)) return;
    void* task = ctx->sched_task_view;
    if (task && kova_sl_task_get_wait_mode(task) == KOVA_WAIT_MODE_ATOMIC) {
        /* EARLY_NOTIFIED closes lease admission while retaining ownership.
         * A running resume cannot have committed PARKED and still own ctx. */
        uint64_t word = kova_sl_tc_load(task);
        uint64_t gen = kova_tc_gen(word);
        if (kova_tc_phase(word) == KOVA_TC_ARMING)
            (void)kova_sl_tc_wake_gen(task, gen);
        kova_sl_tc_drain_leases(task);
        if (kova_tc_phase(kova_sl_tc_load(task)) == KOVA_TC_EARLY_NOTIFIED)
            (void)kova_sl_tc_abort_arm(task, gen);
        kova_sl_task_set_wait_mode(task, KOVA_WAIT_MODE_LEGACY, 0);
    }
    void (*cancel)(void*) = ctx->park_cancel_fn;
    void* arg = ctx->park_cancel_arg;
    ctx->park_cancel_fn = NULL;
    ctx->park_cancel_arg = NULL;
    cancel(arg);
}

typedef struct {
    keel_task_ctx_t* ctx;
    kova_m23_mode_t mode;
    const kova_m23_hooks_t* hooks;
    kova_run_budget_t* budget;
    KovaExecutionMeter* cleanup_meter;
    KovaExecutionPhase saved_phase;
    bool dropping;
    bool was_unsafe;
} sl_drive_state_t;

/* The scheduler also uses Drop for legacy destruction. Narrow the M23
 * interval to individual destructor calls, including after a scoped trap. */
static void sl_cancel_enter(sl_drive_state_t* state) {
    if (!state->hooks || state->cleanup_meter) return;
    KovaExecutionMeter* m = kova_execution_meter(state->ctx);
    if (!m || m->phase == KOVA_CLEANUP) return;
    state->cleanup_meter = m;
    state->saved_phase = m->phase;
    kova_meter_transition(m, KOVA_CLEANUP, 0, kova_execution_clock(true));
}

static void sl_drop_leave(sl_drive_state_t* state) {
    const kova_m23_hooks_t* hooks = state->hooks;
    state->dropping = false;
    if (hooks && hooks->drop_leave) hooks->drop_leave(hooks->opaque);
    if (state->budget && !state->was_unsafe) state->budget->flags &= ~KOVA_RUN_UNSAFE;
}

static int64_t drive_frames(void* raw) {
    sl_drive_state_t* state = raw;
    keel_task_ctx_t* ctx = state->ctx;
    kova_m23_mode_t mode = state->mode;
    const kova_m23_hooks_t* hooks = state->hooks;
    kova_run_budget_t* budget = state->budget;
    while (ctx->active_frame) {
        keel_coro_frame_hdr_t* f = ctx->active_frame;
        bool cancelling = (f->flags & KEEL_CORO_HDR_CANCELLING) != 0;
        bool resume = !cancelling && (mode == KOVA_M23_RUN || ctx->cleanup_depth ||
                                      ctx->draining_frames || has_cancelling_ancestor(f));
        bool safe = !ctx->ctx_frame.shared_write_lock_depth && !ctx->park_kind &&
                    !keel_task_ctx_has_park_cancel(ctx);
        bool due = kova_sl_poll_due(ctx);
        if (!due && budget) {
            uint32_t caps = safe ? KOVA_CAP_YIELD : 0;
            if (mode == KOVA_M23_RUN && resume) caps |= KOVA_CAP_CANCEL;
            due = kova_run_budget_due(budget, 1, caps);
        }
        if (!due && resume && hooks && hooks->before_resume)
            due = hooks->before_resume(hooks->opaque, safe && !ctx->cleanup_depth &&
                                       !ctx->draining_frames && mode == KOVA_M23_RUN);
        if (due && safe) {
            ctx->park_kind = KEEL_SL_PARK_YIELD;
            ctx->park_deadline_ns = 0;
            return KEEL_POLL_PENDING;
        }
        ctx->frame_head = &f->async_hdr;
        if (resume) {
            int32_t st = KEEL_POLL_READY;
            const uintptr_t scope_key = (uintptr_t)ctx->vthread_scope;
            if (f->resume_fn && sl_timeout_trap_has_scope(scope_key)) {
                sl_iso_step_arg_t iso_arg = {.frame = f, .ctx = ctx};
                int64_t iso_st = KEEL_POLL_READY;
                keel_trap_info_t trap_info = {0};
                keel_task_cold_t* cold_ro = keel_task_ctx_cold_ro(ctx);
                keel_cleanup_node_t* step_floor = cold_ro ? cold_ro->block_on_cleanup_floor : NULL;
                bool ok = keel_rt_isolate_poll_step(sl_iso_step_entry, &iso_arg,
                                                    sl_iso_step_decide, NULL,
                                                    &iso_st, &trap_info, step_floor);
                if (!ok) {
                    if (!sl_timeout_trap_mark(scope_key)) {
                        keel_trap_rethrow(&trap_info);
                    }
                    sl_withdraw_wait(ctx);
                    ctx->park_kind = KEEL_SL_PARK_NONE;
                    ctx->park_deadline_ns = 0;
                    for (keel_coro_frame_hdr_t* cur = ctx->active_frame;
                         cur != NULL;
                         cur = frame_parent(cur)) {
                        cur->flags |= KEEL_CORO_HDR_CANCELLING;
                    }
                    mode = KOVA_M23_CANCEL;
                    sl_cancel_enter(state);
                    continue;
                }
                st = (int32_t)iso_st;
            } else {
                st = f->resume_fn ? f->resume_fn(f, ctx) : KEEL_POLL_READY;
            }
            if (st == KEEL_POLL_PENDING) return KEEL_POLL_PENDING;
            if (st == KEEL_POLL_TAILCALL) continue;
        } else {
            f->flags |= KEEL_CORO_HDR_CANCELLING;
        }

        /* Drop may free storage. PAL cleanup helpers use only the address
         * as a mark key and range base, never the contents of the frame. */
        uintptr_t identity = (uintptr_t)f;
        uint32_t size = f->async_hdr.frame_size;
        keel_async_frame_hdr_t* parent_hdr = f->async_hdr.parent;
        keel_coro_frame_hdr_t* parent = frame_parent(f);
        if (f->destroy_fn) {
            if (budget) {
                state->was_unsafe = (budget->flags & KOVA_RUN_UNSAFE) != 0;
                budget->flags |= KOVA_RUN_UNSAFE;
            }
            if (hooks && hooks->drop_enter) hooks->drop_enter(hooks->opaque);
            state->dropping = true;
            int32_t st = f->destroy_fn(f, ctx);
            sl_drop_leave(state);
            if (st == KEEL_POLL_PENDING) return st;
            if (st == KEEL_POLL_TAILCALL) continue;
        }
        if (!resume || mode == KOVA_M23_CANCEL)
            keel_task_ctx_unwind_frame_cleanups(ctx, (void*)identity, size, KEEL_CLEANUP_CANCEL, false);
        else
            keel_task_ctx_drop_frame_cleanup_mark(ctx, (void*)identity);
        ctx->active_frame = parent;
        ctx->frame_head = parent_hdr;
    }
    return KEEL_POLL_READY;
}

void kova_execution_hooks(KovaDriveMeter*, kova_m23_hooks_t*);
kova_run_budget_t* kova_run_current(void*);
kova_run_budget_t* kova_run_enter(kova_run_budget_t*, void*, kova_run_lease_t*, KovaExecutionMeter*);
uint64_t kova_run_leave(kova_run_budget_t*, kova_run_budget_t*);

int32_t kova_sl_m23_drive(keel_task_ctx_t* ctx, kova_m23_mode_t mode,
                          const kova_m23_hooks_t* hooks) {
    if (!ctx || !ctx->active_frame) return KEEL_POLL_READY;
    void* task = ctx->sched_task_view;
    sl_drive_state_t state = {.ctx = ctx, .mode = mode, .hooks = hooks};
    kova_run_budget_t local;
    kova_run_budget_t* previous = NULL;
    if (task) {
        state.budget = kova_run_current(task);
        if (!state.budget) {
            previous = kova_run_enter(&local, task, NULL, hooks ? kova_execution_meter(ctx) : NULL);
            state.budget = &local;
        }
    }

    /* Resume isolation handles timeouts inside the loop. This outer guard
     * only restores stack-owned bindings on a nonlocal exit to a caller.
     * It must not push a cleanup node above a suspended frame's guards. */
    keel_task_cold_t* cold = keel_task_ctx_cold_ro(ctx);
    int64_t status;
    bool ok = true;
    keel_trap_info_t trap;
    if (mode == KOVA_M23_CANCEL) sl_cancel_enter(&state);
    if ((hooks || state.budget) && cold && cold->isolation.isolation_top) {
        ok = keel_rt_isolate_poll_step(drive_frames, &state, sl_iso_step_decide, NULL,
                                       &status, &trap, cold->block_on_cleanup_floor);
    } else {
        status = drive_frames(&state);
    }
    if (state.dropping) sl_drop_leave(&state);
    if (state.cleanup_meter)
        kova_meter_transition(state.cleanup_meter, state.saved_phase, 0, kova_execution_clock(true));
    if (state.budget == &local) kova_run_leave(&local, previous);
    if (!ok) keel_trap_rethrow(&trap);
    return (int32_t)status;
}

static int32_t sl_drive(keel_task_ctx_t* ctx, kova_m23_mode_t mode) {
    kova_m23_hooks_t hooks;
    KovaDriveMeter drive = {.ctx = ctx, .meter = kova_execution_meter(ctx)};
    if (drive.meter) kova_execution_hooks(&drive, &hooks);
    return kova_sl_m23_drive(ctx, mode, drive.meter ? &hooks : NULL);
}

int32_t keel_sl_trampoline_run(keel_task_ctx_t* ctx) {
    return sl_drive(ctx, KOVA_M23_RUN);
}

int32_t keel_sl_trampoline_cancel(keel_task_ctx_t* ctx) {
    return sl_drive(ctx, KOVA_M23_CANCEL);
}

static void sync_wait_park_once(keel_task_ctx_t* ctx, keel_sl_sync_wait_t* sw,
                                keel_task_ctx_t* prev_ctx, keel_task_envelope_64b_t* prev_env,
                                bool draining) {
    uint32_t pk = ctx->park_kind;
    uint64_t dl = ctx->park_deadline_ns;
    ctx->park_kind = KEEL_SL_PARK_NONE;
    ctx->park_deadline_ns = 0;
    // Cancellation can arrive after block_on sampled the outer task. Once
    // forwarded, allow cleanup and uninterruptible drains to park normally.
    if (keel_current_carrier().hooks->is_coro) {
        bool interruptible = !draining && !ctx->cancel_shield_depth && !ctx->cleanup_depth &&
                             !atomic_load_explicit(&ctx->canceled, memory_order_acquire);
        keel_task_envelope_swap(prev_env);
        keel_sl_swap_ctx(prev_ctx);
        if (pk == KEEL_SL_PARK_YIELD || (draining && pk == KEEL_SL_PARK_NONE)) {
            keel_coro_yield();
        } else {
            keel_os_mutex_lock(&sw->gate);
            if (!sw->notified) {
                keel_carrier_waker_t wake = keel_coro_arm_waker();
                sw->carrier = wake;
                keel_os_mutex_unlock(&sw->gate);
                if (interruptible) (void)keel_coro_park_interruptible(wake, dl);
                else (void)keel_coro_park_with_waker(wake, dl);
                keel_coro_disarm_waker(wake);
                keel_os_mutex_lock(&sw->gate);
                sw->carrier = (keel_carrier_waker_t){0};
                keel_waker_release(wake);
            }
            sw->notified = false;
            keel_os_mutex_unlock(&sw->gate);
        }
        (void)keel_sl_wait_consume(ctx, NULL, NULL);
        bool canceled = interruptible && keel_task_exec_canceled(keel_task_interruptible_exec());
        keel_sl_swap_ctx(ctx);
        keel_task_envelope_swap(&ctx->envelope);
        if (canceled) keel_task_cancel_current();
        return;
    }
    if (pk == KEEL_SL_PARK_YIELD || (draining && pk == KEEL_SL_PARK_NONE)) {
        keel_wait_spin_yield();
        return;
    }
    keel_os_mutex_lock(&sw->gate);
    if (pk == KEEL_SL_PARK_TIMER) {
        while (!sw->notified && dl != 0 && keel_monotonic_now_ns() < dl) {
            (void)keel_os_cond_wait(&sw->cond, &sw->gate, dl);
        }
    } else {
        while (!sw->notified) {
            if (dl != 0 && keel_monotonic_now_ns() >= dl) break;
            if (!keel_os_cond_wait(&sw->cond, &sw->gate, dl) && dl != 0) break;
        }
    }
    sw->notified = false;
    keel_os_mutex_unlock(&sw->gate);
    (void)keel_sl_wait_consume(ctx, NULL, NULL);
}

static void run_sync_frames(keel_task_ctx_t* ctx, keel_sl_sync_wait_t* sw,
                            keel_task_ctx_t* prev_ctx, keel_task_envelope_64b_t* prev_env) {
    for (;;) {
        int32_t st = keel_sl_trampoline_run(ctx);
        if (st == KEEL_POLL_READY) break;
        sync_wait_park_once(ctx, sw, prev_ctx, prev_env, false);
    }
}

static keel_sl_sync_wait_t* sync_wait_create(void) {
    keel_sl_sync_wait_t* sw = calloc(1, sizeof(*sw));
    if (!sw) return NULL;
    if (!keel_os_mutex_init(&sw->gate)) {
        free(sw);
        return NULL;
    }
    if (!keel_os_cond_init(&sw->cond)) {
        keel_os_mutex_destroy(&sw->gate);
        free(sw);
        return NULL;
    }
    atomic_init(&sw->refs, 1);
    return sw;
}

#define KEEL_SL_SYNC_WAIT_SHARDS 64u
static keel_lightlock_t g_sync_wait_gates[KEEL_SL_SYNC_WAIT_SHARDS];

static keel_lightlock_t* sync_wait_gate_for(const keel_task_ctx_t* ctx) {
    uintptr_t h = (uintptr_t)ctx;
    h ^= h >> 16;
    h *= 0x9e3779b9u;
    return &g_sync_wait_gates[(h >> 6) & (KEEL_SL_SYNC_WAIT_SHARDS - 1u)];
}

keel_sl_sync_wait_t* keel_sl_sync_wait_acquire(keel_task_ctx_t* ctx) {
    if (!ctx) return NULL;
    keel_lightlock_t* gate = sync_wait_gate_for(ctx);
    keel_lightlock_lock(gate);
    keel_sl_sync_wait_t* sw = atomic_load_explicit(&ctx->sync_wait, memory_order_acquire);
    if (sw) atomic_fetch_add_explicit(&sw->refs, 1, memory_order_relaxed);
    keel_lightlock_unlock(gate);
    return sw;
}

void keel_sl_sync_wait_release(keel_sl_sync_wait_t* sw) {
    if (!sw) return;
    if (atomic_fetch_sub_explicit(&sw->refs, 1, memory_order_acq_rel) == 1) {
        keel_os_cond_destroy(&sw->cond);
        keel_os_mutex_destroy(&sw->gate);
        free(sw);
    }
}

void keel_sl_sync_wait_set(keel_task_ctx_t* ctx, keel_sl_sync_wait_t* sw) {
    if (!ctx) return;
    keel_lightlock_t* gate = sync_wait_gate_for(ctx);
    keel_lightlock_lock(gate);
    atomic_store_explicit(&ctx->sync_wait, sw, memory_order_release);
    keel_lightlock_unlock(gate);
}

static void sync_wait_drop(keel_sl_sync_wait_t* sw) {
    keel_sl_sync_wait_release(sw);
}

static void copy_trap_message(char* dst, size_t capacity, const char* src) {
    if (!dst || capacity == 0) return;
    if (!src) src = "unknown trap";
    size_t len = 0;
    while (len + 1 < capacity && src[len] != '\0') ++len;
    if (len > 0) memcpy(dst, src, len);
    dst[len] = '\0';
}

typedef struct {
    keel_task_ctx_t* ctx;
    bool use_cancel;
} cancel_step_arg_t;

static int64_t cancel_step_entry(void* raw) {
    cancel_step_arg_t* a = (cancel_step_arg_t*)raw;
    return a->use_cancel ? keel_sl_trampoline_cancel(a->ctx)
                         : keel_sl_trampoline_run(a->ctx);
}

static keel_trap_decision_t cancel_step_decide(void* ctx, const keel_trap_info_t* info,
                                               bool holding_shared_lock) {
    (void)ctx;
    (void)info;
    return holding_shared_lock ? KEEL_TRAP_DECISION_POISON_AND_ABORT
                               : KEEL_TRAP_DECISION_ISOLATE_TASK;
}

static void drain_cancel_frames(keel_task_ctx_t* ctx, keel_sl_sync_wait_t* sw,
                                keel_task_ctx_t* prev_ctx, keel_task_envelope_64b_t* prev_env,
                                bool passthrough, keel_cleanup_node_t* cleanup_floor) {
    /* Mark all currently linked frames as cancelling so waking from a pending
     * async destroy_fn never resumes an ancestor frame's resume_fn. */
    for (keel_coro_frame_hdr_t* f = ctx->active_frame; f != NULL; f = frame_parent(f)) {
        f->flags |= KEEL_CORO_HDR_CANCELLING;
        /* A trap has already unwound through the block_on guard. Saved
         * bases can now point into the caller's chain. Leave those defers
         * to the original unwind and let destroy record fresh marks. */
        if (passthrough) keel_task_ctx_drop_frame_cleanup_mark(ctx, f);
    }

    bool first_step = true;
    while (ctx->active_frame != NULL) {
        cancel_step_arg_t step_arg = {
            .ctx = ctx,
            .use_cancel = first_step,
        };
        first_step = false;

        int64_t st = KEEL_POLL_READY;
        bool ok = true;
        if (passthrough) {
            st = cancel_step_entry(&step_arg);
        } else {
            /* A cancelling frame can unwind to its saved base, removing a
             * temporary isolation mark. Keep the block_on guard as the floor
             * across polls, including asynchronous destroy continuations. */
            ok = keel_rt_isolate_poll_step(cancel_step_entry, &step_arg, cancel_step_decide,
                                           NULL, &st, NULL, cleanup_floor);
        }

        if (!ok) {
            if (keel_task_ctx_has_park_cancel(ctx)) {
                void (*cancel_fn)(void*) = ctx->park_cancel_fn;
                void* cancel_arg = ctx->park_cancel_arg;
                ctx->park_cancel_fn = NULL;
                ctx->park_cancel_arg = NULL;
                cancel_fn(cancel_arg);
            }
            if (ctx->active_frame) {
                keel_coro_frame_hdr_t* failed = ctx->active_frame;
                keel_async_frame_hdr_t* parent_hdr = failed->async_hdr.parent;
                ctx->active_frame = frame_parent(failed);
                ctx->frame_head = parent_hdr;
            }
            ctx->park_kind = KEEL_SL_PARK_NONE;
            ctx->park_deadline_ns = 0;
            first_step = true;
            continue;
        }

        if (st == KEEL_POLL_PENDING) {
            if (sw) {
                sync_wait_park_once(ctx, sw, prev_ctx, prev_env, true);
            } else {
                keel_wait_spin_yield();
            }
            continue;
        }

        if (ctx->active_frame != NULL) {
            first_step = true;
        }
    }
}

typedef struct {
    keel_task_ctx_t* ctx;
    keel_sl_sync_wait_t* sw;
    keel_sl_sync_wait_t* prev_sw;
    keel_task_ctx_t* prev_ctx;
    keel_task_envelope_64b_t* prev_env;
    keel_cleanup_node_t* guard_node;
    keel_cleanup_node_t* orig_ctx_cleanup_top;
    keel_cleanup_node_t* inner_cleanup_base;
    keel_cleanup_node_t* tail_node;
    struct keel_isolation_frame* prev_ctx_isolation_top;
    keel_coro_frame_hdr_t* prev_active_frame;
    keel_async_frame_hdr_t* prev_frame_head;
    int added_lock_depth;
    uint8_t prev_is_sync;
    bool chained_outer_cleanup;
    bool inherited_cancel_ctx;
    void* prev_ctx_cancel_state;
    uint64_t prev_ctx_deadline_ns;
    uint32_t prev_ctx_shield_depth;
    uint64_t prev_ctx_shield_deadline;
    int64_t prev_ctx_shield_cancel_deadline;
    keel_cleanup_node_t* prev_block_on_floor;
    bool saved_block_on_floor;
    slab_scope_t slabs;
    bool destroy_ctx;
    bool swapped;
    bool cleaned;
} block_on_guard_t;

static void block_on_guard_cleanup(void* raw, keel_cleanup_reason_t reason) {
    block_on_guard_t* g = (block_on_guard_t*)raw;
    if (!g || g->cleaned) return;
    g->cleaned = true;

    keel_task_ctx_t* ctx = g->ctx;
    keel_sl_sync_wait_t* sw = g->sw;
    const bool passthrough = (g->guard_node != NULL && g->guard_node->armed == 0 &&
                              keel_sl_current_ctx() == ctx);

    if (sw) {
        keel_os_mutex_lock(&sw->gate);
        keel_carrier_waker_t carrier = sw->carrier;
        sw->carrier = (keel_carrier_waker_t){0};
        keel_os_mutex_unlock(&sw->gate);
        if (carrier.target) {
            keel_coro_disarm_waker(carrier);
            keel_waker_release(carrier);
        }
    }

    if (ctx) {
        bool has_cancel = keel_task_ctx_has_park_cancel(ctx);
        bool need_ctx_cleanup = !passthrough &&
                                ((reason != KEEL_CLEANUP_NORMAL) ||
                                 ctx->active_frame != NULL ||
                                 ctx->frame_head != NULL ||
                                 has_cancel ||
                                 ctx->park_kind != KEEL_SL_PARK_NONE ||
                                 ctx->cleanup_top != g->inner_cleanup_base ||
                                 g->chained_outer_cleanup);
        bool need_passthrough_drain = passthrough &&
                                      (ctx->active_frame != NULL ||
                                       has_cancel ||
                                       ctx->park_kind != KEEL_SL_PARK_NONE);
        if (need_ctx_cleanup || need_passthrough_drain) {
            keel_task_ctx_t* saved_tls = keel_sl_swap_ctx(ctx);
            keel_task_envelope_64b_t* saved_env = keel_task_envelope_swap(&ctx->envelope);

            if (!passthrough) {
                if (ctx->cleanup_top != g->inner_cleanup_base) {
                    keel_cleanup_unwind_to(g->inner_cleanup_base, reason);
                }
                if (keel_task_ctx_cold_ro(ctx) || g->prev_ctx_isolation_top) {
                    keel_task_ctx_isolation(ctx)->isolation_top = g->prev_ctx_isolation_top;
                }
            }
            if (keel_task_ctx_has_park_cancel(ctx)) {
                void (*cancel_fn)(void*) = ctx->park_cancel_fn;
                void* cancel_arg = ctx->park_cancel_arg;
                ctx->park_cancel_fn = NULL;
                ctx->park_cancel_arg = NULL;
                cancel_fn(cancel_arg);
            }
            if (ctx->active_frame) {
                drain_cancel_frames(ctx, sw, g->prev_ctx, g->prev_env, passthrough,
                                    g->inner_cleanup_base);
            }
            if (!passthrough) {
                if (ctx->cleanup_top != g->inner_cleanup_base) {
                    keel_cleanup_unwind_to(g->inner_cleanup_base, reason);
                }
                if (g->chained_outer_cleanup) {
                    if (g->tail_node) {
                        g->tail_node->prev = NULL;
                    } else {
                        ctx->cleanup_top = g->orig_ctx_cleanup_top;
                    }
                    g->chained_outer_cleanup = false;
                }
            }
            ctx->active_frame = g->prev_active_frame;
            ctx->frame_head = g->prev_frame_head;
            ctx->park_kind = KEEL_SL_PARK_NONE;
            ctx->park_deadline_ns = 0;
            keel_sl_wait_phase_reset(ctx);
            ctx->wait_op = (keel_wait_op_t){0};
            ctx->wait_node = (keel_carrier_wait_node_t){0};

            keel_task_envelope_swap(saved_env);
            keel_sl_swap_ctx(saved_tls);
        } else {
            ctx->active_frame = g->prev_active_frame;
            ctx->frame_head = g->prev_frame_head;
            ctx->wait_op = (keel_wait_op_t){0};
            ctx->wait_node = (keel_carrier_wait_node_t){0};
        }
        if (!passthrough && (keel_task_ctx_cold_ro(ctx) || g->prev_ctx_isolation_top)) {
            keel_task_ctx_isolation(ctx)->isolation_top = g->prev_ctx_isolation_top;
        }
        if (g->added_lock_depth > 0) {
            ctx->ctx_frame.shared_write_lock_depth -= g->added_lock_depth;
            g->added_lock_depth = 0;
        }
        bool propagate_cancel = false;
        if (g->inherited_cancel_ctx) {
            propagate_cancel = (atomic_load_explicit(&ctx->canceled, memory_order_acquire) != 0);
            if (!g->destroy_ctx) {
                ctx->ctx_frame.cancel_state = g->prev_ctx_cancel_state;
                ctx->ctx_frame.deadline_ns = g->prev_ctx_deadline_ns;
                ctx->cancel_shield_depth = g->prev_ctx_shield_depth;
                ctx->cancel_shield_deadline = g->prev_ctx_shield_deadline;
                if (keel_task_ctx_cold_ro(ctx)) {
                    keel_task_ctx_shield_cancel(ctx)->deadline_ns = g->prev_ctx_shield_cancel_deadline;
                }
            }
            g->inherited_cancel_ctx = false;
        }
        if (g->saved_block_on_floor) {
            keel_task_cold_t* cold_ro = keel_task_ctx_cold_ro(ctx);
            if (cold_ro) cold_ro->block_on_cleanup_floor = g->prev_block_on_floor;
            g->saved_block_on_floor = false;
        }
        if (g->swapped) {
            g->swapped = false;
            keel_task_envelope_swap(g->prev_env);
            keel_sl_swap_ctx(g->prev_ctx);
        }
        if (propagate_cancel) {
            /* Use the full cancel transition on the restored outer carrier so both
             * its sticky canceled bit and its task_cancel token/subscribers fire. */
            keel_task_cancel_current();
        }
    }

    if (g->swapped) {
        g->swapped = false;
        keel_task_envelope_swap(g->prev_env);
        keel_sl_swap_ctx(g->prev_ctx);
    }

    if (passthrough && ctx != g->prev_ctx) {
        /* cleanup_unwind_to(NULL) on ctx->cleanup_top is continuing along outer_top;
         * clear the outer cleanup slot so outer defers never observe a stale guard_node. */
        if (g->prev_ctx) {
            g->prev_ctx->cleanup_top = NULL;
        } else {
            keel_exec_rec_t* exec = keel_carrier_bound();
            if (exec) {
                *keel_carrier_cleanup_slot(exec) = NULL;
            } else if (g->guard_node) {
                (void)keel_cleanup_try_remove(g->guard_node);
            }
        }
    }

    if (ctx) {
        keel_sl_sync_wait_set(ctx, g->prev_sw);
        ctx->is_sync_block_on = g->prev_is_sync;
    }

    if (sw) {
        g->sw = NULL;
        sync_wait_drop(sw);
    }

    if (ctx && !passthrough && g->prev_is_sync == 0) {
        kova_sl_ctx_wait_drain(ctx);
        keel_task_ctx_single_wait_free(ctx);
    }

    if (g->destroy_ctx && ctx) {
        g->destroy_ctx = false;
        slab_scopes = g->slabs.outer;
        while (g->slabs.heap_frames) {
            scoped_heap_frame_t* entry = g->slabs.heap_frames;
            g->slabs.heap_frames = entry->next;
            uint64_t limit;
            kova_frame_counters_t* c = frame_account(ctx, &limit);
            atomic_fetch_sub_explicit(&c->frame_live, entry->charge, memory_order_relaxed);
            atomic_fetch_sub_explicit(&c->heap_live, entry->charge, memory_order_relaxed);
            free(entry->frame);
            free(entry);
        }
        /* A trapping destructor may have skipped frame_free. Only the
         * balance still owned by this arena dies with its storage. */
        if (g->slabs.outstanding) {
            uint64_t limit;
            kova_frame_counters_t* c = frame_account(ctx, &limit);
            atomic_fetch_sub_explicit(&c->frame_live, g->slabs.outstanding, memory_order_relaxed);
            g->slabs.outstanding = 0;
        }
        keel_task_ctx_destroy(ctx);
    }
}

typedef struct {
    keel_task_ctx_t* ctx;
    keel_sl_sync_wait_t* sw;
    keel_task_ctx_t* prev_ctx;
    keel_task_envelope_64b_t* prev_env;
    keel_sl_init_fn_t init_fn;
    void* arg;
    void* out;
} block_on_run_arg_t;

typedef struct {
    bool outer_can_isolate;
    keel_error_manager_t* outer_err;
} block_on_proxy_decide_ctx_t;

static keel_trap_decision_t block_on_proxy_decide(void* raw, const keel_trap_info_t* info,
                                                  bool holding_shared_lock) {
    block_on_proxy_decide_ctx_t* p = (block_on_proxy_decide_ctx_t*)raw;
    if (holding_shared_lock || !p || !p->outer_can_isolate) {
        return KEEL_TRAP_DECISION_POISON_AND_ABORT;
    }
    if (p->outer_err && p->outer_err->decide) {
        return p->outer_err->decide(p->outer_err->ctx, info, holding_shared_lock);
    }
    return KEEL_TRAP_DECISION_ISOLATE_TASK;
}

static int64_t block_on_frame_entry(void* raw) {
    block_on_run_arg_t* a = (block_on_run_arg_t*)raw;
    run_sync_frames(a->ctx, a->sw, a->prev_ctx, a->prev_env);
    return 0;
}

static int64_t block_on_init_entry(void* raw) {
    block_on_run_arg_t* a = (block_on_run_arg_t*)raw;
    keel_coro_frame_hdr_t* root = a->init_fn(a->ctx, a->arg, a->out);
    if (root) {
        root->async_hdr.parent = NULL;
        a->ctx->active_frame = root;
        a->ctx->frame_head = &root->async_hdr;
        run_sync_frames(a->ctx, a->sw, a->prev_ctx, a->prev_env);
    }
    return 0;
}

static void block_on_run_guarded(keel_task_ctx_t* ctx, keel_sl_sync_wait_t* sw,
                                 keel_coro_frame_hdr_t* root_frame, keel_sl_init_fn_t init_fn,
                                 void* arg, void* out, bool destroy_ctx) {
    keel_task_ctx_t* prev_ctx = keel_sl_current_ctx();
    const bool distinct_ctx = (ctx != prev_ctx);

    const keel_context_frame_t* outer_frame = keel_current_frame();
    int outer_lock_depth =
        (distinct_ctx && outer_frame && outer_frame->shared_write_lock_depth > 0)
            ? outer_frame->shared_write_lock_depth
            : 0;

    bool has_outer_err = false;
    keel_error_manager_t* outer_err = NULL;
    bool outer_can_isolate = true;
    if (distinct_ctx) {
        keel_evidence_frame_t probe_f = {0};
        keel_cleanup_node_t probe_c = {0};
        keel_evidence_err_push(&probe_f, &probe_c, NULL);
        if (probe_f.prev) {
            has_outer_err = true;
            outer_err = (keel_error_manager_t*)probe_f.prev->payload;
        }
        keel_evidence_err_pop(&probe_f, &probe_c);

        if (prev_ctx) {
            keel_isolation_state_t* prev_iso = keel_task_ctx_isolation_ro(prev_ctx);
            outer_can_isolate = (prev_iso && prev_iso->isolation_top != NULL);
        } else {
            keel_exec_rec_t* exec = keel_carrier_bound();
            if (exec) {
                outer_can_isolate = (keel_carrier_isolation(exec)->isolation_top != NULL);
            }
        }
    }

    keel_coro_frame_hdr_t* prev_active_frame = NULL;
    keel_async_frame_hdr_t* prev_frame_head = NULL;
    if (root_frame) {
        if (ctx->active_frame == root_frame) {
            prev_frame_head = root_frame->async_hdr.parent;
            prev_active_frame = frame_parent(root_frame);
        } else {
            prev_active_frame = ctx->active_frame;
            prev_frame_head = ctx->frame_head;
        }
    }

    block_on_guard_t guard = {
        .ctx = ctx,
        .sw = sw,
        .prev_sw = atomic_load_explicit(&ctx->sync_wait, memory_order_relaxed),
        .prev_active_frame = prev_active_frame,
        .prev_frame_head = prev_frame_head,
        .prev_is_sync = ctx->is_sync_block_on,
        .destroy_ctx = destroy_ctx,
    };

    keel_cleanup_node_t guard_node;
    keel_cleanup_push(&guard_node, KEEL_CLEANUP_KIND_DEFER, block_on_guard_cleanup, &guard);
    guard.guard_node = &guard_node;
    if (destroy_ctx) {
        guard.slabs = (slab_scope_t){.outer = slab_scopes, .ctx = ctx};
        slab_scopes = &guard.slabs;
    }

    if (distinct_ctx) {
        guard.orig_ctx_cleanup_top = ctx->cleanup_top;
        if (ctx->cleanup_top == NULL) {
            ctx->cleanup_top = &guard_node;
            guard.inner_cleanup_base = &guard_node;
            guard.tail_node = NULL;
        } else {
            keel_cleanup_node_t* tail = ctx->cleanup_top;
            while (tail->prev != NULL) tail = tail->prev;
            tail->prev = &guard_node;
            guard.inner_cleanup_base = guard.orig_ctx_cleanup_top;
            guard.tail_node = tail;
        }
        guard.chained_outer_cleanup = true;
    } else {
        guard.orig_ctx_cleanup_top = &guard_node;
        guard.inner_cleanup_base = &guard_node;
        guard.tail_node = NULL;
        guard.chained_outer_cleanup = false;
        keel_task_cold_t* cold = keel_task_ctx_cold(ctx);
        if (cold) {
            guard.prev_block_on_floor = cold->block_on_cleanup_floor;
            cold->block_on_cleanup_floor = &guard_node;
            guard.saved_block_on_floor = true;
        }
    }

    if (outer_lock_depth > 0) {
        ctx->ctx_frame.shared_write_lock_depth += outer_lock_depth;
        guard.added_lock_depth = outer_lock_depth;
    }

    bool inherit_outer_cancel = false;
    if (distinct_ctx) {
        guard.inherited_cancel_ctx = true;
        guard.prev_ctx_cancel_state = ctx->ctx_frame.cancel_state;
        guard.prev_ctx_deadline_ns = ctx->ctx_frame.deadline_ns;
        guard.prev_ctx_shield_depth = ctx->cancel_shield_depth;
        guard.prev_ctx_shield_deadline = ctx->cancel_shield_deadline;
        keel_task_cold_t* cold_ro = keel_task_ctx_cold_ro(ctx);
        guard.prev_ctx_shield_cancel_deadline =
            cold_ro ? cold_ro->shield_cancel.deadline_ns
                    : (ctx->cancel_shield_deadline > (uint64_t)INT64_MAX
                           ? INT64_MAX
                           : (int64_t)ctx->cancel_shield_deadline);
        if (outer_frame) {
            if (!ctx->ctx_frame.cancel_state) {
                ctx->ctx_frame.cancel_state = outer_frame->cancel_state;
            }
            if (!ctx->ctx_frame.deadline_ns) {
                ctx->ctx_frame.deadline_ns = outer_frame->deadline_ns;
            }
        }
        uint32_t outer_shield_depth = 0;
        uint64_t outer_shield_deadline = 0;
        bool outer_in_cleanup = false;
        if (prev_ctx) {
            inherit_outer_cancel = atomic_load_explicit(&prev_ctx->canceled, memory_order_acquire) != 0;
            outer_shield_depth = prev_ctx->cancel_shield_depth;
            outer_shield_deadline = prev_ctx->cancel_shield_deadline;
            outer_in_cleanup = (prev_ctx->cleanup_depth > 0);
        } else {
            keel_exec_rec_t* exec = keel_carrier_bound();
            inherit_outer_cancel = keel_task_exec_canceled(exec);
            keel_cancel_shield_state_t sh = keel_task_shield_state();
            outer_shield_depth = sh.depth;
            outer_shield_deadline = sh.deadline_ns;
        }
        if (ctx->cancel_shield_depth == 0 && (outer_shield_depth > 0 || outer_in_cleanup)) {
            ctx->cancel_shield_depth = outer_shield_depth > 0 ? outer_shield_depth : 1;
            ctx->cancel_shield_deadline = outer_shield_deadline;
            keel_cancel_state_t* shield = keel_task_ctx_shield_cancel(ctx);
            shield->deadline_ns =
                outer_shield_deadline > (uint64_t)INT64_MAX ? INT64_MAX : (int64_t)outer_shield_deadline;
        }
    }

extern void kova_ws_flush_lifo_slot(void);

    kova_ws_flush_lifo_slot();
    keel_sl_sync_wait_set(ctx, sw);
    ctx->is_sync_block_on = 1;
    if (root_frame) {
        root_frame->async_hdr.parent = NULL;
        ctx->active_frame = root_frame;
        ctx->frame_head = &root_frame->async_hdr;
    }

    guard.prev_ctx = keel_sl_swap_ctx(ctx);
    guard.prev_env = keel_task_envelope_swap(&ctx->envelope);
    guard.swapped = true;
    keel_task_cold_t* cold_ro = keel_task_ctx_cold_ro(ctx);
    guard.prev_ctx_isolation_top = cold_ro ? cold_ro->isolation.isolation_top : NULL;
    if (inherit_outer_cancel) {
        /* Trigger both ctx->canceled and ctx->task_cancel for token-based I/O. */
        keel_task_cancel_current();
    }

    keel_evidence_frame_t proxy_err_frame = {0};
    keel_cleanup_node_t proxy_err_cleanup = {0};
    if (distinct_ctx && has_outer_err) {
        keel_evidence_err_push(&proxy_err_frame, &proxy_err_cleanup, outer_err);
    }

    block_on_run_arg_t run_arg = {
        .ctx = ctx,
        .sw = sw,
        .prev_ctx = guard.prev_ctx,
        .prev_env = guard.prev_env,
        .init_fn = init_fn,
        .arg = arg,
        .out = out,
    };
    keel_isolated_fn entry_fn = init_fn ? block_on_init_entry : block_on_frame_entry;

    if (distinct_ctx && outer_can_isolate) {
        block_on_proxy_decide_ctx_t decide_ctx = {
            .outer_can_isolate = outer_can_isolate,
            .outer_err = outer_err,
        };
        keel_trap_info_t trap_info = {0};
        bool ok = keel_rt_isolate_call(entry_fn, &run_arg, block_on_proxy_decide, &decide_ctx,
                                       NULL, &trap_info);
        if (!ok) {
            char message[KEEL_TRAP_MESSAGE_CAPACITY];
            copy_trap_message(message, sizeof(message), trap_info.message);
            block_on_guard_cleanup(&guard, KEEL_CLEANUP_TRAP);
            keel_cleanup_pop(&guard_node);
            trap_info.message = message;
            keel_trap_rethrow(&trap_info);
        }
    } else {
        (void)entry_fn(&run_arg);
    }

    block_on_guard_cleanup(&guard, KEEL_CLEANUP_NORMAL);
    keel_cleanup_pop(&guard_node);
}

void keel_sl_block_on_frame(keel_task_ctx_t* ctx, keel_coro_frame_hdr_t* root_frame) {
    if (!ctx) return;
    keel_sl_sync_wait_t* sw = sync_wait_create();
    if (!sw) keel_rt_fatal_trap("failed to initialize sync block_on wait");
    block_on_run_guarded(ctx, sw, root_frame, NULL, NULL, NULL, false);
}

int32_t keel_sl_block_on_init(keel_sl_init_fn_t init_fn, void* arg, void* out) {
    if (!init_fn) return 0;
    keel_sl_sync_wait_t* sw = sync_wait_create();
    if (!sw) keel_rt_fatal_trap("failed to initialize sync block_on context");

    keel_task_ctx_t local_ctx;
    keel_task_ctx_init(&local_ctx, KEEL_ASYNC_FRAME_LIMIT);
    block_on_run_guarded(&local_ctx, sw, NULL, init_fn, arg, out, true);
    return 0;
}
