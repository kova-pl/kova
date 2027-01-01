#include "rt_sched_internal.h"
#include "rt_stackless_internal.h"

#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

extern void keel_rt_host_sleep_ms(int64_t ms);

#define CHECK(cond)                                                                                \
    do {                                                                                           \
        if (!(cond)) {                                                                             \
            fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);                        \
            abort();                                                                               \
        }                                                                                          \
    } while (0)

typedef struct {
    keel_coro_frame_hdr_t hdr;
    void* req;
    void* rep;
    int iter;
    int64_t val;
    int64_t status;
    _Atomic int* stop;
    _Atomic int64_t* rtts;
    bool is_ping;
} pp_frame_t;

static int32_t pp_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    pp_frame_t* f = (pp_frame_t*)h;
    while (!atomic_load_explicit(f->stop, memory_order_acquire) || h->state != 0) {
        if (h->state == 0) {
            h->state = 1;
            if (f->is_ping) {
                if (keel_sl_chan_send_init(ctx, (int64_t)(uintptr_t)f->req, f->iter + 1, &f->status)) {
                    return KEEL_POLL_TAILCALL;
                }
            } else {
                if (keel_sl_chan_recv_init(ctx, (int64_t)(uintptr_t)f->req,
                                           (int64_t)(uintptr_t)&f->val, &f->status)) {
                    return KEEL_POLL_TAILCALL;
                }
            }
        }
        if (h->state == 1) {
            h->state = 2;
            if (f->is_ping) {
                if (keel_sl_chan_recv_init(ctx, (int64_t)(uintptr_t)f->rep,
                                           (int64_t)(uintptr_t)&f->val, &f->status)) {
                    return KEEL_POLL_TAILCALL;
                }
            } else {
                if (keel_sl_chan_send_init(ctx, (int64_t)(uintptr_t)f->rep, f->val, &f->status)) {
                    return KEEL_POLL_TAILCALL;
                }
            }
        }
        if (f->is_ping) {
            atomic_fetch_add_explicit(f->rtts, 1, memory_order_relaxed);
        }
        ++f->iter;
        h->state = 0;
        if (atomic_load_explicit(f->stop, memory_order_acquire)) break;
    }
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t pp_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

typedef struct {
    void* req;
    void* rep;
    _Atomic int* stop;
    _Atomic int64_t* rtts;
    bool is_ping;
} pp_arg_t;

static keel_coro_frame_hdr_t* pp_init(keel_task_ctx_t* ctx, void* raw, void* out) {
    (void)out;
    pp_arg_t* a = (pp_arg_t*)raw;
    uint32_t flags = 0;
    pp_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    f->req = a->req;
    f->rep = a->rep;
    f->iter = 0;
    f->val = 0;
    f->status = 0;
    f->stop = a->stop;
    f->rtts = a->rtts;
    f->is_ping = a->is_ping;
    keel_coro_frame_link(ctx, &f->hdr, pp_resume, pp_destroy,
                         a->is_ping ? "fair.ping" : "fair.pong", sizeof(*f), flags);
    return &f->hdr;
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int32_t out;
    int ticks;
    int target;
    _Atomic int* done;
} timer_frame_t;

static int32_t timer_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    timer_frame_t* f = (timer_frame_t*)h;
    while (f->ticks < f->target) {
        if (h->state == 0) {
            h->state = 1;
            if (keel_sl_sleep_init(ctx, 2000000LL, &f->out)) { /* 2 ms */
                return KEEL_POLL_TAILCALL;
            }
        }
        CHECK(f->out == 0);
        ++f->ticks;
        h->state = 0;
    }
    atomic_fetch_add_explicit(f->done, 1, memory_order_release);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t timer_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

typedef struct {
    int target;
    _Atomic int* done;
} timer_arg_t;

static keel_coro_frame_hdr_t* timer_init(keel_task_ctx_t* ctx, void* raw, void* out) {
    (void)out;
    timer_arg_t* a = (timer_arg_t*)raw;
    uint32_t flags = 0;
    timer_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    f->out = 0;
    f->ticks = 0;
    f->target = a->target;
    f->done = a->done;
    keel_coro_frame_link(ctx, &f->hdr, timer_resume, timer_destroy,
                         "fair.timer", sizeof(*f), flags);
    return &f->hdr;
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    int yields;
    _Atomic int* done;
} bg_frame_t;

static int32_t bg_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    bg_frame_t* f = (bg_frame_t*)h;
    while (f->yields < 20) {
        if (h->state == 0) {
            h->state = 1;
            if (keel_sl_yield_init(ctx, NULL)) return KEEL_POLL_TAILCALL;
        }
        ++f->yields;
        h->state = 0;
    }
    atomic_fetch_add_explicit(f->done, 1, memory_order_release);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t bg_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t* bg_init(keel_task_ctx_t* ctx, void* raw, void* out) {
    (void)out;
    uint32_t flags = 0;
    bg_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    f->yields = 0;
    f->done = (_Atomic int*)raw;
    keel_coro_frame_link(ctx, &f->hdr, bg_resume, bg_destroy,
                         "fair.bg", sizeof(*f), flags);
    return &f->hdr;
}

static void native_pp_entry(void* raw) {
    struct native_pp_arg { void* in; void* out; _Atomic int* stop; int n; }* a = raw;
    for (int i = 1; i <= a->n; ++i) {
        CHECK(keel_mpmc_chan_send_wait(a->in, i, NULL, 0) == 1);
        int64_t v = -1;
        CHECK(keel_mpmc_chan_recv_wait(a->out, &v, NULL, 0) == 1);
        CHECK(v == i);
    }
    atomic_store_explicit(a->stop, 1, memory_order_release);
    keel_mpmc_chan_close(a->in);
    keel_mpmc_chan_close(a->out);
}

int main(void) {
    printf("test_vt_lifo_fairness\n");
    void* req = keel_mpmc_chan_create(1);
    void* rep = keel_mpmc_chan_create(1);
    void* sched = keel_sl_sched_create(1, 64);
    CHECK(req && rep && sched);

    kova_sl_wave2_stats_reset();
    _Atomic int stop = 0;
    _Atomic int64_t rtts = 0;
    _Atomic int bg_done = 0;
    _Atomic int timer_done = 0;

    pp_arg_t a_pong = { req, rep, &stop, &rtts, false };
    pp_arg_t a_ping = { req, rep, &stop, &rtts, true };
    timer_arg_t t_arg = { 10, &timer_done };

    CHECK(keel_sl_sched_spawn_frame(sched, (void*)pp_init, &a_pong, NULL) == 0);
    CHECK(keel_sl_sched_spawn_frame(sched, (void*)pp_init, &a_ping, NULL) == 0);
    const int BG = 8;
    for (int i = 0; i < BG; ++i) {
        CHECK(keel_sl_sched_spawn_frame(sched, (void*)bg_init, (void*)&bg_done, NULL) == 0);
    }
    const int TIMERS = 4;
    for (int i = 0; i < TIMERS; ++i) {
        CHECK(keel_sl_sched_spawn_frame(sched, (void*)timer_init, &t_arg, NULL) == 0);
    }

    uint64_t start = keel_monotonic_now_ns();
    while (atomic_load_explicit(&bg_done, memory_order_acquire) < BG ||
           atomic_load_explicit(&timer_done, memory_order_acquire) < TIMERS) {
        CHECK(keel_monotonic_now_ns() - start < 10000000000ULL); /* 10s fail-safe */
        keel_rt_host_sleep_ms(1);
    }
    uint64_t elapsed_ms = (keel_monotonic_now_ns() - start) / 1000000ULL;
    atomic_store_explicit(&stop, 1, memory_order_release);
    keel_mpmc_chan_close(req);
    keel_mpmc_chan_close(rep);
    CHECK(keel_sl_sched_wait_idle(sched, (int64_t)(keel_monotonic_now_ns() + 5000000000ULL)) == 1);

    kova_sl_wave2_stats_t s;
    kova_sl_wave2_stats_read(&s);
    CHECK(atomic_load(&rtts) > 0);
    CHECK(s.lifo_inline_dispatches > 0u);
    CHECK(elapsed_ms < 2000ULL); /* 10x2ms timers should finish well under 2s even under ping-pong! */

    keel_sl_sched_destroy(sched);
    keel_mpmc_chan_destroy(req);
    keel_mpmc_chan_destroy(rep);
    printf("  [OK] pingpong_alongside_bg_and_timers (rtts=%lld elapsed=%llums lifo=%llu)\n",
           (long long)atomic_load(&rtts),
           (unsigned long long)elapsed_ms,
           (unsigned long long)s.lifo_inline_dispatches);

    /* P0-3: Native coro waking stackless peer on W=1 must never strand peer in lifo_slot. */
    keel_ws_sched_t* ws = keel_ws_sched_create(1, 16);
    CHECK(ws != NULL);
    extern void* kova_sl_attach(uintptr_t pool, size_t max_tasks);
    void* sl_sched = kova_sl_attach((uintptr_t)ws, 16);
    CHECK(sl_sched != NULL);
    void* c_in = keel_mpmc_chan_create(1);
    void* c_out = keel_mpmc_chan_create(1);
    CHECK(c_in && c_out);
    _Atomic int n_stop = 0;
    _Atomic int64_t n_rtts = 0;
    pp_arg_t a_sl = { c_in, c_out, &n_stop, &n_rtts, false };
    CHECK(keel_sl_sched_spawn_frame(sl_sched, (void*)pp_init, &a_sl, NULL) == 0);
    struct native_pp_arg { void* in; void* out; _Atomic int* stop; int n; } np = { c_in, c_out, &n_stop, 200 };
    CHECK(keel_ws_sched_spawn(ws, native_pp_entry, &np) == KEEL_SPAWN_OK);
    CHECK(keel_ws_sched_wait_idle(ws, (int64_t)(keel_monotonic_now_ns() + 5000000000ULL)) == 1);
    CHECK(keel_sl_sched_wait_idle(sl_sched, (int64_t)(keel_monotonic_now_ns() + 5000000000ULL)) == 1);
    keel_sl_sched_destroy(sl_sched);
    keel_ws_sched_destroy(ws);
    keel_mpmc_chan_destroy(c_in);
    keel_mpmc_chan_destroy(c_out);
    printf("  [OK] native_coro_lifo_no_deadlock (n=200)\n");
    printf("PASS test_vt_lifo_fairness\n");
    return 0;
}
