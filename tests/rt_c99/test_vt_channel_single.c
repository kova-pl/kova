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

static void* recv_once_thread(void* raw) {
    struct { void* ch; _Atomic int* started; _Atomic int32_t* st; _Atomic int64_t* val; }* a = raw;
    atomic_store_explicit(a->started, 1, memory_order_release);
    int64_t v = -1;
    int32_t s = keel_mpmc_chan_recv_wait(a->ch, &v, NULL, 0);
    atomic_store_explicit(a->val, v, memory_order_relaxed);
    atomic_store_explicit(a->st, s, memory_order_release);
    return NULL;
}

static void* send_once_thread(void* raw) {
    struct { void* ch; int64_t val; _Atomic int* started; _Atomic int32_t* st; }* a = raw;
    atomic_store_explicit(a->started, 1, memory_order_release);
    int32_t s = keel_mpmc_chan_send_wait(a->ch, a->val, NULL, 0);
    atomic_store_explicit(a->st, s, memory_order_release);
    return NULL;
}

static void test_r1_p0_5_permit_and_close_drain(void) {
    /* P0-5(a): permit.abort() with queued receiver R + queued sender S(99). */
    void* ch = kova_chan1_create(true);
    CHECK(ch != NULL);
    CHECK(kova_chan1_try_op(ch, true, true, 0, NULL) == 1); /* reserve permit */
    struct { void* ch; _Atomic int* started; _Atomic int32_t* st; _Atomic int64_t* val; } ra;
    struct { void* ch; int64_t val; _Atomic int* started; _Atomic int32_t* st; } sa;
    _Atomic int r_started = 0, s_started = 0;
    _Atomic int32_t r_st = 0, s_st = 0;
    _Atomic int64_t r_val = -1;
    ra.ch = ch; ra.started = &r_started; ra.st = &r_st; ra.val = &r_val;
    sa.ch = ch; sa.val = 99; sa.started = &s_started; sa.st = &s_st;
    pthread_t tr, ts;
    CHECK(pthread_create(&tr, NULL, recv_once_thread, &ra) == 0);
    CHECK(pthread_create(&ts, NULL, send_once_thread, &sa) == 0);
    while (!atomic_load(&r_started) || !atomic_load(&s_started)) keel_rt_host_sleep_ms(1);
    keel_rt_host_sleep_ms(5);
    kova_chan1_finish_permit(ch, false, 0); /* abort permit */
    pthread_join(tr, NULL);
    pthread_join(ts, NULL);
    CHECK(atomic_load(&r_st) == 1 && atomic_load(&r_val) == 99);
    CHECK(atomic_load(&s_st) == 1);
    kova_chan1_destroy(ch);

    /* P0-5(b): permit.send(77) after close() with 2 queued receivers R1, R2. */
    void* ch2 = kova_chan1_create(true);
    CHECK(kova_chan1_try_op(ch2, true, true, 0, NULL) == 1);
    _Atomic int r1s = 0, r2s = 0;
    _Atomic int32_t r1st = 0, r2st = 0;
    _Atomic int64_t r1v = -1, r2v = -1;
    ra.ch = ch2; ra.started = &r1s; ra.st = &r1st; ra.val = &r1v;
    struct { void* ch; _Atomic int* started; _Atomic int32_t* st; _Atomic int64_t* val; } ra2 =
        { ch2, &r2s, &r2st, &r2v };
    pthread_t tr1, tr2;
    CHECK(pthread_create(&tr1, NULL, recv_once_thread, &ra) == 0);
    CHECK(pthread_create(&tr2, NULL, recv_once_thread, &ra2) == 0);
    while (!atomic_load(&r1s) || !atomic_load(&r2s)) keel_rt_host_sleep_ms(1);
    keel_rt_host_sleep_ms(5);
    kova_chan1_close(ch2);
    kova_chan1_finish_permit(ch2, true, 77);
    pthread_join(tr1, NULL);
    pthread_join(tr2, NULL);
    int ready_n = (atomic_load(&r1st) == 1) + (atomic_load(&r2st) == 1);
    int closed_n = (atomic_load(&r1st) == 4) + (atomic_load(&r2st) == 4);
    CHECK(ready_n == 1 && closed_n == 1);
    CHECK((atomic_load(&r1st) == 1 ? atomic_load(&r1v) : atomic_load(&r2v)) == 77);
    kova_chan1_destroy(ch2);

    /* P0-5(c): >16 waiters (32) drained on close after permit abort. */
    void* ch3 = kova_chan1_create(true);
    CHECK(kova_chan1_try_op(ch3, true, true, 0, NULL) == 1);
    enum { WAITERS = 32 };
    struct { void* ch; _Atomic int* started; _Atomic int32_t* st; _Atomic int64_t* val; } rargs[WAITERS];
    _Atomic int ws[WAITERS];
    _Atomic int32_t wst[WAITERS];
    _Atomic int64_t wv[WAITERS];
    pthread_t wth[WAITERS];
    for (int i = 0; i < WAITERS; ++i) {
        atomic_init(&ws[i], 0);
        atomic_init(&wst[i], 0);
        atomic_init(&wv[i], -1);
        rargs[i].ch = ch3; rargs[i].started = &ws[i]; rargs[i].st = &wst[i]; rargs[i].val = &wv[i];
        CHECK(pthread_create(&wth[i], NULL, recv_once_thread, &rargs[i]) == 0);
    }
    for (int i = 0; i < WAITERS; ++i) while (!atomic_load(&ws[i])) keel_rt_host_sleep_ms(1);
    keel_rt_host_sleep_ms(10);
    kova_chan1_close(ch3);
    kova_chan1_finish_permit(ch3, false, 0); /* Must drain ALL 32 waiters, not just 16! */
    for (int i = 0; i < WAITERS; ++i) {
        pthread_join(wth[i], NULL);
        CHECK(atomic_load(&wst[i]) == 4);
    }
    kova_chan1_destroy(ch3);

    /* R2-P0-1: 12 senders + 12 receivers + permit.abort() must wake ALL 24 without overflow/hang. */
    void* ch4 = kova_chan1_create(true);
    CHECK(kova_chan1_try_op(ch4, true, true, 0, NULL) == 1);
    enum { PAIRS = 12 };
    struct { void* ch; _Atomic int* started; _Atomic int32_t* st; _Atomic int64_t* val; } pr_args[PAIRS];
    struct { void* ch; int64_t val; _Atomic int* started; _Atomic int32_t* st; } ps_args[PAIRS];
    _Atomic int pr_s[PAIRS], ps_s[PAIRS];
    _Atomic int32_t pr_st[PAIRS], ps_st[PAIRS];
    _Atomic int64_t pr_v[PAIRS];
    pthread_t pr_t[PAIRS], ps_t[PAIRS];
    for (int i = 0; i < PAIRS; ++i) {
        atomic_init(&pr_s[i], 0); atomic_init(&ps_s[i], 0);
        atomic_init(&pr_st[i], 0); atomic_init(&ps_st[i], 0);
        atomic_init(&pr_v[i], -1);
        pr_args[i].ch = ch4; pr_args[i].started = &pr_s[i]; pr_args[i].st = &pr_st[i]; pr_args[i].val = &pr_v[i];
        ps_args[i].ch = ch4; ps_args[i].val = i + 1; ps_args[i].started = &ps_s[i]; ps_args[i].st = &ps_st[i];
        CHECK(pthread_create(&pr_t[i], NULL, recv_once_thread, &pr_args[i]) == 0);
        CHECK(pthread_create(&ps_t[i], NULL, send_once_thread, &ps_args[i]) == 0);
    }
    for (int i = 0; i < PAIRS; ++i) {
        while (!atomic_load(&pr_s[i]) || !atomic_load(&ps_s[i])) keel_rt_host_sleep_ms(1);
    }
    keel_rt_host_sleep_ms(10);
    kova_chan1_finish_permit(ch4, false, 0); /* abort permit -> pumps ALL 12 pairs! */
    int64_t sum = 0;
    for (int i = 0; i < PAIRS; ++i) {
        pthread_join(pr_t[i], NULL);
        pthread_join(ps_t[i], NULL);
        CHECK(atomic_load(&pr_st[i]) == 1);
        CHECK(atomic_load(&ps_st[i]) == 1);
        sum += atomic_load(&pr_v[i]);
    }
    CHECK(sum == PAIRS * (PAIRS + 1) / 2);
    kova_chan1_destroy(ch4);
    printf("  [OK] r1_p0_5_permit_and_close_drain (abort_rs, send_after_close, drain32, abort_12pairs)\n");
}

typedef struct {
    keel_coro_frame_hdr_t hdr;
    void* ch;
    int64_t val;
    int64_t status;
    bool shielded;
    _Atomic int* parked;
    _Atomic(void*)* task_out;
    _Atomic int64_t* out_val;
    _Atomic int64_t* out_st;
} shield_wait_frame_t;

static int32_t shield_wait_resume(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    shield_wait_frame_t* f = (shield_wait_frame_t*)h;
    if (h->state == 0) {
        h->state = 1;
        if (f->shielded) ctx->cancel_shield_depth += 1u;
        atomic_store_explicit(f->task_out, ctx->sched_task_view, memory_order_release);
        atomic_store_explicit(f->parked, 1, memory_order_release);
        if (keel_sl_chan_recv_init(ctx, (int64_t)(uintptr_t)f->ch,
                                   (int64_t)(uintptr_t)&f->val, &f->status)) {
            return KEEL_POLL_TAILCALL;
        }
    }
    if (f->shielded && ctx->cancel_shield_depth > 0u) ctx->cancel_shield_depth -= 1u;
    atomic_store_explicit(f->out_val, f->val, memory_order_relaxed);
    atomic_store_explicit(f->out_st, f->status, memory_order_release);
    h->resume_fn = NULL;
    h->state = 0xFFFFFFFFu;
    h->flags |= KEEL_CORO_HDR_COMPLETED;
    return KEEL_POLL_READY;
}

static int32_t shield_wait_destroy(keel_coro_frame_hdr_t* h, keel_task_ctx_t* ctx) {
    keel_task_frame_free(ctx, h, h->async_hdr.frame_size, h->flags);
    return KEEL_POLL_READY;
}

typedef struct {
    void* ch;
    bool shielded;
    _Atomic int* parked;
    _Atomic(void*)* task_out;
    _Atomic int64_t* out_val;
    _Atomic int64_t* out_st;
} shield_wait_arg_t;

static keel_coro_frame_hdr_t* shield_wait_init(keel_task_ctx_t* ctx, void* raw, void* out) {
    (void)out;
    shield_wait_arg_t* a = (shield_wait_arg_t*)raw;
    uint32_t flags = 0;
    shield_wait_frame_t* f = keel_task_frame_alloc(ctx, sizeof(*f), &flags);
    CHECK(f != NULL);
    f->ch = a->ch;
    f->val = -1;
    f->status = 0;
    f->shielded = a->shielded;
    f->parked = a->parked;
    f->task_out = a->task_out;
    f->out_val = a->out_val;
    f->out_st = a->out_st;
    keel_coro_frame_link(ctx, &f->hdr, shield_wait_resume, shield_wait_destroy,
                         "test.shield_wait", sizeof(*f), flags);
    return &f->hdr;
}

static void test_r1_p0_4_coop_cancel_shield_chan1(void) {
    extern int32_t kova_sl_wait_wake_cancel(void* task);
    void* ch = keel_mpmc_chan_create(1);
    void* sched = keel_sl_sched_create(2, 16);
    CHECK(ch && sched);

    /* Shielded task ignores cooperative cancel until value arrives. */
    _Atomic int parked = 0;
    _Atomic(void*) task_ptr = NULL;
    _Atomic int64_t val = -1, st = -1;
    shield_wait_arg_t a = { ch, true, &parked, &task_ptr, &val, &st };
    CHECK(keel_sl_sched_spawn_frame(sched, (void*)shield_wait_init, &a, NULL) == 0);
    while (!atomic_load(&parked)) keel_rt_host_sleep_ms(1);
    keel_rt_host_sleep_ms(5);
    void* t = atomic_load(&task_ptr);
    CHECK(t != NULL);
    CHECK(kova_sl_wait_wake_cancel(t) == 1);
    CHECK(atomic_load_explicit(&((keel_sl_task_layout_t*)t)->run.destroying, memory_order_acquire) == 0u);
    keel_rt_host_sleep_ms(5);
    CHECK(atomic_load(&st) == -1); /* Still shielded and parked! */
    CHECK(keel_mpmc_chan_send_wait(ch, 555, NULL, 0) == 1);
    CHECK(keel_sl_sched_wait_idle(sched, 0) == 1);
    CHECK(atomic_load(&st) == 1 && atomic_load(&val) == 555);

    keel_sl_sched_destroy(sched);
    keel_mpmc_chan_destroy(ch);
    printf("  [OK] r1_p0_4_coop_cancel_shield_chan1\n");
}

int main(void) {
    printf("test_vt_channel_single\n");
    test_basic_drain_on_close();
    test_permits_and_close();
    test_fifo_and_multithread_mpmc();
    test_select_winner_first();
    test_shutdown_discovers_parked_chan1_tasks();
    test_zero_sgate_pingpong();
    test_r1_p0_5_permit_and_close_drain();
    test_r1_p0_4_coop_cancel_shield_chan1();
    printf("PASS test_vt_channel_single\n");
    return 0;
}
