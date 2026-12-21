/* M23 Stackless Coroutine Core: Callee-Allocated TaskFrameArena,
 * O(1) Iterative Trampoline, and Sync Dual-Entry Block-On Driver.
 * Kept strictly independent of libkova_rt_core.a so bootstrap / C99 / minimal
 * static links never pull in high-level Kova runtime park wrappers. */
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_keel_abi.h"
#include "keel/runtime/rt_perf_counters.h"
#include "rt_stackless_internal.h"

#include <stdlib.h>
#include <string.h>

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
        const bool cancelling = (f->flags & KEEL_CORO_HDR_CANCELLING) != 0u;
        keel_async_frame_hdr_t* parent_hdr = f->async_hdr.parent;
        keel_coro_frame_hdr_t* parent = frame_parent(f);

        if (cancelling) {
            int32_t dst = f->destroy_fn ? f->destroy_fn(f, ctx) : KEEL_POLL_READY;
            if (dst == KEEL_POLL_PENDING) return KEEL_POLL_PENDING;
            if (dst == KEEL_POLL_TAILCALL) continue;
        } else {
            int32_t st = f->resume_fn ? f->resume_fn(f, ctx) : KEEL_POLL_READY;
            if (st == KEEL_POLL_PENDING) return KEEL_POLL_PENDING;
            if (st == KEEL_POLL_TAILCALL) continue;
            /* KEEL_POLL_READY: capture parent BEFORE destroy_fn frees f. */
            parent_hdr = f->async_hdr.parent;
            parent = frame_parent(f);
            if (f->destroy_fn) {
                int32_t dst = f->destroy_fn(f, ctx);
                if (dst == KEEL_POLL_PENDING) return KEEL_POLL_PENDING;
                if (dst == KEEL_POLL_TAILCALL) continue;
            }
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

static void run_sync_frames(keel_task_ctx_t* ctx, keel_sl_sync_wait_t* sw,
                            keel_task_ctx_t* prev_ctx, keel_task_envelope_64b_t* prev_env) {
    for (;;) {
        int32_t st = keel_sl_trampoline_run(ctx);
        if (st == KEEL_POLL_READY) break;
        uint32_t pk = ctx->park_kind;
        uint64_t dl = ctx->park_deadline_ns;
        ctx->park_kind = KEEL_SL_PARK_NONE;
        ctx->park_deadline_ns = 0;
        // A synchronous entry can itself be running on a stackful task.
        // Park that task, leaving its worker free to run other ready tasks.
        if (keel_current_carrier().hooks->is_coro) {
            keel_task_envelope_swap(prev_env);
            keel_sl_swap_ctx(prev_ctx);
            if (pk == KEEL_SL_PARK_YIELD) {
                keel_coro_yield();
            } else {
                keel_os_mutex_lock(&sw->gate);
                if (!sw->notified) {
                    keel_carrier_waker_t wake = keel_coro_arm_waker();
                    sw->carrier = wake;
                    keel_os_mutex_unlock(&sw->gate);
                    (void)keel_coro_park_with_waker(wake, dl);
                    keel_coro_disarm_waker(wake);
                    keel_os_mutex_lock(&sw->gate);
                    sw->carrier = (keel_carrier_waker_t){0};
                    keel_waker_release(wake);
                }
                sw->notified = false;
                keel_os_mutex_unlock(&sw->gate);
            }
            keel_sl_swap_ctx(ctx);
            keel_task_envelope_swap(&ctx->envelope);
            continue;
        }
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

static void sync_wait_drop(keel_sl_sync_wait_t* sw) {
    if (!sw) return;
    if (atomic_fetch_sub_explicit(&sw->refs, 1, memory_order_acq_rel) == 1) {
        keel_os_cond_destroy(&sw->cond);
        keel_os_mutex_destroy(&sw->gate);
        free(sw);
    }
}

static void copy_trap_message(char* dst, size_t cap, const char* src) {
    if (!dst || cap == 0) return;
    if (!src) src = "unknown trap";
    size_t len = 0;
    while (len + 1 < cap && src[len] != '\0') ++len;
    if (len > 0) memcpy(dst, src, len);
    dst[len] = '\0';
}

typedef struct {
    keel_task_ctx_t* ctx;
    keel_sl_sync_wait_t* sw;
    keel_sl_sync_wait_t* prev_sw;
    keel_task_ctx_t* prev_ctx;
    keel_task_envelope_64b_t* prev_env;
    keel_cleanup_node_t* prev_ctx_cleanup_top;
    struct keel_isolation_frame* prev_ctx_isolation_top;
    uint8_t prev_is_sync;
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
        bool need_ctx_cleanup = (reason != KEEL_CLEANUP_NORMAL) ||
                                ctx->active_frame != NULL ||
                                ctx->frame_head != NULL ||
                                ctx->park_cancel_fn != NULL ||
                                ctx->park_kind != KEEL_SL_PARK_NONE ||
                                (ctx != g->prev_ctx && ctx->cleanup_top != g->prev_ctx_cleanup_top);
        if (need_ctx_cleanup) {
            keel_task_ctx_t* saved_tls = keel_sl_swap_ctx(ctx);
            keel_task_envelope_64b_t* saved_env = keel_task_envelope_swap(&ctx->envelope);

            if (ctx != g->prev_ctx && ctx->cleanup_top != g->prev_ctx_cleanup_top) {
                keel_cleanup_unwind_to(g->prev_ctx_cleanup_top, reason);
                ctx->isolation.isolation_top = g->prev_ctx_isolation_top;
            }
            if (ctx->park_cancel_fn) {
                void (*cancel_fn)(void*) = ctx->park_cancel_fn;
                void* cancel_arg = ctx->park_cancel_arg;
                ctx->park_cancel_fn = NULL;
                ctx->park_cancel_arg = NULL;
                cancel_fn(cancel_arg);
            }
            if (ctx->active_frame) {
                (void)keel_sl_trampoline_cancel(ctx);
            }
            ctx->active_frame = NULL;
            ctx->frame_head = NULL;
            ctx->park_kind = KEEL_SL_PARK_NONE;
            ctx->park_deadline_ns = 0;
            ctx->wait_op = (keel_wait_op_t){0};
            ctx->wait_node = (keel_carrier_wait_node_t){0};

            keel_task_envelope_swap(saved_env);
            keel_sl_swap_ctx(saved_tls);
        } else {
            ctx->wait_op = (keel_wait_op_t){0};
            ctx->wait_node = (keel_carrier_wait_node_t){0};
        }
    }

    if (g->swapped) {
        g->swapped = false;
        keel_task_envelope_swap(g->prev_env);
        keel_sl_swap_ctx(g->prev_ctx);
    }

    if (ctx) {
        ctx->sync_wait = g->prev_sw;
        ctx->is_sync_block_on = g->prev_is_sync;
    }

    if (sw) {
        g->sw = NULL;
        sync_wait_drop(sw);
    }

    if (g->destroy_ctx && ctx) {
        g->destroy_ctx = false;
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

static int64_t block_on_frame_entry(void* raw) {
    block_on_run_arg_t* a = (block_on_run_arg_t*)raw;
    run_sync_frames(a->ctx, a->sw, a->prev_ctx, a->prev_env);
    return 0;
}

static int64_t block_on_init_entry(void* raw) {
    block_on_run_arg_t* a = (block_on_run_arg_t*)raw;
    keel_coro_frame_hdr_t* root = a->init_fn(a->ctx, a->arg, a->out);
    if (root) {
        a->ctx->active_frame = root;
        a->ctx->frame_head = &root->async_hdr;
        run_sync_frames(a->ctx, a->sw, a->prev_ctx, a->prev_env);
    }
    return 0;
}

void keel_sl_block_on_frame(keel_task_ctx_t* ctx, keel_coro_frame_hdr_t* root_frame) {
    if (!ctx) return;
    keel_sl_sync_wait_t* sw = sync_wait_create();
    if (!sw) keel_rt_fatal_trap("failed to initialize sync block_on wait");

    block_on_guard_t guard = {
        .ctx = ctx,
        .sw = sw,
        .prev_sw = ctx->sync_wait,
        .prev_is_sync = ctx->is_sync_block_on,
        .destroy_ctx = false,
    };

    keel_cleanup_node_t guard_node;
    keel_cleanup_push(&guard_node, KEEL_CLEANUP_KIND_DEFER, block_on_guard_cleanup, &guard);

    ctx->sync_wait = sw;
    ctx->is_sync_block_on = 1;
    if (root_frame) {
        ctx->active_frame = root_frame;
        ctx->frame_head = &root_frame->async_hdr;
    }

    guard.prev_ctx = keel_sl_swap_ctx(ctx);
    guard.prev_env = keel_task_envelope_swap(&ctx->envelope);
    guard.swapped = true;
    guard.prev_ctx_cleanup_top = ctx->cleanup_top;
    guard.prev_ctx_isolation_top = ctx->isolation.isolation_top;

    block_on_run_arg_t run_arg = {
        .ctx = ctx,
        .sw = sw,
        .prev_ctx = guard.prev_ctx,
        .prev_env = guard.prev_env,
    };
    keel_trap_info_t trap_info = {0};
    bool ok = keel_rt_isolate_call(block_on_frame_entry, &run_arg, NULL, NULL, NULL, &trap_info);
    if (!ok) {
        char trap_msg[256];
        copy_trap_message(trap_msg, sizeof(trap_msg), trap_info.message);
        block_on_guard_cleanup(&guard, KEEL_CLEANUP_TRAP);
        keel_cleanup_pop(&guard_node);
        keel_trap_with_kind(trap_info.kind, trap_msg);
    }

    block_on_guard_cleanup(&guard, KEEL_CLEANUP_NORMAL);
    keel_cleanup_pop(&guard_node);
}

int32_t keel_sl_block_on_init(keel_sl_init_fn_t init_fn, void* arg, void* out) {
    if (!init_fn) return 0;
    keel_sl_sync_wait_t* sw = sync_wait_create();
    if (!sw) keel_rt_fatal_trap("failed to initialize sync block_on context");

    keel_task_ctx_t local_ctx;
    keel_task_ctx_init(&local_ctx, KEEL_ASYNC_FRAME_LIMIT);

    block_on_guard_t guard = {
        .ctx = &local_ctx,
        .sw = sw,
        .prev_sw = NULL,
        .prev_is_sync = 0,
        .destroy_ctx = true,
    };

    keel_cleanup_node_t guard_node;
    keel_cleanup_push(&guard_node, KEEL_CLEANUP_KIND_DEFER, block_on_guard_cleanup, &guard);

    local_ctx.sync_wait = sw;
    local_ctx.is_sync_block_on = 1;

    guard.prev_ctx = keel_sl_swap_ctx(&local_ctx);
    guard.prev_env = keel_task_envelope_swap(&local_ctx.envelope);
    guard.swapped = true;
    guard.prev_ctx_cleanup_top = local_ctx.cleanup_top;
    guard.prev_ctx_isolation_top = local_ctx.isolation.isolation_top;

    block_on_run_arg_t run_arg = {
        .ctx = &local_ctx,
        .sw = sw,
        .prev_ctx = guard.prev_ctx,
        .prev_env = guard.prev_env,
        .init_fn = init_fn,
        .arg = arg,
        .out = out,
    };
    keel_trap_info_t trap_info = {0};
    bool ok = keel_rt_isolate_call(block_on_init_entry, &run_arg, NULL, NULL, NULL, &trap_info);
    if (!ok) {
        char trap_msg[256];
        copy_trap_message(trap_msg, sizeof(trap_msg), trap_info.message);
        block_on_guard_cleanup(&guard, KEEL_CLEANUP_TRAP);
        keel_cleanup_pop(&guard_node);
        keel_trap_with_kind(trap_info.kind, trap_msg);
    }

    block_on_guard_cleanup(&guard, KEEL_CLEANUP_NORMAL);
    keel_cleanup_pop(&guard_node);
    return 0;
}
