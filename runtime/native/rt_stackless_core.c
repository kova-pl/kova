/* M23 Stackless Coroutine Core: Callee-Allocated TaskFrameArena,
 * O(1) Iterative Trampoline, and Sync Dual-Entry Block-On Driver.
 * Kept strictly independent of libkova_rt_core.a so bootstrap / C99 / minimal
 * static links never pull in high-level Kova runtime park wrappers. */
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_perf_counters.h"
#include "rt_stackless_internal.h"

#include <stdlib.h>

/* ============================================================
 * 1. Callee-Allocated TaskFrameArena & Frame Header Helpers
 * ============================================================ */

void* keel_task_frame_alloc(keel_task_ctx_t* ctx, size_t bytes, uint32_t* out_flags) {
    const size_t minimum = bytes ? bytes : 1;
    const bool want_heap = !ctx || (out_flags && (*out_flags & KEEL_CORO_HDR_HEAP_FALLBACK) != 0);
    if (want_heap) {
        if (out_flags) *out_flags |= KEEL_CORO_HDR_HEAP_FALLBACK;
        void* ptr = malloc(minimum);
        if (ptr) keel_perf_record_frame_size(minimum);
        return ptr;
    }
    if (out_flags) *out_flags &= ~KEEL_CORO_HDR_HEAP_FALLBACK;
    if (ctx->arena.limit == 0 && ctx->arena.current == NULL) {
        ctx->arena.limit = KEEL_ASYNC_FRAME_LIMIT;
    }
    void* ptr = keel_async_slab_alloc(&ctx->arena, bytes);
    if (ptr) keel_perf_record_frame_size(minimum);
    return ptr;
}

void keel_task_frame_free(keel_task_ctx_t* ctx, void* frame, size_t bytes, uint32_t flags) {
    if (!frame) return;
    if (!ctx || (flags & KEEL_CORO_HDR_HEAP_FALLBACK) != 0) {
        free(frame);
        return;
    }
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

static inline keel_coro_frame_hdr_t* frame_parent(const keel_coro_frame_hdr_t* f) {
    keel_async_frame_hdr_t* parent_hdr = f->async_hdr.parent;
    return parent_hdr
        ? (keel_coro_frame_hdr_t*)((char*)parent_hdr - offsetof(keel_coro_frame_hdr_t, async_hdr))
        : NULL;
}

/* ============================================================
 * 2. O(1) Iterative Trampoline & Sync Dual-Entry Driver
 * ============================================================ */

int32_t keel_sl_trampoline_run(keel_task_ctx_t* ctx) {
    if (!ctx) return KEEL_POLL_READY;
    while (ctx->active_frame != NULL) {
        keel_coro_frame_hdr_t* f = ctx->active_frame;
        ctx->frame_head = &f->async_hdr;
        int32_t st = (f->flags & KEEL_CORO_HDR_CANCELLING)
            ? (f->destroy_fn ? f->destroy_fn(f, ctx) : KEEL_POLL_READY)
            : (f->resume_fn ? f->resume_fn(f, ctx) : KEEL_POLL_READY);
        if (st == KEEL_POLL_PENDING) return KEEL_POLL_PENDING;
        if (st == KEEL_POLL_TAILCALL) continue;
        /* KEEL_POLL_READY: capture parent BEFORE destroy_fn frees f. */
        keel_async_frame_hdr_t* parent_hdr = f->async_hdr.parent;
        keel_coro_frame_hdr_t* parent = frame_parent(f);
        if ((f->flags & KEEL_CORO_HDR_CANCELLING) == 0u && f->destroy_fn) {
            int32_t dst = f->destroy_fn(f, ctx);
            if (dst == KEEL_POLL_PENDING) return KEEL_POLL_PENDING;
            if (dst == KEEL_POLL_TAILCALL) continue;
        }
        ctx->active_frame = parent;
        ctx->frame_head = parent_hdr;
    }
    return KEEL_POLL_READY;
}

int32_t keel_sl_trampoline_cancel(keel_task_ctx_t* ctx) {
    if (!ctx) return KEEL_POLL_READY;
    while (ctx->active_frame != NULL) {
        keel_coro_frame_hdr_t* f = ctx->active_frame;
        ctx->frame_head = &f->async_hdr;
        f->flags |= KEEL_CORO_HDR_CANCELLING;
        keel_async_frame_hdr_t* parent_hdr = f->async_hdr.parent;
        keel_coro_frame_hdr_t* parent = frame_parent(f);
        int32_t st = f->destroy_fn ? f->destroy_fn(f, ctx) : KEEL_POLL_READY;
        if (st == KEEL_POLL_PENDING) return KEEL_POLL_PENDING;
        if (st == KEEL_POLL_TAILCALL) continue;
        ctx->active_frame = parent;
        ctx->frame_head = parent_hdr;
    }
    return KEEL_POLL_READY;
}

void keel_sl_block_on_frame(keel_task_ctx_t* ctx, keel_coro_frame_hdr_t* root_frame) {
    if (!ctx) return;
    keel_sl_sync_wait_t* sw = calloc(1, sizeof(*sw));
    if (!sw) keel_rt_fatal_trap("out of memory allocating sync block_on wait");
    if (!keel_os_mutex_init(&sw->gate)) {
        free(sw);
        keel_rt_fatal_trap("failed to initialize sync block_on mutex");
    }
    if (!keel_os_cond_init(&sw->cond)) {
        keel_os_mutex_destroy(&sw->gate);
        free(sw);
        keel_rt_fatal_trap("failed to initialize sync block_on cond");
    }
    atomic_init(&sw->refs, 1);

    keel_sl_sync_wait_t* prev_sw = ctx->sync_wait;
    uint8_t prev_is_sync = ctx->is_sync_block_on;
    ctx->sync_wait = sw;
    ctx->is_sync_block_on = 1;
    if (root_frame) {
        ctx->active_frame = root_frame;
        ctx->frame_head = &root_frame->async_hdr;
    }

    keel_task_ctx_t* prev_ctx = keel_sl_swap_ctx(ctx);
    keel_task_envelope_64b_t* prev_env = keel_task_envelope_swap(&ctx->envelope);

    for (;;) {
        int32_t st = keel_sl_trampoline_run(ctx);
        if (st == KEEL_POLL_READY) break;
        uint32_t pk = ctx->park_kind;
        uint64_t dl = ctx->park_deadline_ns;
        ctx->park_kind = KEEL_SL_PARK_NONE;
        ctx->park_deadline_ns = 0;
        if (pk == KEEL_SL_PARK_YIELD) {
            keel_wait_spin_yield();
            continue;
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
    }

    keel_task_envelope_swap(prev_env);
    keel_sl_swap_ctx(prev_ctx);
    ctx->sync_wait = prev_sw;
    ctx->is_sync_block_on = prev_is_sync;

    if (atomic_fetch_sub_explicit(&sw->refs, 1, memory_order_acq_rel) == 1) {
        keel_os_cond_destroy(&sw->cond);
        keel_os_mutex_destroy(&sw->gate);
        free(sw);
    }
}

int32_t keel_sl_block_on_init(keel_sl_init_fn_t init_fn, void* arg, void* out) {
    if (!init_fn) return 0;
    keel_task_ctx_t local_ctx;
    keel_task_ctx_init(&local_ctx, KEEL_ASYNC_FRAME_LIMIT);
    keel_sl_sync_wait_t* sw = calloc(1, sizeof(*sw));
    if (!sw || !keel_os_mutex_init(&sw->gate) || !keel_os_cond_init(&sw->cond)) {
        keel_rt_fatal_trap("failed to initialize sync block_on context");
    }
    atomic_init(&sw->refs, 1);
    local_ctx.sync_wait = sw;
    local_ctx.is_sync_block_on = 1;
    keel_cancel_shield_state_t sh = keel_task_shield_state();
    if (sh.depth > 0) {
        local_ctx.cancel_shield_depth = sh.depth;
        local_ctx.cancel_shield_deadline = sh.deadline_ns;
        local_ctx.shield_cancel.deadline_ns = sh.deadline_ns > INT64_MAX ? INT64_MAX : (int64_t)sh.deadline_ns;
    }

    keel_task_ctx_t* prev_ctx = keel_sl_swap_ctx(&local_ctx);
    keel_task_envelope_64b_t* prev_env = keel_task_envelope_swap(&local_ctx.envelope);
    keel_coro_frame_hdr_t* root = init_fn(&local_ctx, arg, out);
    if (root) {
        local_ctx.active_frame = root;
        local_ctx.frame_head = &root->async_hdr;
        for (;;) {
            int32_t st = keel_sl_trampoline_run(&local_ctx);
            if (st == KEEL_POLL_READY) break;
            uint32_t pk = local_ctx.park_kind;
            uint64_t dl = local_ctx.park_deadline_ns;
            local_ctx.park_kind = KEEL_SL_PARK_NONE;
            local_ctx.park_deadline_ns = 0;
            if (pk == KEEL_SL_PARK_YIELD) {
                keel_wait_spin_yield();
                continue;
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
        }
    }
    keel_task_envelope_swap(prev_env);
    keel_sl_swap_ctx(prev_ctx);
    local_ctx.sync_wait = NULL;
    if (atomic_fetch_sub_explicit(&sw->refs, 1, memory_order_acq_rel) == 1) {
        keel_os_cond_destroy(&sw->cond);
        keel_os_mutex_destroy(&sw->gate);
        free(sw);
    }
    keel_task_ctx_destroy(&local_ctx);
    return 0;
}
