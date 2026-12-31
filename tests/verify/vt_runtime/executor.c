#include "kova/runtime/rt_keel_abi.h"
#include "kova/runtime/rt_internal.h"
#include "kova/runtime/rt_conc.h"
#include "../../../runtime/native/rt_stackless_internal.h"
#include <assert.h>
#include <pthread.h>
#include <sched.h>
#include <stdatomic.h>

// Count calls from the statically linked runtime, including temporary
// allocations that would disappear from a live-byte snapshot.
static _Thread_local size_t allocations;
#ifdef __APPLE__
#include <malloc/malloc.h>
void *malloc(size_t n) {
    ++allocations;
    return malloc_zone_malloc(malloc_default_zone(), n);
}
void *calloc(size_t n, size_t size) {
    ++allocations;
    return malloc_zone_calloc(malloc_default_zone(), n, size);
}
void *realloc(void *p, size_t n) {
    ++allocations;
    return malloc_zone_realloc(p ? malloc_zone_from_ptr(p) : malloc_default_zone(), p, n);
}
#else
void *__real_malloc(size_t);
void *__real_calloc(size_t, size_t);
void *__real_realloc(void *, size_t);
void *__wrap_malloc(size_t n) { ++allocations; return __real_malloc(n); }
void *__wrap_calloc(size_t n, size_t size) { ++allocations; return __real_calloc(n, size); }
void *__wrap_realloc(void *p, size_t n) { ++allocations; return __real_realloc(p, n); }
#endif

enum { TASKS = 10000 };
typedef struct {
    keel_sl_resume_fn_t resume;
    keel_sl_destroy_fn_t destroy;
    atomic_int polls, drops;
} frame;

static frame children[TASKS];
static atomic_bool admitted, stolen;
static keel_sl_sched_t *pool;
static pthread_t producer, owner;
static void *entry(void *p) { return p; }

static void dispose(void *p) {
    frame *f = p;
    assert(atomic_fetch_add(&f->drops, 1) == 0);
}

static void child(void *p) {
    frame *f = p;
    int n = atomic_fetch_add(&f->polls, 1);
    if (n == 0) {
        if (!pthread_equal(pthread_self(), producer)) atomic_store(&stolen, true);
        while (!atomic_load(&admitted)) sched_yield();
        assert(keel_sl_yield_arm() == 1);
    } else {
        assert(n == 1);
        f->resume = NULL;
    }
}

static void produce(void *p) {
    producer = pthread_self();
    for (int i = 0; i < TASKS; ++i) {
        children[i].resume = child;
        children[i].destroy = dispose;
        assert(keel_sl_sched_spawn(pool, entry, &children[i]) == 0);
        // Require a steal from the producer before the deque can overflow.
        if (i == 15) {
            uint64_t until = keel_monotonic_now_ns() + 5000000000ULL;
            while (!atomic_load(&stolen)) {
                assert(keel_monotonic_now_ns() < until);
                sched_yield();
            }
        }
    }
    assert(keel_sl_sched_stats(pool).active == TASKS + 1);
    atomic_store(&admitted, true);
    ((frame *)p)->resume = NULL;
}

static void test_pool(void) {
    keel_execution_stats_t before = keel_execution_stats();
    pool = keel_sl_sched_create(4, TASKS + 1);
    frame root = {produce, dispose, 0, 0};
    assert(pool && keel_sl_sched_spawn(pool, entry, &root) == 0);
    assert(keel_sl_sched_wait_idle(pool, keel_monotonic_now_ns() + 20000000000ULL));
    assert(keel_sl_sched_stats(pool).completed == TASKS + 1);
    keel_sl_sched_destroy(pool);
    assert(root.drops == 1);
    for (int i = 0; i < TASKS; ++i)
        assert(children[i].polls == 2 && children[i].drops == 1);
    keel_execution_stats_t after = keel_execution_stats();
    assert(after.stackless_tasks_started - before.stackless_tasks_started == TASKS + 1);
    assert(after.native_os_thread_tasks_started == 0);
    assert(after.stackless_steals > before.stackless_steals);
}

static int32_t hot(keel_coro_frame_hdr_t *f, keel_task_ctx_t *ctx) {
    (void)ctx;
    assert(pthread_equal(pthread_self(), owner));
    return ++f->state < 512 ? KEEL_POLL_TAILCALL : KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t *start(keel_task_ctx_t *ctx, void *p, void *out) {
    (void)out;
    keel_coro_frame_link(ctx, p, hot, NULL, "hot", sizeof(keel_coro_frame_hdr_t), 0);
    return p;
}

static int32_t peer(keel_coro_frame_hdr_t *f, keel_task_ctx_t *ctx) {
    (void)ctx;
    assert(pthread_equal(pthread_self(), owner));
    // FIFO admission puts the hot frame first. The peer must run after
    // exactly one quantum, while that frame is still live.
    keel_coro_frame_hdr_t *first = f - 1;
    assert(first->state == 128);
    f->state = 1;
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t *start_peer(keel_task_ctx_t *ctx, void *p, void *out) {
    (void)out;
    keel_coro_frame_link(ctx, p, peer, NULL, "peer", sizeof(keel_coro_frame_hdr_t), 0);
    return p;
}

static void test_local(void) {
    owner = pthread_self();
    keel_sl_sched_t *s = keel_sl_sched_create_local(2);
    keel_coro_frame_hdr_t frames[2] = {0};
    uint64_t before = keel_execution_stats().budget_yields;
    assert(s && keel_sl_sched_spawn_frame(s, start, frames, NULL) == 0);
    assert(keel_sl_sched_spawn_frame(s, start_peer, frames + 1, NULL) == 0);
    assert(keel_sl_sched_wait_idle(s, 0));
    assert(frames[0].state == 512 && frames[1].state == 1);
    assert(keel_execution_stats().budget_yields - before == 3);
    keel_sl_sched_destroy(s);
}

static void test_arena(void) {
    keel_task_ctx_t *ctx = keel_task_ctx_create(1536);
    assert(ctx);
    uint32_t flags = 0;
    void *base = keel_task_frame_alloc(ctx, 512, &flags);
    assert(base && !flags && ctx->arena.live == 512);
    void *child = keel_task_frame_alloc(ctx, 513, &flags);
    assert(child && !flags && ctx->arena.live == 1536 && ctx->arena.peak == 1536);
    keel_sl_stats_t stats = keel_sl_global_stats();
    assert(stats.frame_bytes_live == 1536 && stats.frame_bytes_peak == 1536);
    keel_task_frame_free(ctx, child, 513, flags);
    keel_task_frame_free(ctx, base, 512, flags);
    assert(ctx->arena.live == 512 && ctx->arena.current->used == 0);
    assert(keel_sl_global_stats().frame_bytes_live == 512);
    keel_task_ctx_free(ctx);
    stats = keel_sl_global_stats();
    assert(stats.frame_bytes_live == 0 && stats.frame_bytes_peak == 1536);
}

static void ready_round(keel_task_ctx_t *ctx, keel_mpmc_chan_t *ch, keel_comutex_t *lock, int i) {
    int64_t result = 0, value = -1;
    int32_t slept = -1;
    assert(!keel_sl_chan_send_init(ctx, (intptr_t)ch, i, &result) && result == 1);
    assert(!keel_sl_chan_recv_init(ctx, (intptr_t)ch, (intptr_t)&value, &result));
    assert(result == 1 && value == i);
    assert(!keel_sl_sync_mutex_lock_init(ctx, (intptr_t)lock, &result) && result == 1);
    keel_comutex_unlock(lock);
    assert(!keel_sl_sleep_init(ctx, 0, &slept) && slept == 0);
}

static void test_ready(void) {
    size_t setup = allocations;
    keel_task_ctx_t *ctx = keel_task_ctx_create(1);
    keel_mpmc_chan_t *ch = keel_mpmc_chan_create(1);
    keel_comutex_t lock;
    keel_comutex_init(&lock);
    assert(ctx && ch);
    keel_task_ctx_t *prev = keel_sl_swap_ctx(ctx);
    // First use initializes the process-wide sync registry and thread root.
    ready_round(ctx, ch, &lock, -1);
    size_t initial = allocations;
    assert(initial > setup);  // Positive control for the allocator hooks.
    uint64_t before = keel_execution_stats().ready_fastpath_hits;
    for (int i = 0; i < TASKS; ++i) ready_round(ctx, ch, &lock, i);
    assert(allocations == initial);
    assert(keel_execution_stats().ready_fastpath_hits - before == 4 * TASKS);
    assert(keel_sl_global_stats().frame_bytes_peak == 0);
    keel_sl_swap_ctx(prev);
    keel_mpmc_chan_destroy(ch);
    keel_task_ctx_free(ctx);
}

typedef struct {
    keel_mpmc_chan_t *ch;
    keel_cancel_state_t cancel;
    bool use_select;
    size_t winner;
    int64_t value;
    int32_t status;
    atomic_bool armed, release;
    atomic_int resumes, drops;
    keel_coro_frame_hdr_t parent;
} race;

static int32_t resumed(keel_coro_frame_hdr_t *f, keel_task_ctx_t *ctx) {
    (void)ctx;
    race *r = (race *)((char *)f - offsetof(race, parent));
    assert(atomic_fetch_add(&r->resumes, 1) == 0);
    return KEEL_POLL_READY;
}

static int32_t dropped(keel_coro_frame_hdr_t *f, keel_task_ctx_t *ctx) {
    (void)ctx;
    race *r = (race *)((char *)f - offsetof(race, parent));
    assert(atomic_fetch_add(&r->drops, 1) == 0);
    return KEEL_POLL_READY;
}

static keel_coro_frame_hdr_t *receive(keel_task_ctx_t *ctx, void *p, void *out) {
    (void)out;
    race *r = p;
    keel_coro_frame_link(ctx, &r->parent, resumed, dropped, "receive", sizeof(r->parent), 0);
    keel_coro_frame_hdr_t *wait;
    if (r->use_select) {
        keel_select_arm_t arm = {.kind = KEEL_SELECT_RECV, .as.recv = {r->ch, &r->value}};
        wait = keel_sl_select_wait_init(ctx, &arm, 1, &r->cancel, 0, &r->winner, &r->status);
        assert(wait);
    } else {
        wait = keel_sl_mpmc_chan_recv_wait_init(ctx, r->ch, &r->value, &r->cancel, 0, &r->status);
        // Interruptible waits subscribe to task cancellation as well as
        // r->cancel. The task cancel box lives in cold storage, while the
        // single wait must still use the reusable task-local frame.
        keel_task_cold_t *cold = keel_task_ctx_cold_ro(ctx);
        assert(cold && cold->task_cancel_box);
        assert(keel_task_stackless_cancel() != &r->cancel);
        assert(ctx->single_wait && wait == &ctx->single_wait->hdr);
    }
    assert(!atomic_exchange(&r->armed, true));
    while (!atomic_load(&r->release)) sched_yield();
    return wait;
}

static keel_coro_frame_hdr_t *exhaust_then_receive(keel_task_ctx_t *ctx, void *p, void *out) {
    int32_t slept;
    for (int i = 0; i < 128; ++i)
        assert(!keel_sl_sleep_init(ctx, 0, &slept) && slept == 0);
    return receive(ctx, p, out);
}

static void test_budget_wake(bool use_select) {
    keel_sl_sched_t *s = keel_sl_sched_create(1, 1);
    race r = {.ch = keel_mpmc_chan_create(1), .value = -1,
              .use_select = use_select, .winner = KEEL_SELECT_NO_ARM};
    keel_cancel_init(&r.cancel, NULL, 0);
    uint64_t before = keel_execution_stats().budget_yields;
    uint64_t limit = keel_monotonic_now_ns() + 5000000000ULL;
    assert(s && r.ch && keel_sl_sched_spawn_frame(s, exhaust_then_receive, &r, NULL) == 0);
    while (!atomic_load(&r.armed)) {
        assert(keel_monotonic_now_ns() < limit);
        sched_yield();
    }
    // Complete on this thread before the worker's first trampoline poll.
    keel_wait_status_t status;
    assert(keel_mpmc_chan_try_send_status(r.ch, 42, &status) && status == KEEL_WAIT_OK);
    atomic_store(&r.release, true);
    assert(keel_sl_sched_wait_idle(s, limit));
    assert(keel_execution_stats().budget_yields == before + 1);
    assert(r.resumes == 1 && r.drops == 1 && r.status == KEEL_WAIT_OK && r.value == 42);
    if (use_select) assert(r.winner == 0);
    keel_sl_sched_destroy(s);
    keel_mpmc_chan_destroy(r.ch);
}

static void *cancel(void *p) {
    keel_cancel_trigger(p);
    return NULL;
}

static void test_cancel(void) {
    keel_sl_sched_t *s = keel_sl_sched_create(2, 1);
    assert(s);
    for (int i = 0; i < 128; ++i) {
        race r = {.ch = keel_mpmc_chan_create(1), .value = -1};
        keel_cancel_init(&r.cancel, NULL, 0);
        int64_t suspends = keel_sl_global_stats().suspends;
        uint64_t limit = keel_monotonic_now_ns() + 5000000000ULL;
        assert(r.ch && keel_sl_sched_spawn_frame(s, receive, &r, NULL) == 0);
        while (!atomic_load(&r.armed)) {
            assert(keel_monotonic_now_ns() < limit);
            sched_yield();
        }
        // Exercise notifications during init and after committing the park.
        if (i % 2) {
            atomic_store(&r.release, true);
            while (keel_sl_global_stats().suspends == suspends) {
                assert(keel_monotonic_now_ns() < limit);
                sched_yield();
            }
        }
        // Force both winners, then let cancellation and send race.
        pthread_t thread;
        if (i < 2) keel_cancel_trigger(&r.cancel);
        if (i >= 4) assert(!pthread_create(&thread, NULL, cancel, &r.cancel));
        keel_wait_status_t status;
        assert(keel_mpmc_chan_try_send_status(r.ch, i, &status) && status == KEEL_WAIT_OK);
        if (i == 2 || i == 3) keel_cancel_trigger(&r.cancel);
        if (i >= 4) assert(!pthread_join(thread, NULL));
        atomic_store(&r.release, true);
        assert(keel_sl_sched_wait_idle(s, limit));
        assert(r.resumes == 1 && r.drops == 1);
        assert(keel_sl_sched_stats(s).completed == i + 1);
        int64_t pending = -1;
        if (r.status == KEEL_SYNC_WAIT_CANCELED) {
            assert(i != 2 && i != 3 && r.value == -1);
            assert(keel_mpmc_chan_try_recv(r.ch, &pending) && pending == i);
        } else {
            assert(i >= 2 && r.status == KEEL_WAIT_OK && r.value == i);
        }
        assert(!keel_mpmc_chan_try_recv(r.ch, &pending));
        keel_mpmc_chan_destroy(r.ch);
    }
    assert(keel_sl_sched_stats(s).completed == 128);
    keel_sl_sched_destroy(s);
}

extern int32_t kova_sl_local_step(keel_sl_sched_t *);

typedef struct {
    race receiver;
    keel_task_ctx_t *ctx;
    keel_carrier_waker_t original;
    void (*cancel_wait)(void *);
    void *cancel_arg;
    atomic_bool canceling, claimed;
} teardown;

static void retain_target(keel_wake_target_t *p) {
    keel_waker_retain(((teardown *)p)->original);
}

static void release_target(keel_wake_target_t *p) {
    keel_waker_release(((teardown *)p)->original);
}

static void delay_delivery(keel_wake_target_t *p) {
    teardown *t = (void *)p;
    atomic_store(&t->claimed, true);
    while (!atomic_load(&t->receiver.drops)) sched_yield();
    for (int i = 0; i < 100; ++i) {
        sched_yield();
        assert(keel_sl_global_stats().active == 1);
    }
    keel_waker_wake(t->original);
}

static keel_coro_frame_hdr_t *park_receiver(keel_task_ctx_t *ctx, void *p, void *out) {
    teardown *t = p;
    t->ctx = ctx;
    return receive(ctx, &t->receiver, out);
}

static void begin_cancel(void *p) {
    teardown *t = p;
    atomic_store(&t->canceling, true);
    while (!atomic_load(&t->claimed)) sched_yield();
    t->cancel_wait(t->cancel_arg);
}

static void *send_during_cancel(void *p) {
    teardown *t = p;
    while (!atomic_load(&t->canceling)) sched_yield();
    keel_wait_status_t status;
    assert(keel_mpmc_chan_try_send_status(t->receiver.ch, 42, &status) && status == KEEL_WAIT_OK);
    return NULL;
}

static void test_claimed_teardown(void) {
    static const keel_wake_ops_t ops = {retain_target, release_target, delay_delivery};
    for (int i = 0; i < 64; ++i) {
        teardown t = {.receiver = {.ch = keel_mpmc_chan_create(1), .release = true}};
        keel_cancel_init(&t.receiver.cancel, NULL, 0);
        keel_sl_sched_t *s = keel_sl_sched_create_local(1);
        assert(s && t.receiver.ch && keel_sl_sched_spawn_frame(s, park_receiver, &t, NULL) == 0);
        assert(kova_sl_local_step(s) == 1);
        // No sender exists yet. Interpose on the claimed wake and start
        // the sender only once destruction has passed its initial drain.
        t.original = t.ctx->wait_op.waker;
        t.ctx->wait_op.waker = (keel_carrier_waker_t){(void *)&t, &ops};
        t.cancel_wait = t.ctx->park_cancel_fn;
        t.cancel_arg = t.ctx->park_cancel_arg;
        t.ctx->park_cancel_fn = begin_cancel;
        t.ctx->park_cancel_arg = &t;
        pthread_t sender;
        assert(!pthread_create(&sender, NULL, send_during_cancel, &t));
        keel_sl_sched_destroy(s);
        assert(!pthread_join(sender, NULL));
        assert(t.receiver.drops == 1 && !t.receiver.resumes && t.receiver.value == 42);
        assert(keel_sl_global_stats().active == 0);
        keel_mpmc_chan_destroy(t.receiver.ch);
    }
}

typedef struct {
    int64_t active, limit, ready, parked, destroying, frame_bytes, rejected;
} pressure;
extern void keel_vthread_pressure_snapshot(int64_t manager, pressure *out);

typedef struct {
    race receiver;
    atomic_bool occupied, send;
    uint64_t deadline;
} steal_probe;

static void hold_victim(void *arg) {
    steal_probe *probe = arg;
    atomic_store(&probe->occupied, true);
    while (!atomic_load(&probe->send)) {
        assert(keel_monotonic_now_ns() < probe->deadline);
        sched_yield();
    }
    // Waking a parked peer from inside the pool uses this worker's run_next.
    assert(keel_mpmc_chan_try_send(probe->receiver.ch, 42));
    while (!atomic_load(&probe->receiver.resumes)) {
        assert(keel_monotonic_now_ns() < probe->deadline);
        sched_yield();
    }
}

static void *empty_task(void *arg) { return arg; }

static void test_steal_routes(void) {
    int64_t manager = keel_vthread_isolated_create(2, 3);
    steal_probe probe = {.receiver = {.ch = keel_mpmc_chan_create(1), .release = true},
                         .deadline = keel_monotonic_now_ns() + 5000000000ULL};
    keel_cancel_init(&probe.receiver.cancel, NULL, 0);
    assert(manager && probe.receiver.ch);
    assert(keel_vthread_spawn_native(manager, hold_victim, &probe) == KEEL_SPAWN_OK);
    while (!atomic_load(&probe.occupied)) {
        assert(keel_monotonic_now_ns() < probe.deadline);
        sched_yield();
    }
    // External submissions rotate through both mailboxes. With the victim
    // held, its item must be stolen and the other item must be local.
    uint64_t before = keel_execution_stats().stackless_steals;
    for (int i = 0; i < 2; ++i)
        assert(keel_vthread_spawn_stackless(manager, empty_task, NULL) == KEEL_SPAWN_OK);
    while (keel_vthread_completed(manager) != 2) {
        assert(keel_monotonic_now_ns() < probe.deadline);
        sched_yield();
    }
    assert(keel_execution_stats().stackless_steals == before + 1);
    assert(keel_vthread_spawn_stackless_frame(manager, receive, &probe.receiver, NULL) == KEEL_SPAWN_OK);
    pressure snapshot;
    do {
        assert(keel_monotonic_now_ns() < probe.deadline);
        keel_vthread_pressure_snapshot(manager, &snapshot);
    } while (!snapshot.parked);
    before = keel_execution_stats().stackless_steals;
    atomic_store(&probe.send, true);
    assert(keel_vthread_join(manager, probe.deadline));
    assert(probe.receiver.value == 42 && probe.receiver.resumes == 1);
    assert(keel_execution_stats().stackless_steals == before + 1);
    keel_vthread_destroy(manager);
    keel_mpmc_chan_destroy(probe.receiver.ch);
}

int main(void) {
    test_ready();
    test_arena();
    test_pool();
    test_local();
    test_budget_wake(false);
    test_budget_wake(true);
    test_cancel();
    test_claimed_teardown();
    test_steal_routes();
    return 0;
}
