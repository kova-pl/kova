#include "rt_sched_internal.h"
#include "rt_stackless_internal.h"

#include <pthread.h>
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

static void test_basic_drain_on_close(void) {
    void* ch = keel_mpmc_chan_create(1);
    CHECK(ch != NULL && kova_chan1_is(ch));

    int64_t val = -1;
    int32_t st = -1;
    CHECK(!keel_mpmc_chan_try_recv(ch, &val));
    CHECK(!keel_mpmc_chan_try_recv_status(ch, &val, &st) && st == 0);

    CHECK(keel_mpmc_chan_try_send(ch, 42));
    /* Full channel rejects second send. */
    CHECK(!keel_mpmc_chan_try_send(ch, 99));
    CHECK(!keel_mpmc_chan_try_send_status(ch, 99, &st) && st == 0);

    /* Close with buffered value: buffered value MUST remain readable! */
    keel_mpmc_chan_close(ch);
    CHECK(keel_mpmc_chan_try_send_status(ch, 77, &st) && st == 4); /* CLOSED */
    CHECK(keel_mpmc_chan_try_recv_status(ch, &val, &st) && st == 1 && val == 42);
    /* Subsequent recv MUST return CLOSED! */
    CHECK(keel_mpmc_chan_try_recv_status(ch, &val, &st) && st == 4);

    keel_mpmc_chan_destroy(ch);
    printf("  [OK] basic_drain_on_close\n");
}

static void test_permits_and_close(void) {
    void* ch = keel_mpmc_chan_create_with_permits(1);
    CHECK(ch != NULL && kova_chan1_is(ch));

    /* Reserve occupies the single slot capacity. */
    CHECK(keel_mpmc_chan_reserve_wait(ch, NULL, 0) == 1);
    CHECK(!keel_mpmc_chan_try_send(ch, 100));
    /* Closing while permit is outstanding must NOT close an empty recv yet. */
    keel_mpmc_chan_close(ch);
    int64_t out = -1;
    int32_t st = -1;
    CHECK(!keel_mpmc_chan_try_recv_status(ch, &out, &st) && st == 0);

    /* Finish permit with send=true -> buffered value readable even after close! */
    keel_mpmc_chan_finish_permit(ch, true, 12345);
    CHECK(keel_mpmc_chan_try_recv_status(ch, &out, &st) && st == 1 && out == 12345);
    CHECK(keel_mpmc_chan_try_recv_status(ch, &out, &st) && st == 4);

    /* Drop permit (send=false) keeps capacity free & closes cleanly. */
    keel_mpmc_chan_destroy(ch);

    void* ch2 = keel_mpmc_chan_create_with_permits(1);
    CHECK(keel_mpmc_chan_reserve_wait(ch2, NULL, 0) == 1);
    keel_mpmc_chan_close(ch2);
    keel_mpmc_chan_finish_permit(ch2, false, 0);
    CHECK(keel_mpmc_chan_try_recv_status(ch2, &out, &st) && st == 4);
    keel_mpmc_chan_destroy(ch2);
    printf("  [OK] permits_and_close\n");
}

typedef struct {
    void* ch;
    int n;
    _Atomic int64_t* sum;
    _Atomic int* errors;
} sr_arg_t;

static void* sender_fn(void* raw) {
    sr_arg_t* a = (sr_arg_t*)raw;
    for (int i = 1; i <= a->n; ++i) {
        int32_t st = keel_mpmc_chan_send_wait(a->ch, i, NULL, 0);
        if (st != 1) atomic_fetch_add(a->errors, 1);
    }
    return NULL;
}

static void* recv_fn(void* raw) {
    sr_arg_t* a = (sr_arg_t*)raw;
    for (int i = 1; i <= a->n; ++i) {
        int64_t v = 0;
        int32_t st = keel_mpmc_chan_recv_wait(a->ch, &v, NULL, 0);
        if (st != 1) atomic_fetch_add(a->errors, 1);
        else atomic_fetch_add(a->sum, v);
    }
    return NULL;
}

static void test_fifo_and_multithread_mpmc(void) {
    void* ch = keel_mpmc_chan_create(1);
    const int N = 2000;
    _Atomic int64_t sum = 0;
    _Atomic int errors = 0;
    sr_arg_t sarg = { ch, N, &sum, &errors };
    pthread_t s[2], r[2];
    for (int i = 0; i < 2; ++i) {
        CHECK(pthread_create(&s[i], NULL, sender_fn, &sarg) == 0);
        CHECK(pthread_create(&r[i], NULL, recv_fn, &sarg) == 0);
    }
    for (int i = 0; i < 2; ++i) {
        pthread_join(s[i], NULL);
        pthread_join(r[i], NULL);
    }
    CHECK(atomic_load(&errors) == 0);
    CHECK(atomic_load(&sum) == (int64_t)N * (N + 1));
    keel_mpmc_chan_destroy(ch);
    printf("  [OK] fifo_and_multithread_mpmc\n");
}

typedef struct {
    int32_t kind;
    void* resource;
    int64_t payload;
} test_sel_arm_t;

typedef struct {
    void* ch1;
    void* ch2;
    int64_t* out;
    int32_t rc;
    size_t winner;
} sel_arg_t;

static void* select_waiter(void* raw) {
    sel_arg_t* a = (sel_arg_t*)raw;
    keel_select_arm_t arms[2] = {
        { .kind = KEEL_SELECT_RECV, .as.recv = { .channel = a->ch1, .out = a->out } },
        { .kind = KEEL_SELECT_RECV, .as.recv = { .channel = a->ch2, .out = a->out } },
    };
    a->rc = (int32_t)keel_select_wait(arms, 2, NULL, 0, &a->winner);
    return NULL;
}

static void test_select_winner_first(void) {
    for (int iter = 0; iter < 200; ++iter) {
        void* ch1 = keel_mpmc_chan_create(1);
        void* ch2 = keel_mpmc_chan_create(1);
        int64_t val = -1;
        sel_arg_t sa = { ch1, ch2, &val, -1, 99 };
        pthread_t th;
        CHECK(pthread_create(&th, NULL, select_waiter, &sa) == 0);
        keel_rt_host_sleep_ms(0);
        /* Race direct sends on BOTH capacity-1 channels against a single select! */
        int32_t r1 = keel_mpmc_chan_try_send(ch1, 111);
        int32_t r2 = keel_mpmc_chan_try_send(ch2, 222);
        CHECK(r1 && r2);
        pthread_join(th, NULL);
        CHECK(sa.rc == 1);
        CHECK((sa.winner == 0 && val == 111) || (sa.winner == 1 && val == 222));
        /* The LOSING channel MUST STILL hold its value (winner-first invariant!). */
        int64_t leftover = -1;
        if (sa.winner == 0) {
            CHECK(keel_mpmc_chan_try_recv(ch2, &leftover) && leftover == 222);
            CHECK(!keel_mpmc_chan_try_recv(ch1, &leftover));
        } else {
            CHECK(keel_mpmc_chan_try_recv(ch1, &leftover) && leftover == 111);
            CHECK(!keel_mpmc_chan_try_recv(ch2, &leftover));
        }
        keel_mpmc_chan_destroy(ch1);
        keel_mpmc_chan_destroy(ch2);
    }
    printf("  [OK] select_winner_first\n");
}

/* Stackless task that parks on Channel(1) to verify shutdown discovery via live-task registry
 * (NOT linked in S_WAIT!). */
typedef struct {
    keel_coro_frame_hdr_t hdr;
    void* ch;
    int64_t val;
    int64_t status;
    _Atomic int* parked;
    _Atomic int* canceled;
} parked_task_frame_t;

static int32_t parked_task_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    parked_task_frame_t* f = (parked_task_frame_t*)h;
    if (h->state == 0) {
        h->state = 1;
        atomic_fetch_add_explicit(f->parked, 1, memory_order_release);
        if (keel_sl_chan_recv_init(ctx, (int64_t)(uintptr_t)f->ch,
                                   (int64_t)(uintptr_t)&f->val, &f->status)) {
            return KEEL_POLL_TAILCALL;
        }
    }
    if (f->status == 2 || f->status == 4) atomic_fetch_add_explicit(f->canceled, 1, memory_order_relaxed);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t parked_task_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    parked_task_frame_t* f = (parked_task_frame_t*)h;
    if ((h->flags & KEEL_CORO_HDR_COMPLETED) == 0u) {
        atomic_fetch_add_explicit(f->canceled, 1, memory_order_relaxed);
    }
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

typedef struct {
    void* ch;
    _Atomic int* parked;
    _Atomic int* canceled;
} parked_task_arg_t;

static keel_coro_frame_hdr_t* parked_task_init(keel_task_ctx_t* ctx, void* raw, void* out) {
    (void)out;
    parked_task_arg_t* a = (parked_task_arg_t*)raw;
    uint32_t flags = 0;
    parked_task_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    f->ch = a->ch;
    f->val = 0;
    f->status = 0;
    f->parked = a->parked;
    f->canceled = a->canceled;
    keel_coro_frame_link(ctx, &f->hdr, parked_task_resume, parked_task_destroy,
                         "test.parked_chan1", sizeof(*f), flags);
    return &f->hdr;
}

static void test_shutdown_discovers_parked_chan1_tasks(void) {
    void* ch = keel_mpmc_chan_create(1);
    void* sched = keel_sl_sched_create(4, 256);
    CHECK(ch && sched);
    _Atomic int parked = 0;
    _Atomic int canceled = 0;
    parked_task_arg_t arg = { ch, &parked, &canceled };
    const int N = 200;
    for (int i = 0; i < N; ++i) {
        CHECK(keel_sl_sched_spawn_frame(sched, (void*)parked_task_init, &arg, NULL) == 0);
    }
    while (atomic_load_explicit(&parked, memory_order_acquire) < N) {
        keel_rt_host_sleep_ms(1);
    }
    keel_rt_host_sleep_ms(5);
    /* Destroy scheduler WITHOUT closing channel: live-task registry MUST discover & cancel all 200! */
    keel_sl_sched_destroy(sched);
    CHECK(atomic_load_explicit(&canceled, memory_order_acquire) == N);
    keel_mpmc_chan_destroy(ch);
    printf("  [OK] shutdown_discovers_parked_chan1_tasks (N=%d)\n", N);
}

/* Pure Channel(1) stackless ping-pong verifying 0 S_GATE acquisitions! */
typedef struct {
    keel_coro_frame_hdr_t hdr;
    void* req;
    void* rep;
    int iter;
    int count;
    int64_t val;
    int64_t status;
    int64_t checksum;
    _Atomic int64_t* out_checksum;
    bool is_ping;
} pp_frame_t;

static int32_t pp_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    pp_frame_t* f = (pp_frame_t*)h;
    while (f->iter < f->count) {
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
            CHECK(f->status == 1);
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
        CHECK(f->status == 1);
        if (f->is_ping) {
            CHECK(f->val == f->iter + 1);
            f->checksum += f->val;
        }
        ++f->iter;
        h->state = 0;
    }
    if (f->is_ping && f->out_checksum) {
        atomic_store_explicit(f->out_checksum, f->checksum, memory_order_release);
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
    int count;
    bool is_ping;
    _Atomic int64_t* out_checksum;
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
    f->count = a->count;
    f->val = 0;
    f->status = 0;
    f->checksum = 0;
    f->out_checksum = a->out_checksum;
    f->is_ping = a->is_ping;
    keel_coro_frame_link(ctx, &f->hdr, pp_resume, pp_destroy,
                         a->is_ping ? "test.pp_ping" : "test.pp_pong", sizeof(*f), flags);
    return &f->hdr;
}

static void test_zero_sgate_pingpong(void) {
    void* req = keel_mpmc_chan_create(1);
    void* rep = keel_mpmc_chan_create(1);
    void* sched = keel_sl_sched_create(1, 16);
    CHECK(req && rep && sched);

    kova_sl_wave2_stats_reset();
    _Atomic int64_t checksum = 0;
    const int N = 5000;
    pp_arg_t a_pong = { req, rep, N, false, NULL };
    pp_arg_t a_ping = { req, rep, N, true, &checksum };
    CHECK(keel_sl_sched_spawn_frame(sched, (void*)pp_init, &a_pong, NULL) == 0);
    CHECK(keel_sl_sched_spawn_frame(sched, (void*)pp_init, &a_ping, NULL) == 0);
    CHECK(keel_sl_sched_wait_idle(sched, 0) == 1);
    CHECK(atomic_load(&checksum) == (int64_t)N * (N + 1) / 2);

    kova_sl_wave2_stats_t s;
    kova_sl_wave2_stats_read(&s);
    CHECK(s.sched_gate_park == 0u);
    CHECK(s.sched_gate_wake == 0u);
    CHECK(s.sched_gate_resume_drain == 0u);
    CHECK(s.chan1_compact_parks > 0u);
    CHECK(s.chan1_direct_handoffs > 0u);
    CHECK(s.chan1_generic_waits == 0u);
    CHECK(s.lifo_inline_dispatches > 0u);

    keel_sl_sched_destroy(sched);
    keel_mpmc_chan_destroy(req);
    keel_mpmc_chan_destroy(rep);
    printf("  [OK] zero_sgate_pingpong (gate_p=%llu gate_w=%llu gate_d=%llu ch1_park=%llu lifo=%llu)\n",
           (unsigned long long)s.sched_gate_park,
           (unsigned long long)s.sched_gate_wake,
           (unsigned long long)s.sched_gate_resume_drain,
           (unsigned long long)s.chan1_compact_parks,
           (unsigned long long)s.lifo_inline_dispatches);
}

int main(void) {
    printf("test_vt_channel_single\n");
    test_basic_drain_on_close();
    test_permits_and_close();
    test_fifo_and_multithread_mpmc();
    test_select_winner_first();
    test_shutdown_discovers_parked_chan1_tasks();
    test_zero_sgate_pingpong();
    printf("PASS test_vt_channel_single\n");
    return 0;
}
